"""Real metadata lock and admission checks. Only the target catalog is simulated."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from time import monotonic, sleep
from unittest.mock import Mock
from uuid import uuid4

import pytest

from schemii.common.api.errors import ApiProblem
from schemii.common.auth.service import AuthService
from schemii.common.connections.models import PostgresConnectionCreate
from schemii.common.connections.models import SCHEMII_CONNECTION_OWNER_ID as POOL
from schemii.common.connections.operations import TargetOperation
from schemii.common.connections.service import ConnectionService
from schemii.common.metadata.factory import create_metadata_repositories
from schemii.common.postgres.adapter import PostgresAdapter
from schemii.schemii.designs.postgres_store import PostgresDesignRepository
from schemii.schemii.migrations.models import (
    MigrationExecutionCreate,
    MigrationReconciliationRequest,
)
from schemii.schemii.migrations.repository import PostgresMigrationRepository
from schemii.schemii.migrations.service import MigrationService, MigrationServiceError
from schemii.schemii.workspaces.postgres_store import PostgresWorkspaceRepository
from tests.integration.test_metadata_runtime_limits import MIGRATION_PACKAGES
from tests.test_ai_migration_authority import assistant_apply
from tests.test_metadata_target_checks import (
    assistant_write,
    import_workspace,
    resolve_conflict,
    review,
)
from tests.test_migration_drift_resolution import _catalog


@contextmanager
def _writer(postgres_metadata, managed):
    actor = postgres_metadata.owner_id
    owner = POOL if managed else actor
    role, other = uuid4().hex, uuid4().hex
    metadata = create_metadata_repositories(
        dict(postgres_metadata.environment, SCHEMII_METADATA_MAXIMUM_CONNECTIONS="1"),
        migration_packages=MIGRATION_PACKAGES,
    )
    factory = metadata.connection_factory
    profile = None
    try:
        with factory() as db:
            db.execute(
                "INSERT INTO metadata.users(id,display_name) VALUES (%s,'Author')",
                (actor,),
            )
            db.execute(
                "INSERT INTO metadata.auth_accounts(user_id,username,password_hash) VALUES (%s,%s,'unused')",
                (actor, actor),
            )
            for key in (role, other):
                db.execute(
                    """INSERT INTO metadata.auth_roles VALUES (%s,%s,'["schemii:access"]')""",
                    (key, key),
                )
                db.execute(
                    "INSERT INTO metadata.auth_user_roles VALUES (%s,%s)", (actor, key)
                )
        connections = ConnectionService(
            metadata.connections, (), target_policy=metadata.target_policy
        )
        auth = AuthService(factory, enabled=True, setup_token="unused")
        connections.set_authority(auth)
        profile = connections.create(
            owner,
            PostgresConnectionCreate(
                name="Import",
                host="application-postgres",
                database="demo",
                username="reader",
                password="unused",
            ),
        )
        if managed:
            with factory() as db:
                db.execute(
                    "INSERT INTO metadata.auth_role_connections VALUES (%s,%s,%s,true)",
                    (role, profile.id, owner),
                )
        access = connections.for_product("schemii")
        repository = PostgresMigrationRepository(factory)
        service = MigrationService(
            connection_access=access,
            postgres=Mock(),
            repository=repository,
            workspaces=PostgresWorkspaceRepository(factory),
            designs=PostgresDesignRepository(factory),
        )
        service._postgres.introspect.return_value = _catalog("text")
        yield service, profile, role, factory
    finally:
        metadata.close()
        with postgres_metadata.connection_factory() as db:
            db.execute("DELETE FROM schemii.workspaces WHERE owner_id=%s", (actor,))
            db.execute(
                "DELETE FROM metadata.auth_roles WHERE id IN (%s,%s)", (role, other)
            )
            db.execute("DELETE FROM metadata.auth_accounts WHERE user_id=%s", (actor,))
            if profile is not None:
                db.execute(
                    "DELETE FROM metadata.postgres_connections WHERE id=%s AND owner_id=%s",
                    (profile.id, owner),
                )


@pytest.mark.parametrize("managed", [False, True])
def test_one_checkout_from_import_through_drift_and_reservation(
    postgres_metadata, managed, monkeypatch
):
    actor = postgres_metadata.owner_id
    with _writer(postgres_metadata, managed) as (service, profile, role, factory):
        access = service._connections
        auth = access._connections._auth
        repository = service._repository
        workspace = import_workspace(service, actor, profile)
        saved = assistant_write(service, actor, profile, workspace)
        workspace = service._workspaces.get(actor, workspace.id)
        assert workspace.revision == saved["revision"] == 2
        assert workspace.column_orders[0].columns == ["region", "name"]
        assert workspace.tables[0].x == 12
        resolution = resolve_conflict(service, actor, workspace)
        assert resolution.baseline_revision == 2
        binding = access.check_operation(actor, profile.id, TargetOperation.AI_READ)
        plan = review(
            service, actor, workspace, resolution.design_revision, expected=binding
        )
        assert repository.get_plan(actor, plan.id).authority.target_binding == binding
        request = MigrationExecutionCreate(review_digest=plan.review_digest)
        receipt = service.create_execution(actor, plan.id, request)
        assert receipt.status == "reserved"
        assert service.create_execution(actor, plan.id, request).id == receipt.id

        # Commit the loss of access from a separate actor just before the writer
        # takes its grant lock. Even returning an existing receipt needs this check.
        method = "lock_authoring_grant" if managed else "lock_capability"
        lock = getattr(auth, method)

        def revoke_then_lock(*args):
            assert factory.admission_snapshot().active == 1
            with postgres_metadata.connection_factory() as peer:
                if managed:
                    # The other role still has product access but no grant.
                    peer.execute(
                        "UPDATE metadata.auth_roles SET capabilities='[]' WHERE id=%s",
                        (role,),
                    )
                else:
                    peer.execute(
                        "UPDATE metadata.auth_accounts SET disabled=true WHERE user_id=%s",
                        (actor,),
                    )
            return lock(*args)

        monkeypatch.setattr(auth, method, revoke_then_lock)
        with pytest.raises(MigrationServiceError) as denied:
            service.create_execution(actor, plan.id, request)
        assert denied.value.code == "connection_not_found"
        assert len(repository.list_executions(actor, workspace.id, 10)) == 1
        state = factory.admission_snapshot()
        assert state.peak_active == 1 and state.active == state.rejected == 0


def _wait_for_writer(peer, pending):
    """Observe this transaction blocking the writer, without a timing assumption."""
    deadline = monotonic() + 5
    while monotonic() < deadline:
        if pending.done():
            pending.result()
            pytest.fail("Workspace write completed without waiting for the row lock")
        if peer.execute(
            "SELECT 1 FROM pg_locks WHERE NOT granted "
            "AND pg_backend_pid() = ANY(pg_blocking_pids(pid))"
        ).fetchone():
            return
        sleep(0.01)
    pytest.fail("Workspace writer never waited for the row lock")


def test_assistant_reservation_rechecks_after_workspace_lock(
    postgres_metadata, monkeypatch
):
    actor = postgres_metadata.owner_id
    with _writer(postgres_metadata, managed=True) as (service, profile, _, factory):
        workspace = import_workspace(service, actor, profile)
        plan = review(service, actor, workspace, 1)
        approved = assistant_apply(service, actor, plan)
        with (
            monkeypatch.context() as patch,
            ThreadPoolExecutor(max_workers=1) as worker,
        ):
            with postgres_metadata.connection_factory() as peer:
                peer.execute(
                    "SELECT id FROM schemii.workspaces WHERE id=%s FOR UPDATE",
                    (workspace.id,),
                )
                pending = worker.submit(approved.execute)
                _wait_for_writer(peer, pending)
                assert factory.admission_snapshot().active == 1
                patch.setattr(
                    PostgresAdapter,
                    "operations",
                    PostgresAdapter.operations - {TargetOperation.AI_WRITE},
                )
            with pytest.raises(MigrationServiceError) as denied:
                pending.result(timeout=5)
            assert denied.value.code == "target_operation_unsupported"
            assert service.get_plan(actor, plan.id).status == "reviewable"
            assert service.list_executions(actor, workspace.id, 1) == []
            service._postgres.execute_migration.assert_not_called()

        receipt = assistant_apply(service, actor, plan).execute()
        request = MigrationExecutionCreate(review_digest=plan.review_digest)
        assert (
            service.create_execution(actor, plan.id, request).id == receipt.resource_id
        )
        queued = service._repository.get_execution(actor, receipt.resource_id)
        assert queued.target_identity is None
        assert queued.assistant_target == service._connections.check_operation(
            actor, profile.id, TargetOperation.AI_READ
        )

        # Cancelling unstarted work must wait on the receipt itself. Revoke
        # review while it is blocked and verify that the queue stays intact.
        recovery = MigrationReconciliationRequest(
            expected_execution_revision=queued.execution.revision
        )
        with ThreadPoolExecutor(max_workers=1) as worker:
            with postgres_metadata.connection_factory() as peer:
                peer.execute(
                    "SELECT id FROM schemii.migration_executions WHERE id=%s FOR UPDATE",
                    (receipt.resource_id,),
                )
                pending = worker.submit(
                    service.reconcile_execution,
                    actor,
                    receipt.resource_id,
                    recovery,
                    expected=queued.assistant_target,
                )
                _wait_for_writer(peer, pending)
                assert factory.admission_snapshot().active == 1
                monkeypatch.setattr(
                    PostgresAdapter,
                    "operations",
                    PostgresAdapter.operations - {TargetOperation.MIGRATION_REVIEW},
                )
            with pytest.raises(MigrationServiceError) as denied:
                pending.result(timeout=5)
            assert denied.value.code == "target_operation_unsupported"
        assert service._repository.get_execution(actor, receipt.resource_id) == queued
        cancelled = service.reconcile_execution(actor, receipt.resource_id, recovery)
        assert cancelled.error_code == "migration_never_started"
        with factory() as db:
            assert (
                db.execute(
                    "SELECT 1 FROM schemii.migration_executions WHERE id=%s AND target_identity IS NOT NULL",
                    (receipt.resource_id,),
                ).fetchone()
                is None
            )
        state = factory.admission_snapshot()
        assert state.peak_active == 1 and state.active == state.rejected == 0


@pytest.mark.parametrize("stage", ["import", "layout"])
def test_assistant_write_rechecks_after_metadata_wait(
    postgres_metadata, monkeypatch, stage
):
    actor = postgres_metadata.owner_id
    with _writer(postgres_metadata, managed=True) as (service, profile, role, factory):
        workspace = None
        if stage == "layout":
            created = assistant_write(service, actor, profile)
            workspace = service._workspaces.get(actor, created["workspace"]["id"])
        with ThreadPoolExecutor(max_workers=1) as worker:
            with postgres_metadata.connection_factory() as peer:
                if stage == "layout":
                    peer.execute(
                        "SELECT id FROM schemii.workspaces WHERE id=%s FOR UPDATE",
                        (workspace.id,),
                    )
                else:
                    peer.execute(
                        "SELECT id FROM metadata.users WHERE id=%s FOR UPDATE", (actor,)
                    )
                pending = worker.submit(
                    assistant_write, service, actor, profile, workspace
                )
                _wait_for_writer(peer, pending)
                assert factory.admission_snapshot().active == 1
                if stage == "layout":
                    peer.execute(
                        "UPDATE metadata.auth_role_connections SET allow_authoring=false WHERE role_id=%s",
                        (role,),
                    )
                else:
                    monkeypatch.setattr(
                        PostgresAdapter,
                        "operations",
                        PostgresAdapter.operations - {TargetOperation.AI_READ},
                    )
            with pytest.raises(ApiProblem) as denied:
                pending.result(timeout=5)
        if stage == "layout":
            assert denied.value.code == "connection_not_found"
            assert service._workspaces.get(actor, workspace.id) == workspace
        else:
            assert denied.value.code == "target_operation_unsupported"
            assert service._workspaces.list(actor) == []
            with factory() as db:
                assert (
                    db.execute(
                        """
                    SELECT 1 FROM schemii.workspace_designs WHERE owner_id=%s
                    UNION ALL SELECT 1 FROM schemii.workspace_design_layouts WHERE owner_id=%s
                    UNION ALL SELECT 1 FROM schemii.workspace_schema_baselines WHERE owner_id=%s
                    """,
                        (actor,) * 3,
                    ).fetchone()
                    is None
                )
        state = factory.admission_snapshot()
        assert state.peak_active == 1 and state.active == state.rejected == 0
