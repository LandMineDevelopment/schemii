"""SQLite desired documents in disposable, test-owned PostgreSQL metadata."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace

from psycopg.errors import CheckViolation
import pytest

from schemii.common.auth.service import AuthService
from schemii.common.auth.sessions import SessionEndedError, WriteSession, _token_hash
from schemii.common.metadata.database import MetadataMigrator, packaged_migrations
from schemii.common.metadata.migrations import MIGRATION_PACKAGE as COMMON
from schemii.common.sqlite.reader import ReadBudget, SnapshotReadError
from schemii.schemii.metadata import MIGRATION_PACKAGE as SCHEMII
from schemii.schemii.workspaces.postgres_store import PostgresWorkspaceRepository
from schemii.schemii.workspaces.snapshot_design import SnapshotDesignState
from schemii.schemii.workspaces.store import (
    WorkspaceConflictError,
    WorkspaceNotFoundError,
)
from schemii.schemer.metadata.migrations import MIGRATION_PACKAGE as SCHEMER
from schemii.schemoo.metadata.migrations import MIGRATION_PACKAGE as SCHEMOO
from tests.integration.test_snapshot_workspaces_postgres import (
    _wait_for_blocked_writer,
    managed as managed,
)
from tests.integration.test_target_profiles_postgres import (
    upgrade_database as upgrade_database,
)
from tests.test_snapshot_design_store import design_json, read_design, write_design
from tests.test_snapshot_workspaces import BINDING, POOL, catalog_json, layout, save


def test_upgrade_preserves_existing_workspace_and_owner_cascade(upgrade_database):
    connect = upgrade_database
    migrations = packaged_migrations((COMMON, SCHEMII, SCHEMOO, SCHEMER))
    MetadataMigrator(connect, migrations[:50]).migrate()
    identity = BINDING.identity
    with connect() as db:
        db.execute(
            "INSERT INTO metadata.users(id, display_name) VALUES ('owner', 'Owner')"
        )
        db.execute(
            """INSERT INTO metadata.postgres_connections
                (id, owner_id, name, ownership, backend, snapshot_id, generation, snapshot_sha256)
                VALUES (%s, %s, 'Sales', 'schemii', 'sqlite', %s, %s, repeat('b', 64))""",
            (
                identity.profile_id,
                POOL,
                *identity.resource.parts,
                identity.resource.generation,
            ),
        )
        db.execute(
            """INSERT INTO schemii.snapshot_workspaces
                (id, owner_id, name, connection_owner_id, connection_id, connection_revision,
                 snapshot_id, generation, fingerprint, catalog, revision, tables)
                VALUES (%s, 'owner', 'Diagram', %s, %s, 1, %s, %s, repeat('a', 64),
                        %s::json, 7, %s::jsonb)""",
            (
                "sw_" + "a" * 32,
                POOL,
                identity.profile_id,
                *identity.resource.parts,
                identity.resource.generation,
                catalog_json(),
                layout().tables_json(),
            ),
        )
        select = "SELECT *, catalog::text AS original FROM schemii.snapshot_workspaces"
        before = db.execute(select).fetchone()
    MetadataMigrator(connect, migrations).migrate()
    with connect() as db:
        assert db.execute(select).fetchone() == {**before, "desired_design": None}
        for invalid in (
            "null",
            "{}",
            design_json(version="1"),
            design_json(binding={}),
            design_json(namespace="temp"),
            design_json(engine="postgresql"),
            design_json(warnings=["x" * (16 * 1024 * 1024)]),
        ):
            with pytest.raises(CheckViolation), db.transaction():
                db.execute(
                    "UPDATE schemii.snapshot_workspaces SET desired_design = %s::json",
                    (invalid,),
                )
        db.execute(
            "UPDATE schemii.snapshot_workspaces SET desired_design = %s::json",
            (design_json(),),
        )
        with pytest.raises(CheckViolation), db.transaction():
            db.execute("UPDATE schemii.snapshot_workspaces SET catalog = catalog")
        db.execute("DELETE FROM metadata.users WHERE id = 'owner'")
        assert db.execute(select).fetchone() is None


def _session(auth, token):
    with auth.store.factory() as db:
        db.execute(
            """INSERT INTO metadata.auth_sessions(token_hash, user_id, expires_at)
               VALUES (%s, 'author', extract(epoch FROM clock_timestamp()) + 3600)""",
            (_token_hash(token),),
        )
    return WriteSession(auth, token)


def test_reopen_exact_design_and_layout_on_a_single_slot(managed):
    connect, _, binding = managed
    checkouts = []

    def one_slot():
        assert all(db.closed for db in checkouts)
        checkouts.append(connect())
        return checkouts[-1]

    auth = AuthService(one_slot, enabled=True, setup_token="unused")
    session = _session(auth, "initiating")

    def authorize(current):
        binding.require_current(current)
        assert auth.connection_access("author", current.identity.profile_id, "schemii")

    writer = PostgresWorkspaceRepository(
        one_slot, max_workspaces_per_owner=1, max_table_positions_per_owner=1
    )
    original = save(writer, binding, authorize=authorize)
    assert read_design(writer, original, authorize=authorize) == SnapshotDesignState(
        original, None
    )
    saved = write_design(writer, original, session=session, authorize=authorize)
    assert saved.workspace == replace(
        original, revision=2, updated_at=saved.workspace.updated_at
    )
    reopened = PostgresWorkspaceRepository(one_slot)
    assert read_design(reopened, original, authorize=authorize) == saved
    assert saved.design_json == design_json()
    for stale in (
        lambda: reopened.update_snapshot_layout(
            "author", original.id, layout(), authorize=authorize
        ),
        lambda: reopened.delete_snapshot("author", original.id, 1),
    ):
        with pytest.raises(WorkspaceConflictError) as caught:
            stale()
        assert caught.value.current_revision == 2
    moved = reopened.update_snapshot_layout(
        "author", original.id, layout(revision=2), authorize=authorize
    )
    assert read_design(writer, original) == SnapshotDesignState(moved, design_json())
    with pytest.raises(WorkspaceConflictError) as caught:
        write_design(writer, saved.workspace, session=session)
    assert caught.value.current_revision == 3
    with pytest.raises(WorkspaceNotFoundError):
        write_design(writer, moved, session=session, source_fingerprint="d" * 64)
    with pytest.raises(WorkspaceNotFoundError):
        read_design(writer, replace(moved, binding=replace(binding, actor_id="other")))
    replacement = design_json(fingerprint="e" * 64)
    edited = write_design(
        writer, moved, session=session, design_json=replacement, authorize=authorize
    )
    assert edited.workspace == replace(
        moved, revision=4, updated_at=edited.workspace.updated_at
    )
    assert edited.workspace.catalog_json == original.catalog_json
    assert read_design(reopened, original) == SnapshotDesignState(
        edited.workspace, replacement
    )
    assert save(reopened, binding) == edited.workspace
    reopened.delete_snapshot("author", original.id, 4)
    assert read_design(writer, save(reopened, binding)).design_json is None
    assert all(db.closed for db in checkouts)


_LOCKS = {
    "profile": "SELECT id FROM metadata.postgres_connections WHERE backend='sqlite'",
    "owner": "SELECT id FROM metadata.users WHERE id='author'",
    "workspace": "SELECT id FROM schemii.snapshot_workspaces WHERE owner_id='author'",
    "grant": "SELECT role_id FROM metadata.auth_role_connections WHERE role_id='reader'",
    "update": "SELECT pg_advisory_xact_lock(434)",
}


@pytest.mark.parametrize(
    "stage,change",
    [(stage, "cancel") for stage in _LOCKS]
    + [("workspace", "disabled"), ("workspace", "split_role")]
    + [
        (stage, change)
        for stage in ("workspace", "update")
        for change in ("logout", "expiry")
    ],
)
def test_post_wait_stop_or_loss_of_authority_preserves_previous_design(
    managed, stage, change
):
    connect, _, binding = managed
    reader = PostgresWorkspaceRepository(connect)
    auth = AuthService(connect, enabled=True, setup_token="unused")
    session = _session(auth, "initiating")
    peer = _session(auth, "peer")
    previous = write_design(reader, save(reader, binding), session=session)
    budget = ReadBudget.start()
    pending = []

    def writer_connection():
        db = connect()
        pending.append(db.info.backend_pid)
        return db

    writer = PostgresWorkspaceRepository(writer_connection)
    if stage == "update":
        # Pause after the real UPDATE has written its new tuple. Cancellation
        # must roll back both the desired document and its revision.
        with connect() as db:
            db.execute("""
                CREATE FUNCTION schemii.wait_for_design_test() RETURNS trigger
                LANGUAGE plpgsql AS $$
                BEGIN
                    PERFORM pg_advisory_xact_lock(434);
                    RETURN NEW;
                END;
                $$;
                CREATE TRIGGER wait_for_design_test
                AFTER UPDATE OF desired_design ON schemii.snapshot_workspaces
                FOR EACH ROW EXECUTE FUNCTION schemii.wait_for_design_test()
            """)
    with ThreadPoolExecutor(max_workers=1) as workers:
        with connect() as blocker:
            if stage == "update":
                blocker.execute(_LOCKS[stage])
            else:
                blocker.execute(_LOCKS[stage] + " FOR UPDATE")
            waiting = workers.submit(
                write_design,
                writer,
                previous.workspace,
                session=session,
                design_json=design_json(fingerprint="b" * 64),
                check=budget.check,
            )
            _wait_for_blocked_writer(blocker, pending)
            if change == "disabled":
                blocker.execute(
                    "UPDATE metadata.auth_accounts SET disabled=true WHERE user_id='author'"
                )
            elif change == "split_role":
                # Other retains product access, but only reader has the grant.
                blocker.execute(
                    "UPDATE metadata.auth_roles SET capabilities='[]' WHERE id='reader'"
                )
            elif change == "logout":
                blocker.execute(
                    "DELETE FROM metadata.auth_sessions WHERE token_hash=%s",
                    (_token_hash("initiating"),),
                )
            elif change == "expiry":
                # The blocked transaction started before this timestamp. A
                # transaction-start now() would still accept the expired row.
                blocker.execute(
                    """UPDATE metadata.auth_sessions
                       SET expires_at=extract(epoch FROM clock_timestamp())
                       WHERE token_hash=%s""",
                    (_token_hash("initiating"),),
                )
            else:
                budget.cancel.cancel()
        expected = {
            "cancel": SnapshotReadError,
            "logout": SessionEndedError,
            "expiry": SessionEndedError,
            "disabled": WorkspaceNotFoundError,
            "split_role": WorkspaceNotFoundError,
        }
        with pytest.raises(expected[change]):
            waiting.result(timeout=3)
    assert len(pending) == 1
    if change in {"disabled", "split_role"}:
        with pytest.raises(WorkspaceNotFoundError):
            read_design(reader, previous.workspace)
        with connect() as db:
            db.execute(
                "UPDATE metadata.auth_accounts SET disabled=false WHERE user_id='author'"
            )
            db.execute(
                """UPDATE metadata.auth_roles SET capabilities='["schemii:access"]' WHERE id='reader'"""
            )
    assert read_design(reader, previous.workspace) == previous
    if change in {"logout", "expiry"}:
        next_edit = write_design(
            reader,
            previous.workspace,
            session=peer,
            design_json=design_json(fingerprint="c" * 64),
        )
        assert next_edit.workspace.revision == 3
        assert read_design(reader, previous.workspace) == next_edit
