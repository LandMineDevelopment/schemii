"""Post-lock target checks must use the metadata writer's only checkout."""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from schemii.common.api.errors import ApiProblem
from schemii.common.auth.service import AuthService
from schemii.common.backends import BackendRegistry
from schemii.common.connections.models import SCHEMII_CONNECTION_OWNER_ID as POOL
from schemii.common.connections.operations import TargetOperation
from schemii.common.connections.service import LockedConnection, ProductConnectionAccess
from schemii.common.connections.store import ConnectionNotFoundError
from schemii.schemii.ai.app_actions import execute_action
from schemii.schemii.designs.models import SchemiiDesignReplace
from schemii.schemii.designs.store import InMemoryDesignRepository
from schemii.schemii.migrations.models import (
    MigrationDriftResolutionRequest,
    MigrationExecutionCreate,
    MigrationPlanCreate,
    MigrationReconciliationRequest,
)
from schemii.schemii.migrations.repository import (
    InMemoryMigrationRepository,
    PostgresMigrationRepository,
)
from schemii.schemii.migrations.service import MigrationService, MigrationServiceError
from schemii.schemii.workspaces.models import WorkspaceCreateRecord
from schemii.schemii.workspaces.postgres_store import PostgresWorkspaceRepository
from schemii.schemii.workspaces.store import InMemoryWorkspaceRepository
from tests.test_migration_drift_resolution import _catalog
from tests.test_schemii_managed_background_connections import _user
from tests.test_workspace_import_transactions import _MetadataConnection, _MetadataState
from tests.test_workspace_operations import VersionedAdapter, workspace_connections


ACTOR = "author"
CONNECTION = "pg_" + "1" * 32


def import_workspace(service, actor, profile):
    binding = service._connections.check_operation(
        actor, profile.id, TargetOperation.INSPECT_CATALOG
    )
    return service.create_import_workspace(
        actor,
        WorkspaceCreateRecord(
            connection_owner_id=profile.owner_id,
            connection_id=profile.id,
            database=profile.database,
            namespace="public",
        ),
        binding,
        _catalog("text"),
    )


def review(service, actor, workspace, revision, *, expected=None):
    return service.create_plan(
        actor,
        workspace.id,
        MigrationPlanCreate(
            expected_workspace_revision=workspace.revision,
            expected_design_revision=revision,
        ),
        expected=expected,
    )


def resolve_conflict(service, actor, workspace, *, expected=None):
    design = service._designs.get(actor, workspace.id)
    desired = design.content.model_copy(deep=True)
    desired.tables[0].columns[0].data_type = "character varying(80)"
    edited = service._designs.replace(
        actor,
        workspace.id,
        SchemiiDesignReplace(expected_design_revision=design.revision, content=desired),
    )
    service._postgres.introspect.return_value = _catalog("character varying(40)")
    blocked = review(service, actor, workspace, edited.revision)
    assert blocked.status == "blocked" and blocked.conflicts
    return service.resolve_drift(
        actor,
        blocked.id,
        MigrationDriftResolutionRequest(
            expected_design_revision=edited.revision,
            review_digest=blocked.review_digest,
            resolutions=[
                {"conflict_id": item.id, "resolution": "pull_live"}
                for item in blocked.conflicts
            ],
        ),
        expected=expected,
    )


def _service(managed):
    owner = POOL if managed else ACTOR
    connections = workspace_connections(owner, CONNECTION, "demo")
    connections.backends = BackendRegistry({"postgresql": VersionedAdapter})
    auth = AuthService(enabled=True, setup_token="unused")
    connections.set_authority(auth)
    with auth.store.transaction(write=True) as state:
        state["users"][ACTOR] = _user(ACTOR)
        state["roles"]["author"] = dict(
            id="author",
            name="Author",
            capabilities=["schemii:access"],
            user_ids=[ACTOR],
            connections=[
                dict(owner_id=POOL, connection_id=CONNECTION, allow_authoring=True)
            ]
            if managed
            else [],
        )
    designs = InMemoryDesignRepository()
    service = MigrationService(
        connection_access=connections.for_product("schemii"),
        postgres=Mock(),
        repository=InMemoryMigrationRepository(designs),
        workspaces=InMemoryWorkspaceRepository(designs=designs),
        designs=designs,
    )
    service._postgres.introspect.return_value = _catalog("text")
    return service, connections.get(owner, CONNECTION)


