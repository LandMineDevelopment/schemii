"""Real metadata lock and admission checks. Only the target catalog is simulated."""

from unittest.mock import Mock
from uuid import uuid4

import pytest

from schemii.common.auth.service import AuthService
from schemii.common.connections.models import PostgresConnectionCreate
from schemii.common.connections.models import SCHEMII_CONNECTION_OWNER_ID as POOL
from schemii.common.connections.operations import TargetOperation
from schemii.common.connections.service import ConnectionService
from schemii.common.metadata.factory import create_metadata_repositories
from schemii.schemii.designs.postgres_store import PostgresDesignRepository
from schemii.schemii.migrations.models import MigrationExecutionCreate
from schemii.schemii.migrations.repository import PostgresMigrationRepository
from schemii.schemii.migrations.service import MigrationService, MigrationServiceError
from schemii.schemii.workspaces.postgres_store import PostgresWorkspaceRepository
from tests.integration.test_metadata_runtime_limits import MIGRATION_PACKAGES
from tests.test_metadata_target_checks import import_workspace, resolve_conflict, review


@pytest.mark.parametrize("managed", [False, True])
def test_one_checkout_from_import_through_drift_and_reservation(
    postgres_metadata, managed, monkeypatch
):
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
        workspace = import_workspace(service, actor, profile)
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
