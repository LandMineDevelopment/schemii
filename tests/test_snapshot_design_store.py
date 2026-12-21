"""Contract of the private SQLite design store, independent of document semantics."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import FrozenInstanceError, replace
import json
from threading import Event
from time import time
from unittest.mock import Mock

import pytest

from schemii.common.auth.sessions import SessionEndedError, WriteSession, _token_hash
from schemii.common.auth.store import AuthStore
from schemii.common.sqlite.reader import ReadBudget, SnapshotReadError
from schemii.schemii.workspaces.models import WorkspaceCreateRecord
from schemii.schemii.workspaces.postgres_store import PostgresWorkspaceRepository
from schemii.schemii.workspaces.snapshot_design import SnapshotDesignState
from schemii.schemii.workspaces.store import (
    InMemoryWorkspaceRepository,
    WorkspaceConflictError,
    WorkspaceLimitError,
    WorkspaceNotFoundError,
    WorkspaceStorageUnavailableError,
)
from tests.test_snapshot_workspaces import (
    BINDING,
    POOL,
    TABLE,
    catalog_json,
    layout,
    save,
)
from tests.test_workspace_import_transactions import (
    NOW,
    _MetadataConnection,
    _MetadataCursor,
    _MetadataState,
)


def design_json(**changes):
    # The service supplies a validated dump. Exercise byte preservation and a
    # desired fingerprint that deliberately differs from the saved source.
    data = json.loads(catalog_json())
    del data["identity"]
    data.update(engine="sqlite", fingerprint="f" * 64)
    data["objects"][0]["sql"] += " /* desired Ω */"
    data.update(changes)
    return json.dumps(data, ensure_ascii=False, separators=(",", ":"))


def read_design(repository, workspace, **changes):
    options = dict(
        authorize=workspace.binding.require_current, check=ReadBudget.start().check
    )
    options.update(changes)
    return repository.get_snapshot_design(
        workspace.binding.actor_id, workspace.id, **options
    )


def _memory_session(actor):
    auth = Mock(store=AuthStore())
    auth.connection_access.return_value = {"role_id": "reader"}
    auth.store.state["users"][actor] = dict(id=actor, disabled=False)
    auth.store.state["sessions"][_token_hash("fixture-session")] = dict(
        user_id=actor, expires_at=time() + 3600
    )
    return WriteSession(auth, "fixture-session")


def write_design(repository, workspace, *, session=None, **changes):
    options = dict(
        binding=workspace.binding,
        source_fingerprint=workspace.fingerprint,
        expected_revision=workspace.revision,
        design_json=design_json(),
        session=session or _memory_session(workspace.binding.actor_id),
        authorize=workspace.binding.require_current,
        check=ReadBudget.start().check,
    )
    options.update(changes)
    return repository.save_snapshot_design(
        workspace.binding.actor_id, workspace.id, **options
    )


@pytest.mark.parametrize("revision", [1, 2])
def test_session_belongs_to_initiating_actor_and_is_never_described(revision):
    store = InMemoryWorkspaceRepository()
    original = save(store)
    other = _memory_session("other")
    with pytest.raises(SessionEndedError) as denied:
        write_design(store, original, session=other, expected_revision=revision)
    for value in ("fixture-session", _token_hash("fixture-session")):
        assert value not in repr(other) and value not in repr(denied.value)
    assert read_design(store, original) == SnapshotDesignState(original, None)


def test_cancellation_during_final_memory_grant_check_preserves_previous_design():
    store = InMemoryWorkspaceRepository()
    previous = write_design(store, save(store))
    budget = ReadBudget.start()
    session = _memory_session("owner")

    def cancel(actor, profile, product):
        assert (actor, profile, product) == (
            "owner",
            BINDING.identity.profile_id,
            "schemii",
        )
        budget.cancel.cancel()
        return {"role_id": "reader"}

    session._auth.connection_access.side_effect = cancel
    with pytest.raises(SnapshotReadError):
        write_design(
            store,
            previous.workspace,
            session=session,
            check=budget.check,
            design_json=design_json(fingerprint="c" * 64),
        )
    assert read_design(store, previous.workspace) == previous


def test_design_and_layout_share_one_revision_and_one_workspace_quota():
    store = InMemoryWorkspaceRepository(
        max_workspaces_per_owner=1, max_table_positions_per_owner=1
    )
    original = save(store)
    assert read_design(store, original) == SnapshotDesignState(original, None)
    state = write_design(store, original)
    assert state.workspace == replace(
        original, revision=2, updated_at=state.workspace.updated_at
    )
    assert state.design_json == design_json()
    assert "desired" not in repr(state) and TABLE not in repr(state)
    with pytest.raises(FrozenInstanceError):
        state.design_json = None
    assert save(store) == state.workspace
    assert read_design(store, original) == state
    assert store.list("owner") == []
    assert store.list_snapshots("owner") == [state.workspace.summary()]
    assert not hasattr(state.workspace, "design_json")
    with pytest.raises(WorkspaceLimitError):
        store.create("owner", WorkspaceCreateRecord())
    for stale in (
        lambda: write_design(store, original),
        lambda: store.update_snapshot_layout(
            "owner", original.id, layout(), authorize=BINDING.require_current
        ),
        lambda: store.delete_snapshot("owner", original.id, 1),
    ):
        with pytest.raises(WorkspaceConflictError) as conflict:
            stale()
        assert conflict.value.current_revision == 2
    moved = store.update_snapshot_layout(
        "owner", original.id, layout(revision=2), authorize=BINDING.require_current
    )
    assert read_design(store, original) == SnapshotDesignState(moved, state.design_json)
    with pytest.raises(WorkspaceConflictError) as conflict:
        write_design(store, state.workspace)
    assert conflict.value.current_revision == 3
    replacement = design_json(fingerprint="b" * 64)
    latest = write_design(store, moved, design_json=replacement)
    assert latest.workspace == replace(
        moved, revision=4, updated_at=latest.workspace.updated_at
    )
    assert latest.workspace.catalog_json == original.catalog_json
    assert latest.workspace.tables == layout().tables
    assert read_design(store, original) == SnapshotDesignState(
        latest.workspace, replacement
    )
    assert (
        store.dependencies_for_connection(POOL, BINDING.identity.profile_id)[0].revision
        == 4
    )
    store.delete_snapshot("owner", original.id, 4)
    assert not store._snapshot_designs
    with pytest.raises(WorkspaceNotFoundError):
        read_design(store, original)
    assert read_design(store, save(store)).design_json is None


def test_concurrent_saves_cannot_implicitly_overwrite():
    store = InMemoryWorkspaceRepository()
    original = save(store)

    def update(fingerprint):
        try:
            return write_design(
                store, original, design_json=design_json(fingerprint=fingerprint)
            )
        except WorkspaceConflictError as error:
            return error.current_revision

    with ThreadPoolExecutor(max_workers=2) as workers:
        results = list(workers.map(update, ("b" * 64, "c" * 64)))
    assert 2 in results
    assert read_design(store, original) in results


def test_owner_profile_generation_and_source_are_pinned_before_mutation():
    store = InMemoryWorkspaceRepository()
    original = save(store)
    other = replace(original, binding=replace(BINDING, actor_id="other"))
    denied = Mock(side_effect=AssertionError)
    for operation in (read_design, write_design):
        with pytest.raises(WorkspaceNotFoundError):
            operation(store, other, authorize=denied)
    denied.assert_not_called()
    identity = BINDING.identity
    for invalid in (
        replace(identity, revision=2),
        replace(identity, revision=True),
        replace(identity, role="writable"),
        replace(identity, profile_id="sqlite_" + "d" * 32),
        replace(identity, resource=replace(identity.resource, generation=1)),
        replace(
            identity,
            resource=replace(identity.resource, parts=("snapshot_" + "e" * 32,)),
        ),
    ):
        with pytest.raises(WorkspaceNotFoundError):
            write_design(
                store,
                original,
                binding=replace(BINDING, identity=invalid),
                authorize=lambda _: None,
            )
    with pytest.raises(WorkspaceNotFoundError):
        write_design(store, original, source_fingerprint="c" * 64)
    for revision in (True, 1.0, 0, None):
        with pytest.raises(ValueError):
            write_design(store, original, expected_revision=revision)
    assert read_design(store, original) == SnapshotDesignState(original, None)
    store._snapshots["owner"][original.id] = replace(
        original, catalog_json=catalog_json(fingerprint="0" * 64)
    )
    for operation in (read_design, write_design):
        with pytest.raises(WorkspaceStorageUnavailableError):
            operation(store, original)
    assert not store._snapshot_designs


@pytest.mark.parametrize(
    "invalid",
    [
        None,
        b"{}",
        "{",
        "null",
        "[]",
        "{}",
        design_json(version=True),
        design_json(version=1.0),
        design_json(version=2),
        design_json(engine="postgresql"),
        design_json(namespace="temp"),
        design_json(identity={}),
        design_json(binding={}),
        design_json(eligibility=[]),
        design_json(objects={}),
        design_json(warnings=[42]),
        design_json(fingerprint="x" * 64),
        design_json(objects=[{"rows": [1]}]),
        design_json(objects=[{"snapshotSha256": "a" * 64}]),
        design_json(objects=[{"identity": "private"}]),
        design_json(objects=[{"n": float("nan")}]),
        design_json().replace('{"version":1', '{"version":1,"version":1'),
    ],
)
def test_rejects_invalid_or_private_envelopes_without_a_write(invalid):
    store = InMemoryWorkspaceRepository()
    original = save(store)
    with pytest.raises(ValueError):
        write_design(store, original, design_json=invalid)
    assert read_design(store, original) == SnapshotDesignState(original, None)


def test_design_bound_is_measured_in_utf8_bytes():
    store = InMemoryWorkspaceRepository()
    original = save(store)
    available = 16 * 1024 * 1024 - len(design_json(warnings=[""]).encode())
    document = design_json(warnings=["Ω" * (available // 2) + "x" * (available % 2)])
    assert len(document.encode()) == 16 * 1024 * 1024
    state = write_design(store, original, design_json=document)
    with pytest.raises(ValueError, match="size"):
        write_design(store, state.workspace, design_json=document + " ")
    assert read_design(store, original) == state


@pytest.mark.parametrize("operation", [read_design, write_design])
def test_waiting_memory_access_rechecks_grant_and_budget(operation):
    store = InMemoryWorkspaceRepository()
    original = save(store)
    budget = ReadBudget.start()
    started = Event()

    def check():
        started.set()
        budget.check()

    with ThreadPoolExecutor(max_workers=1) as workers:
        for cancel in (False, True):
            started.clear()
            authorize = Mock()
            with store._lock:
                waiting = workers.submit(
                    operation, store, original, authorize=authorize, check=check
                )
                assert started.wait(2)
                if cancel:
                    budget.cancel.cancel()
                else:
                    authorize.side_effect = WorkspaceNotFoundError("Revoked")
            with pytest.raises(SnapshotReadError if cancel else WorkspaceNotFoundError):
                waiting.result(timeout=2)
            if cancel:
                authorize.assert_not_called()
    assert read_design(store, original) == SnapshotDesignState(original, None)


def test_memory_revocation_before_publication_leaves_prior_revision_intact():
    store = InMemoryWorkspaceRepository()
    saved = write_design(store, save(store))
    revoke = Mock(side_effect=[None, WorkspaceNotFoundError("Revoked")])
    with pytest.raises(WorkspaceNotFoundError, match="Revoked"):
        write_design(
            store,
            saved.workspace,
            authorize=revoke,
            design_json=design_json(warnings=[]),
        )
    assert read_design(store, saved.workspace) == saved


def _index_row(workspace):
    identity = workspace.binding.identity
    return dict(
        id=workspace.id,
        owner_id=workspace.binding.actor_id,
        name=workspace.name,
        revision=workspace.revision,
        created_at=workspace.created_at,
        updated_at=workspace.updated_at,
        fingerprint=workspace.fingerprint,
        connection_owner_id=identity.owner_id,
        connection_id=identity.profile_id,
        connection_revision=identity.revision,
        snapshot_id=identity.resource.parts[0],
        generation=identity.resource.generation,
    )


@pytest.mark.parametrize("case", ["denied", "corrupt", "cancel", "saved", "initial"])
def test_reader_only_fetches_private_documents_under_a_current_grant(case):
    original = save(InMemoryWorkspaceRepository())
    budget = ReadBudget.start()
    events = []
    connections = []
    document = {"initial": None, "corrupt": "{}"}.get(case, design_json())

    class Cursor(_MetadataCursor):
        def execute(self, query, parameters=()):
            super().execute(query, parameters)
            sql = self.connection.statements[-1]
            if "FROM metadata.postgres_connections" in sql:
                events.append("profile")
            elif "FROM metadata.auth_role_connections" in sql:
                self._row = None if case == "denied" else {"role_id": "reader"}
                events.append("grant")
                if case == "cancel":
                    budget.cancel.cancel()
            elif "desired_design::text" in sql:
                assert parameters == ("owner", original.id, 2)
                self._row = dict(
                    catalog_json=original.catalog_json, tables=[], design_json=document
                )
                events.append("private")
            else:
                assert "catalog" not in sql and "desired_design" not in sql
                assert parameters == ("owner", original.id)
                locked = "FOR SHARE" in sql
                self._row = _index_row(
                    replace(original, revision=2) if locked else original
                )
                events.append("workspace" if locked else "index")

    def checkout():
        assert all(db.closed for db in connections)
        db = _MetadataConnection(_MetadataState())
        db.cursor_instance = Cursor(db)
        connections.append(db)
        return db

    def authorize(binding):
        assert all(db.closed for db in connections)
        BINDING.require_current(binding)
        events.append("authorize")

    def read():
        return read_design(
            PostgresWorkspaceRepository(checkout),
            original,
            authorize=authorize,
            check=budget.check,
        )

    expected = ["index", "authorize", "profile", "workspace", "grant"]
    if case in ("saved", "initial"):
        assert read() == SnapshotDesignState(replace(original, revision=2), document)
        assert events == [*expected, "private", "authorize"]
    else:
        errors = {
            "denied": WorkspaceNotFoundError,
            "cancel": SnapshotReadError,
            "corrupt": WorkspaceStorageUnavailableError,
        }
        with pytest.raises(errors[case]):
            read()
        assert events == ([*expected, "private"] if case == "corrupt" else expected)
        assert connections[-1].rollbacks == 1
    assert len(connections) == 2 and all(db.closed for db in connections)


_STAGES = (
    "checkout",
    "profile",
    "owner",
    "workspace",
    "grant",
    "catalog",
    "session",
    "update",
    "commit_session",
    "exit",
)


@pytest.mark.parametrize(
    "stop",
    [
        *_STAGES,
        "revoked",
        "corrupt",
        "stale",
        "expired",
        "expired_stale",
        "logout",
        "delivery",
        None,
    ],
)
def test_writer_checks_after_waits_and_rolls_back_before_commit(stop):
    original = save(InMemoryWorkspaceRepository())
    identity = original.binding.identity
    budget = ReadBudget.start()
    events = []

    def reached(stage):
        events.append(stage)
        if stage == stop:
            budget.cancel.cancel()

    class Cursor(_MetadataCursor):
        def execute(self, query, parameters=()):
            super().execute(query, parameters)
            sql = self.connection.statements[-1]
            if "FROM metadata.postgres_connections" in sql:
                assert "FOR SHARE" in sql
                assert parameters == (
                    POOL,
                    identity.profile_id,
                    1,
                    *identity.resource.parts,
                    identity.resource.generation,
                )
                reached("profile")
            elif "FROM metadata.users" in sql:
                assert "FOR UPDATE" in sql and parameters == ("owner",)
                reached("owner")
            elif "FROM metadata.auth_role_connections" in sql:
                assert "FOR SHARE OF a, r, ur, g" in sql and "NOT a.disabled" in sql
                assert parameters == (
                    "owner",
                    POOL,
                    "schemii:access",
                    identity.profile_id,
                )
                self._row = None if stop == "revoked" else {"role_id": "reader"}
                reached("grant")
            elif "FROM metadata.auth_sessions" in sql:
                final = "update" in events
                assert parameters == (_token_hash("fixture-session"), "owner")
                assert "token_hash = %s AND user_id = %s" in sql
                assert "expires_at > extract(epoch FROM clock_timestamp())" in sql
                assert ("FOR SHARE SKIP LOCKED" in sql) == final
                lost = stop in {"expired", "expired_stale"} or (
                    stop == "logout" and final
                )
                self._row = None if lost else {"valid": 1}
                reached("commit_session" if final else "session")
            elif "FOR UPDATE" in sql:
                assert "desired_design" not in sql and "catalog" not in sql
                assert parameters == ("owner", original.id)
                self._row = _index_row(
                    replace(original, revision=2)
                    if stop in {"stale", "expired_stale"}
                    else original
                )
                reached("workspace")
            elif "SELECT catalog::text" in sql:
                assert parameters == ("owner", original.id, 1)
                self._row = dict(
                    catalog_json="{}" if stop == "corrupt" else original.catalog_json,
                    tables=[],
                )
                reached("catalog")
            elif sql.startswith("UPDATE schemii.snapshot_workspaces"):
                assert "SET desired_design = %s::json, revision = revision + 1" in sql
                assert "WHERE owner_id = %s AND id = %s AND revision = %s" in sql
                assert parameters == (design_json(), "owner", original.id, 1)
                self.connection.state.pending.append("design")
                self._row = dict(revision=2, updated_at=NOW)
                reached("update")
            else:
                pytest.fail("Unexpected SQL in design writer")

        def __exit__(self, *args):
            reached("exit")

    db = _MetadataConnection(_MetadataState())
    db.cursor_instance = Cursor(db)

    def checkout():
        assert not events
        reached("checkout")
        return db

    def authorize(binding):
        BINDING.require_current(binding)
        assert not events or db.closed
        if db.closed and stop == "delivery":
            raise WorkspaceNotFoundError("Revoked during delivery")

    writer = PostgresWorkspaceRepository(checkout)

    def write():
        return write_design(writer, original, authorize=authorize, check=budget.check)

    if stop in (None, "delivery"):
        if stop == "delivery":
            with pytest.raises(WorkspaceNotFoundError, match="delivery"):
                write()
        else:
            assert write() == SnapshotDesignState(
                replace(original, revision=2, updated_at=NOW), design_json()
            )
        assert events == list(_STAGES)
        assert db.closed and db.commits == 1 and db.rollbacks == 0
        assert db.state.durable == ["design"]
        return
    errors = {
        "revoked": WorkspaceNotFoundError,
        "corrupt": WorkspaceStorageUnavailableError,
        "stale": WorkspaceConflictError,
        "expired": SessionEndedError,
        "expired_stale": SessionEndedError,
        "logout": SessionEndedError,
    }
    with pytest.raises(errors.get(stop, SnapshotReadError)):
        write()
    assert db.closed and db.rollbacks == 1 and db.commits == 0
    assert not db.state.durable and not db.state.pending
    if stop in errors:
        assert (
            events[-2]
            == {
                "revoked": "grant",
                "corrupt": "catalog",
                "stale": "session",
                "expired": "session",
                "expired_stale": "session",
                "logout": "commit_session",
            }[stop]
        )
    else:
        assert events[:-1] == list(_STAGES[:-1][: _STAGES.index(stop) + 1])