@pytest.mark.parametrize("managed", [False, True])
def test_unauthenticated_mode_allows_only_the_actors_private_profile(managed):
    service, profile = _service(managed)
    access = service._connections
    expected = access.check_operation(
        ACTOR, CONNECTION, TargetOperation.INSPECT_CATALOG
    )
    access._connections.set_authority(AuthService(enabled=False))
    locked = LockedConnection(Mock(), profile)

    def recheck():
        return access.check_operation(
            ACTOR,
            CONNECTION,
            TargetOperation.INSPECT_CATALOG,
            expected=expected,
            locked=locked,
        )

    if managed:
        with pytest.raises(ConnectionNotFoundError):
            recheck()
    else:
        assert recheck() == expected
    locked.cursor.execute.assert_not_called()


@pytest.mark.parametrize(
    "stage,managed,change,error",
    [
        (stage, managed, change, error)
        for stage in ("import", "plan", "reserve", "drift")
        for managed, change, error in (
            (False, "disabled", "connection_not_found"),
            (True, "revoked", "connection_not_found"),
            (True, "role", "connection_changed"),
            (False, "generation", "connection_changed"),
        )
    ]
    + [
        ("plan", True, "ai_read", "target_operation_unsupported"),
        ("reserve", True, "ai_read", "target_operation_unsupported"),
        ("reserve", True, "ai_write", "target_operation_unsupported"),
        ("cancel", True, "ai_read", "target_operation_unsupported"),
        ("drift", True, "ai_read", "target_operation_unsupported"),
        ("import", True, "ai_read", "target_operation_unsupported"),
        ("layout", False, "disabled", "connection_not_found"),
        ("layout", True, "revoked", "connection_not_found"),
        ("layout", True, "role", "target_changed"),
        ("layout", False, "generation", "target_changed"),
        ("layout", True, "ai_read", "target_operation_unsupported"),
        ("layout", True, "namespace", "target_changed"),
    ],
)
def test_post_lock_denials_use_one_checkout(monkeypatch, stage, managed, change, error):
    service, profile = _service(managed)
    memory = service._repository
    connection = _MetadataConnection(_MetadataState())
    cursor = connection.cursor()
    execute = cursor.execute
    row = profile.model_dump(exclude={"credential_stored"})
    row["database_name"] = row.pop("database")
    if change == "role":
        row["username"] = "other_role"
    locks = []

    def query(sql, params=()):
        execute(sql, params)
        statement = connection.statements[-1]
        if "FROM metadata.postgres_connections" in statement:
            assert "FOR UPDATE" in statement
            assert params == (profile.owner_id, CONNECTION)
            cursor._row = row
            if not locks:
                locks.append("profile")
        elif "FROM schemii.workspaces" in statement and "FOR UPDATE" in statement:
            locks.append("workspace")
            cursor._row = {"id": params[1]}
            if stage == "layout":
                assert "FOR SHARE OF target" in statement
                cursor._row.update(
                    revision=1,
                    connection_owner_id=profile.owner_id,
                    connection_id=profile.id,
                    database_name=profile.database,
                    namespace="changed" if change == "namespace" else "public",
                )
            if change == "ai_read":
                _disable_ai(monkeypatch)
        elif "INSERT INTO schemii.workspace_design_imports" in statement:
            if change == "ai_read":
                _disable_ai(monkeypatch)
        elif "FROM metadata.users" in statement and "FOR UPDATE" in statement:
            locks.append("owner")
        elif statement.startswith("SELECT workspace_id, connection_owner_id"):
            record = memory.get_plan(*params)
            cursor._row = dict(
                workspace_id=record.plan.workspace_id,
                connection_owner_id=profile.owner_id,
                connection_id=CONNECTION,
            )
        elif statement.startswith("SELECT p.connection_owner_id, p.connection_id"):
            cursor._row = dict(
                connection_owner_id=profile.owner_id, connection_id=CONNECTION
            )
        elif (
            "FROM schemii.migration_executions" in statement
            and "FOR UPDATE" in statement
        ):
            locks.append("receipt")
            _disable_ai(monkeypatch)
            queued = memory.get_execution(*params)
            cursor._row = dict(
                queued.execution.model_dump(),
                owner_id=ACTOR,
                confirmed_review_digest=queued.confirmed_review_digest,
                destructive_confirmed=False,
                external_changes_confirmed=False,
                target_xid=None,
                error_detail=None,
                intended_result=None,
                lease_owner=None,
                lease_expires_at=None,
                target_identity=None,
            )
        elif "FROM schemii.migration_plans" in statement and "FOR UPDATE" in statement:
            locks.append("plan")
            if change == "ai_write":
                monkeypatch.setattr(
                    VersionedAdapter,
                    "operations",
                    VersionedAdapter.operations - {TargetOperation.AI_WRITE},
                )
            record = memory.get_plan(*params)
            cursor._row = dict(
                owner_id=ACTOR,
                baseline_id=record.baseline_id,
                status=record.plan.status,
                review_document=record.plan.model_dump_json(),
                authority_document=durable._authority_document(record.authority),
            )
        elif "FROM schemii.workspace_designs" in statement:
            cursor._row = {"revision": service._designs.get(*params).revision}
        elif "FROM schemii.workspace_design_history_state" in statement:
            locks.append("history")
        elif "metadata.auth_accounts" in statement:
            if locks[-1] != "grant":
                locks.append("grant")
            assert "FOR SHARE" in statement and "NOT a.disabled" in statement
            assert ACTOR in params and "schemii:access" in params
            if managed:
                assert (
                    "g.allow_authoring" in statement and "r.id=g.role_id" in statement
                )
                assert POOL in params and CONNECTION in params
            if change == "generation":
                monkeypatch.setattr(VersionedAdapter, "generation", 2)
            cursor._row = None if change in {"disabled", "revoked"} else {"ok": 1}

    cursor.execute = query

    def acquire():
        assert not connection.closed
        # All preflight reads succeeded. No fresh checkout is available while writing.
        monkeypatch.setattr(
            ProductConnectionAccess, "get", lambda *_: pytest.fail("nested checkout")
        )
        return connection

    durable = PostgresMigrationRepository(acquire)
    if stage in {"import", "layout"}:
        workspace = (
            import_workspace(service, ACTOR, profile) if stage == "layout" else None
        )
        # Keep the real preflight reads and substitute only the durable writer.
        writer = PostgresWorkspaceRepository(acquire)
        method = "create_import" if stage == "import" else "update_layout"
        monkeypatch.setattr(service._workspaces, method, getattr(writer, method))
    else:
        workspace = import_workspace(service, ACTOR, profile)
        method = {
            "plan": "create_plan",
            "reserve": "reserve_execution",
            "cancel": "transition_execution",
            "drift": "reconcile_drift",
        }[stage]
        monkeypatch.setattr(memory, method, getattr(durable, method))

    assistant = stage == "layout" or (stage == "import" and change == "ai_read")
    expected = (
        service._connections.check_operation(ACTOR, CONNECTION, TargetOperation.AI_READ)
        if change in {"ai_read", "ai_write"} and not assistant
        else None
    )
    with pytest.raises(ApiProblem if assistant else MigrationServiceError) as denied:
        if assistant:
            assistant_write(service, ACTOR, profile, workspace)
        elif stage == "import":
            import_workspace(service, ACTOR, profile)
        elif stage == "plan":
            review(service, ACTOR, workspace, 1, expected=expected)
        elif stage == "reserve":
            plan = review(service, ACTOR, workspace, 1)
            service.create_execution(
                ACTOR,
                plan.id,
                MigrationExecutionCreate(review_digest=plan.review_digest),
                expected=expected,
            )
        elif stage == "cancel":
            plan = review(service, ACTOR, workspace, 1)
            receipt = service.create_execution(
                ACTOR,
                plan.id,
                MigrationExecutionCreate(review_digest=plan.review_digest),
            )
            service.reconcile_execution(
                ACTOR,
                receipt.id,
                MigrationReconciliationRequest(
                    expected_execution_revision=receipt.revision
                ),
                expected=expected,
            )
        else:
            resolve_conflict(service, ACTOR, workspace, expected=expected)
    assert denied.value.code == error
    assert (
        locks
        == {
            "import": ["profile", "owner", "grant"],
            "layout": ["profile", "owner", "workspace"]
            + ([] if change == "namespace" else ["grant"]),
            "plan": ["profile", "workspace", "grant"],
            "reserve": ["profile", "workspace", "plan", "grant"],
            "cancel": ["profile", "receipt", "grant"],
            "drift": ["profile", "workspace", "plan", "history", "grant"],
        }[stage]
    )
    assert connection.closed and connection.rollbacks == 1 and connection.commits == 0
    assert not connection.state.pending and not connection.state.durable
    assert not any(
        sql.startswith(
            (
                "INSERT INTO schemii.migration_plans",
                "INSERT INTO schemii.migration_executions",
                "UPDATE schemii.migration_plans",
                "UPDATE schemii.migration_executions",
                "INSERT INTO schemii.drift_reconciliations",
                "DELETE FROM schemii.workspace_table_",
                "UPDATE schemii.workspaces",
            )
        )
        for sql in connection.statements
    )


