"""Saved SQLite sources never enter the PostgreSQL design lifecycle."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import FrozenInstanceError, asdict, replace
import json
from unittest.mock import Mock

from pydantic import ValidationError
import pytest

from schemii.common.backends import TargetIdentity, TargetResource
from schemii.common.connections.models import (
    SCHEMII_CONNECTION_OWNER_ID as POOL,
    ManagedSnapshotMetadata,
)
from schemii.common.connections.operations import TargetBinding
from schemii.common.connections.service import ConnectionService
from schemii.common.connections.store import (
    ConnectionInUseError,
    InMemoryConnectionRepository,
)
from schemii.common.sqlite.adapter import SQLiteAdapter
from schemii.common.sqlite.reader import ReadBudget, SnapshotReadError
from schemii.schemii.workspaces.models import (
    SchemiiWorkspaceLayoutUpdate,
    WorkspaceCreateRecord,
)
from schemii.schemii.workspaces.snapshot_models import (
    SnapshotLayoutUpdate,
    SnapshotTablePosition,
)
from schemii.schemii.workspaces.store import (
    InMemoryWorkspaceRepository,
    SnapshotLayoutError,
    WorkspaceConflictError,
    WorkspaceLimitError,
    WorkspaceNotFoundError,
)

TABLE = '  Sales.注文 "2026" ' + "Ω" * 100
VIEW = "Report.total"
PROFILE = ManagedSnapshotMetadata(
    backend="sqlite",
    profile_version=1,
    name="Sales",
    snapshot_id="snapshot_" + "a" * 32,
    generation=2**63 - 1,
)
BINDING = TargetBinding(
    "owner",
    "schemii",
    TargetIdentity(
        TargetResource("sqlite", (PROFILE.snapshot_id,), PROFILE.generation),
        POOL,
        "sqlite_" + "b" * 32,
        1,
        "read_only",
    ),
)


def catalog_json(binding=BINDING, fingerprint="a" * 64):
    # Private adapter dump. The service owns native definition validation.
    return json.dumps(
        {
            "version": 1,
            "identity": asdict(binding.identity),
            "namespace": "main",
            "objects": [
                {
                    "kind": "table",
                    "name": TABLE,
                    "sql": 'CREATE TABLE "'
                    + TABLE.replace('"', '""')
                    + '" ("A.B", value GENERATED ALWAYS AS (1))',
                    "columns": [{"name": "A.B", "declared_type": None}],
                    "foreign_keys": [{"columns": ["A.B", "id"]}],
                },
                {
                    "kind": "view",
                    "name": VIEW,
                    "sql": 'CREATE VIEW "Report.total" AS SELECT 1',
                },
                {"kind": "index", "name": "idx", "sql": None},
                {
                    "kind": "trigger",
                    "name": "update",
                    "sql": None,
                    "warnings": ["protected"],
                },
            ],
            "warnings": ["partial"],
            "fingerprint": fingerprint,
        },
        ensure_ascii=False,
        indent=2,
    )


def save(repository, binding=BINDING, *, authorize=None, document=None, budget=None):
    return repository.create_snapshot(
        binding.actor_id,
        name="Personal diagram",
        binding=binding,
        catalog_json=document if document is not None else catalog_json(binding),
        authorize=authorize or (lambda saved: binding.require_current(saved)),
        check=(budget or ReadBudget.start()).check,
    )


def layout(name=TABLE, revision=1):
    return SnapshotLayoutUpdate(
        expected_revision=revision,
        tables=(SnapshotTablePosition(name=name, x=-1_000_000, y=12.25),),
    )


def test_document_round_trip_preserves_private_source_and_presentation_only():
    repository = InMemoryWorkspaceRepository(max_workspaces_per_owner=1)
    workspace = save(repository)
    assert workspace.id.startswith("sw_")
    assert repository.list("owner") == []
    for method in (repository.get, repository.get_target):
        with pytest.raises(WorkspaceNotFoundError):
            method("owner", workspace.id)
    summary = repository.get_snapshot_summary("owner", workspace.id)
    assert repository.list_snapshots("owner") == [summary]
    assert not hasattr(summary, "catalog_json") and not hasattr(summary, "tables")
    assert TABLE not in repr(workspace) and BINDING.identity.profile_id not in repr(
        summary
    )
    request = layout()
    saved = repository.update_snapshot_layout(
        "owner", workspace.id, request, authorize=BINDING.require_current
    )
    assert saved.revision == 2 and saved.tables == request.tables
    assert saved.catalog_json == workspace.catalog_json == catalog_json()
    assert saved.binding == BINDING and saved.fingerprint == "a" * 64
    with pytest.raises(FrozenInstanceError):
        saved.catalog_json = "{}"
    with pytest.raises(ValidationError):
        saved.tables[0].x = 1
    assert save(repository) == saved
    for operation in (
        lambda: repository.update_snapshot_layout(
            "owner", saved.id, request, authorize=BINDING.require_current
        ),
        lambda: repository.delete_snapshot("owner", saved.id, 1),
    ):
        with pytest.raises(WorkspaceConflictError) as conflict:
            operation()
        assert conflict.value.current_revision == 2
    assert (
        repository.get_snapshot("owner", saved.id, authorize=BINDING.require_current)
        == saved
    )


def test_owner_isolation_and_revocation_preserve_saved_source_until_explicit_removal():
    repository = InMemoryWorkspaceRepository()
    workspace = save(repository)
    denied = Mock(side_effect=WorkspaceNotFoundError("Denied"))
    assert not repository.list_snapshots("other")
    for operation in (
        lambda: repository.get_snapshot_summary("other", workspace.id),
        lambda: repository.get_snapshot("other", workspace.id, authorize=denied),
        lambda: repository.update_snapshot_layout(
            "other", workspace.id, layout(), authorize=denied
        ),
        lambda: repository.delete_snapshot("other", workspace.id, 1),
        lambda: repository.create_snapshot(
            "other",
            name="Other",
            binding=BINDING,
            catalog_json=workspace.catalog_json,
            authorize=denied,
            check=ReadBudget.start().check,
        ),
    ):
        with pytest.raises(WorkspaceNotFoundError):
            operation()
    denied.assert_not_called()
    for operation in (
        lambda: save(repository, authorize=denied),
        lambda: repository.get_snapshot("owner", workspace.id, authorize=denied),
        lambda: repository.update_snapshot_layout(
            "owner", workspace.id, layout(), authorize=denied
        ),
    ):
        with pytest.raises(WorkspaceNotFoundError, match="Denied"):
            operation()
        denied.assert_called_with(BINDING)
    assert (
        repository.get_snapshot(
            "owner", workspace.id, authorize=BINDING.require_current
        )
        == workspace
    )
    repository.delete_snapshot("owner", workspace.id, 1)
    assert repository.list_snapshots("owner") == []


def test_identity_fingerprint_and_actor_are_independent_and_cannot_retarget_saved_work():
    repository = InMemoryWorkspaceRepository()
    original = save(repository)
    identity = BINDING.identity
    for binding in (
        replace(BINDING, identity=replace(identity, profile_id="sqlite_" + "c" * 32)),
        replace(BINDING, identity=replace(identity, revision=2)),
        replace(
            BINDING,
            identity=replace(
                identity, resource=replace(identity.resource, generation=1)
            ),
        ),
        replace(
            BINDING,
            identity=replace(
                identity,
                resource=replace(identity.resource, parts=("snapshot_" + "c" * 32,)),
            ),
        ),
    ):
        with pytest.raises(ValueError, match="binding"):
            save(repository, binding, document=original.catalog_json)
    alias = replace(
        BINDING, identity=replace(identity, profile_id="sqlite_" + "c" * 32)
    )
    other = save(repository, replace(BINDING, actor_id="other"))
    changed = save(repository, document=catalog_json(fingerprint="b" * 64))
    assert len({original.id, other.id, changed.id, save(repository, alias).id}) == 4
    assert save(repository) == original
    assert repository.count_for_connection(POOL, identity.profile_id) == 3
    assert repository.count_for_connection("owner", identity.profile_id) == 0


@pytest.mark.parametrize(
    "change",
    [
        {"namespace": "temp"},
        {"fingerprint": "x" * 64},
        {"rows": [["private"]]},
        {"sha256": "b" * 64},
        {"objects": [{"kind": "table", "name": "t", "rows": [[1]]}]},
        {"warnings": [{"snapshot_sha256": "b" * 64}]},
        {"identity": {}},
    ],
)
def test_only_bound_catalog_envelopes_are_saved(change):
    repository = InMemoryWorkspaceRepository()
    with pytest.raises(ValueError):
        save(repository, document=json.dumps({**json.loads(catalog_json()), **change}))
    assert repository.list_snapshots("owner") == []


@pytest.mark.parametrize(
    "invalid",
    [
        replace(BINDING, product="schemoo"),
        replace(BINDING, identity=replace(BINDING.identity, owner_id="owner")),
        replace(BINDING, identity=replace(BINDING.identity, role="writable")),
        replace(
            BINDING, identity=replace(BINDING.identity, profile_id="pg_" + "d" * 32)
        ),
        replace(
            BINDING,
            identity=replace(
                BINDING.identity, resource=TargetResource("postgresql", ("db",), 1)
            ),
        ),
        replace(
            BINDING,
            identity=replace(
                BINDING.identity,
                resource=TargetResource("sqlite", (PROFILE.snapshot_id,), True),
            ),
        ),
    ],
)
def test_only_managed_read_only_schemii_profiles_are_eligible(invalid):
    with pytest.raises(WorkspaceNotFoundError):
        save(InMemoryWorkspaceRepository(), invalid)


def test_layout_requires_exact_saved_tables_or_views_and_bounded_coordinates():
    repository = InMemoryWorkspaceRepository()
    saved = save(repository)
    for name in (
        TABLE.strip(),
        TABLE.lower(),
        "idx",
        "update",
        "main." + VIEW,
        "unknown",
    ):
        with pytest.raises(SnapshotLayoutError):
            repository.update_snapshot_layout(
                "owner", saved.id, layout(name), authorize=BINDING.require_current
            )
    position = {"name": VIEW, "x": 0, "y": 0}
    for positions in (
        [position] * 2,
        [position] * 10_001,
        [dict(position, name="a\0b")],
        [dict(position, x=True)],
        [dict(position, y=1_000_001)],
        [dict(position, x=float("nan"))],
        [dict(position, sql="SELECT 1")],
        [dict(position, name=str(i) + "x" * 900_000) for i in range(5)],
    ):
        with pytest.raises(ValidationError):
            SnapshotLayoutUpdate(expected_revision=1, tables=positions)
    with pytest.raises(ValidationError):
        repository.update_snapshot_layout(
            "owner",
            saved.id,
            layout().model_copy(update={"expected_revision": True}),
            authorize=BINDING.require_current,
        )
    updated = repository.update_snapshot_layout(
        "owner", saved.id, layout(VIEW), authorize=BINDING.require_current
    )
    assert updated.revision == 2 and updated.tables[0].name == VIEW


def test_layout_byte_limit_survives_revision_growth():
    positions = [dict(name=str(i), x=0, y=0) for i in range(5)]
    size = 4 * 1024 * 1024
    initial = SnapshotLayoutUpdate(expected_revision=9, tables=positions)
    per_name, extra = divmod(size - len(initial.tables_json().encode()), len(positions))
    for position in positions:
        position["name"] += "a" * per_name
    positions[0]["name"] += "b" * extra
    saved = SnapshotLayoutUpdate(expected_revision=9, tables=positions)
    assert len(saved.tables_json().encode()) == size
    reopened = SnapshotLayoutUpdate(
        expected_revision=10, tables=json.loads(saved.tables_json())
    )
    assert reopened.tables == saved.tables
    positions[0]["name"] += "x"
    with pytest.raises(ValidationError, match="too large"):
        SnapshotLayoutUpdate(expected_revision=10, tables=positions)


def test_aggregate_workspace_and_position_quotas_go_both_ways():
    repository = InMemoryWorkspaceRepository(
        max_workspaces_per_owner=2, max_table_positions_per_owner=1
    )
    saved = save(repository)
    pg = repository.create("owner", WorkspaceCreateRecord())
    with pytest.raises(WorkspaceLimitError):
        repository.create("owner", WorkspaceCreateRecord())
    with pytest.raises(WorkspaceLimitError):
        save(repository, document=catalog_json(fingerprint="e" * 64))
    assert repository.create("other", WorkspaceCreateRecord())
    pg_layout = SchemiiWorkspaceLayoutUpdate(
        expected_revision=1,
        expected_connection_revision=1,
        tables=[{"name": "orders", "x": 0, "y": 0}],
    )
    repository.update_snapshot_layout(
        "owner", saved.id, layout(), authorize=BINDING.require_current
    )
    with pytest.raises(WorkspaceLimitError):
        repository.update_layout("owner", pg.id, pg_layout)
    repository.update_snapshot_layout(
        "owner",
        saved.id,
        SnapshotLayoutUpdate(expected_revision=2, tables=[]),
        authorize=BINDING.require_current,
    )
    repository.update_layout("owner", pg.id, pg_layout)
    with pytest.raises(WorkspaceLimitError):
        repository.update_snapshot_layout(
            "owner", saved.id, layout(revision=3), authorize=BINDING.require_current
        )


def test_concurrent_open_is_idempotent_and_rechecks_after_waiting():
    repository = InMemoryWorkspaceRepository(max_workspaces_per_owner=1)
    with ThreadPoolExecutor(max_workers=4) as workers:
        opened = list(workers.map(lambda _: save(repository), range(8)))
        assert len(set(item.id for item in opened)) == 1
        with repository._lock:
            check = Mock()
            waiting = workers.submit(save, repository, authorize=check)
            check.side_effect = WorkspaceNotFoundError("Revoked")
        with pytest.raises(WorkspaceNotFoundError, match="Revoked"):
            waiting.result(timeout=3)
    assert repository.list_snapshots("owner") == [opened[0].summary()]


def test_cancellation_during_authorization_leaves_memory_quota_available():
    repository = InMemoryWorkspaceRepository(max_workspaces_per_owner=1)
    budget = ReadBudget.start()

    def authorize(current):
        BINDING.require_current(current)
        budget.cancel.cancel()

    with pytest.raises(SnapshotReadError) as stopped:
        save(repository, authorize=authorize, budget=budget)
    assert stopped.value.code == "snapshot_cancelled"
    assert not repository.list_snapshots("owner")
    assert save(repository).revision == 1


def test_managed_profile_deletion_requires_removing_every_owners_diagram():
    profiles = InMemoryConnectionRepository()
    repository = InMemoryWorkspaceRepository()
    service = ConnectionService(profiles, (repository,))
    service.set_authority(Mock(enabled=True, is_admin=Mock(return_value=True)))
    profile = profiles.create_snapshot(PROFILE, sha256="c" * 64)
    identity = SQLiteAdapter.identity_for(profile)
    for actor in ("alice", "bob"):
        save(repository, TargetBinding(actor, "schemii", identity))
    dependencies = repository.dependencies_for_connection(POOL, profile.id)
    assert len(dependencies) == 2 and all(
        item.deletion_blocked for item in dependencies
    )
    assert "Personal diagram" not in repr(dependencies) and TABLE not in repr(
        dependencies
    )
    for count, actor in ((2, "alice"), (1, "bob")):
        with pytest.raises(ConnectionInUseError) as failure:
            service.delete_snapshot("admin", profile.id, 1)
        assert failure.value.dependencies == {"schemiiWorkspaces": count}
        repository.delete_snapshot(actor, repository.list_snapshots(actor)[0].id, 1)
    service.delete_snapshot("admin", profile.id, 1)
    assert not profiles.list_snapshots()
