"""Model creation and workspace layout share a profile and an owner quota row."""

from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest

from schemii.common.connections.models import PostgresConnectionCreate
from schemii.common.connections.operations import TargetOperation
from schemii.common.connections.service import ConnectionService
from schemii.schemii.workspaces.models import (
    SchemiiWorkspaceLayoutUpdate,
    WorkspaceCreateRecord,
)
from schemii.schemii.workspaces.postgres_store import PostgresWorkspaceRepository
from schemii.schemii.workspaces.store import WorkspaceLayoutGuard, WorkspaceTarget
from schemii.schemoo.models import ModelCreate, ModelDuplicate
from schemii.schemoo.store import ModelLimitError, PostgresModelRepository
from tests.integration.test_metadata_target_checks_postgres import _wait_for_writer


@pytest.mark.parametrize("operation", ["create", "duplicate"])
def test_layout_and_model_writers_lock_profile_before_owner(
    postgres_metadata, monkeypatch, operation
):
    owner = postgres_metadata.owner_id
    factory = postgres_metadata.connection_factory
    connections = ConnectionService(postgres_metadata.repositories.connections, ())
    profile = connections.create(
        owner,
        PostgresConnectionCreate(
            name="Sales",
            host="application-postgres",
            database="sales",
            username="reader",
        ),
    )
    access = connections.for_product("schemii")
    inspect = TargetOperation.INSPECT_CATALOG
    binding = access.check_operation(owner, profile.id, inspect)
    target = dict(
        connection_id=profile.id, database=profile.database, namespace="public"
    )
    workspaces = PostgresWorkspaceRepository(factory)
    workspace = workspaces.create(
        owner,
        WorkspaceCreateRecord(**target),
        expected_connection_revision=profile.revision,
    )
    layout = SchemiiWorkspaceLayoutUpdate(
        expected_revision=workspace.revision,
        expected_connection_revision=profile.revision,
        tables=[{"name": "customers", "x": 12, "y": 30}],
    )
    guard = WorkspaceLayoutGuard(
        target=WorkspaceTarget.from_workspace(workspace),
        authorize=lambda locked: access.check_operation(
            owner, profile.id, inspect, expected=binding, locked=locked
        ),
    )
    models = PostgresModelRepository(factory, maximum_models_per_owner=2)
    source = models.create(owner, ModelCreate(name="Original", **target))
    profile_locked = Event()

    def write_model():
        assert profile_locked.wait(5)
        if operation == "create":
            return models.create(owner, ModelCreate(name="New", **target))
        return models.duplicate(
            owner,
            source.id,
            ModelDuplicate(
                name="Copy",
                expected_revision=source.revision,
                expected_layout_revision=source.layout_revision,
                expected_explore_revision=source.explore_revision,
            ),
        )

    lock_profile = workspaces._lock_profile

    def hold_profile(cursor, owner_id, connection_id):
        row = lock_profile(cursor, owner_id, connection_id)
        profile_locked.set()
        # Let layout request the owner only once PostgreSQL confirms the model
        # writer is waiting for this profile. Owner-first would form a cycle.
        _wait_for_writer(cursor.connection, pending)
        return row

    monkeypatch.setattr(workspaces, "_lock_profile", hold_profile)
    with ThreadPoolExecutor(max_workers=1) as worker:
        pending = worker.submit(write_model)
        saved = workspaces.update_layout(owner, workspace.id, layout, guard=guard)
        created = pending.result(timeout=5)

    assert saved.revision == workspace.revision + 1
    assert workspaces.get(owner, workspace.id).tables == layout.tables
    assert models.get(owner, source.id) == source
    assert models.get(owner, created.id) == created
    with pytest.raises(ModelLimitError):
        models.create(owner, ModelCreate(name="Over quota", **target))