def _disable_ai(monkeypatch):
    monkeypatch.setattr(
        VersionedAdapter,
        "operations",
        VersionedAdapter.operations - {TargetOperation.AI_READ},
    )


def assistant_write(service, actor, profile, workspace=None):
    """Dispatch through the real application action, including target resolution."""
    services = SimpleNamespace(
        connections=service._connections._connections,
        postgres=service._postgres,
        workspaces=service._workspaces,
        designs=service._designs,
        migrations=service,
    )
    if workspace is None:
        operation = "open_postgres_workspace"
        args = {"body": {"connectionId": profile.id, "namespace": "public"}}
    else:
        operation = "update_browser_layout"
        args = {
            "workspaceId": workspace.id,
            "body": {
                "expectedRevision": workspace.revision,
                "expectedConnectionRevision": profile.revision,
                "tables": [{"name": "customers", "x": 12, "y": 30}],
                "columnOrders": [{"name": "customers", "columns": ["region", "name"]}],
            },
        }
    return execute_action(services, actor, None, {"operation": operation, "args": args})


@pytest.mark.parametrize("stage", ["layout", "import"])
@pytest.mark.parametrize(
    "change,error",
    [
        ("grant", "connection_not_found"),
        ("ai_read", "target_operation_unsupported"),
        ("catalog", "target_operation_unsupported"),
    ],
)
def test_assistant_write_denial_preserves_workspace_and_design(
    monkeypatch, stage, change, error
):
    service, profile = _service(managed=True)
    workspaces, designs = service._workspaces, service._designs
    workspace = import_workspace(service, ACTOR, profile) if stage == "layout" else None
    before = workspaces.list(ACTOR)
    baselines = dict(service._repository._baselines)
    initialized = []

    def revoke():
        if change == "grant":
            auth = service._connections._connections._auth
            with auth.store.transaction(write=True) as state:
                state["roles"]["author"]["connections"] = []
        elif change == "ai_read":
            _disable_ai(monkeypatch)
        else:
            monkeypatch.setattr(
                VersionedAdapter,
                "operations",
                VersionedAdapter.operations - {TargetOperation.INSPECT_CATALOG},
            )

    if stage == "layout":
        update = workspaces.update_layout

        def wait_for_writer(*args, **kwargs):
            revoke()
            return update(*args, **kwargs)

        monkeypatch.setattr(workspaces, "update_layout", wait_for_writer)
    else:
        initialize = designs.initialize

        def after_initialize(owner_id, workspace_id, *args):
            result = initialize(owner_id, workspace_id, *args)
            initialized.append(workspace_id)
            revoke()
            return result

        monkeypatch.setattr(designs, "initialize", after_initialize)

    with pytest.raises(ApiProblem) as denied:
        assistant_write(service, ACTOR, profile, workspace)
    assert denied.value.code == error
    service._postgres.introspect.assert_called_once()
    assert workspaces.list(ACTOR) == before
    assert service._repository._baselines == baselines
    if stage == "import":
        (key,) = initialized
        assert designs.get(ACTOR, key).revision == 0
        assert designs.get_layout(ACTOR, key).revision == 0
        assert (ACTOR, key) not in designs._history


@pytest.mark.parametrize("change", ["before_lookup", "generation", "ai_read"])
def test_assistant_review_rechecks_after_credential_wait(monkeypatch, change):
    service, profile = _service(managed=True)
    workspace = import_workspace(service, ACTOR, profile)
    expected = service._connections.check_operation(
        ACTOR, profile.id, TargetOperation.AI_READ
    )
    repository = service._connections._connections._repository
    resolve = repository.resolve
    if change == "before_lookup":
        monkeypatch.setattr(VersionedAdapter, "generation", 2)

    def change_during_wait(*args):
        if change == "before_lookup":
            pytest.fail("stale assistant evidence reached credential resolution")
        resolved = resolve(*args)
        if change == "generation":
            monkeypatch.setattr(VersionedAdapter, "generation", 2)
        else:
            _disable_ai(monkeypatch)
        return resolved

    monkeypatch.setattr(repository, "resolve", change_during_wait)
    with pytest.raises(MigrationServiceError) as denied:
        review(service, ACTOR, workspace, 1, expected=expected)
    assert denied.value.code == (
        "connection_changed" if change != "ai_read" else "target_operation_unsupported"
    )
    service._postgres.introspect.assert_not_called()
    if change == "ai_read":
        assert review(service, ACTOR, workspace, 1).status == "reviewable"


@pytest.mark.parametrize("managed", [False, True])
def test_assistant_review_preserves_the_resolved_binding(managed):
    service, profile = _service(managed)
    workspace = import_workspace(service, ACTOR, profile)
    resolution = resolve_conflict(service, ACTOR, workspace)
    expected = service._connections.check_operation(
        ACTOR, profile.id, TargetOperation.AI_READ
    )
    plan = review(
        service, ACTOR, workspace, resolution.design_revision, expected=expected
    )
    assert (
        service._repository.get_plan(ACTOR, plan.id).authority.target_binding
        == expected
    )
    receipt = service.create_execution(
        ACTOR, plan.id, MigrationExecutionCreate(review_digest=plan.review_digest)
    )
    assert receipt.status == "reserved"
