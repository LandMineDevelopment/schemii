from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from threading import Barrier, Event
from types import SimpleNamespace
from typing import Any, Iterator
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient

from schemii.common.connections.service import ConnectionService
from schemii.common.connections.store import ConnectionNotFoundError, InMemoryConnectionRepository
from schemii.common.metadata.factory import MetadataRepositories
from schemii.common.metadata.models import Principal, get_current_principal
from schemii.common.postgres.errors import (
    PostgresCatalogValidationError,
    PostgresCommitUncertainError,
    PostgresMigrationPreconditionError,
    PostgresMigrationStaleError,
)
from schemii.common.postgres.gateway import (
    PostgresMigrationResult,
    PostgresTransactionRecovery,
    PsycopgPostgresGateway,
)
from schemii.common.postgres.models import (
    PostgresColumn,
    PostgresFunction,
    PostgresMaterializedView,
    PostgresTable,
    PostgresView,
    build_postgres_catalog,
)
from schemii.main import ApplicationServices, create_app
from schemii.schemii.designs.importer import import_postgres_catalog
from schemii.schemii.designs.models import (
    DesignColumn,
    DesignFunction,
    DesignView,
    SchemiiDesignContent,
)
from schemii.schemii.designs.store import design_fingerprint
from schemii.schemii.migrations.models import (
    MigrationExecutionCreate,
    MigrationPlan,
    MigrationPlanCreate,
)
from schemii.schemii.migrations.repository import (
    ExecutionWork,
    InMemoryMigrationRepository,
    MigrationConflictError,
    MigrationNotFoundError,
    PlanAuthority,
    PlanRecord,
)
from schemii.schemii.migrations.service import MigrationService, MigrationServiceError
from schemii.schemii.migrations.worker import MigrationExecutionWorker
from schemii.schemii.workspaces.models import (
    WorkspaceCreateRecord,
    SchemiiWorkspaceLayoutUpdate,
)
from schemii.schemii.workspaces.store import (
    InMemoryWorkspaceRepository,
    WorkspaceMutationBlockedError,
    WorkspaceNotFoundError,
)


NOW = datetime(2026, 1, 1, tzinfo=timezone.utc)
OWNER_ID = "user-test"
WORKSPACE_ID = "ws_" + "1" * 32
CONNECTION_ID = "pg_" + "2" * 32
PLAN_ID = "mpl_" + "3" * 32
REVIEW_DIGEST = "4" * 64
WORKER_ID = "mls_" + "6" * 32
TARGET_IDENTITY = {
    "database": "analytics",
    "database_oid": "16384",
    "server_version_num": "170002",
    "server_address": "10.0.0.12",
    "server_port": 5432,
}


def _catalog(*, server_version: str = "17.2", server_version_num: int = 170002) -> Any:
    return build_postgres_catalog(
        database="analytics",
        namespace="public",
        server_version=server_version,
        server_version_num=server_version_num,
        server_timezone="UTC",
        tables=(),
        relationships=(),
        functions=(),
        views=(),
        materialized_views=(),
        captured_at=NOW,
    )


def _single_table_catalog() -> Any:
    return build_postgres_catalog(
        database="analytics",
        namespace="public",
        server_version="17.2",
        server_version_num=170002,
        server_timezone="UTC",
        tables=(
            PostgresTable(
                namespace="public",
                name="events",
                kind="table",
                is_partition=False,
                columns=(
                    PostgresColumn(
                        name="id",
                        ordinal=1,
                        data_type="bigint",
                        nullable=False,
                    ),
                ),
            ),
        ),
        relationships=(),
        functions=(),
        views=(),
        materialized_views=(),
        captured_at=NOW,
    )


def _plan_record(
    *,
    destructive: bool = False,
    external_acknowledgement: bool = False,
    plan_id: str = PLAN_ID,
    workspace_id: str = WORKSPACE_ID,
    baseline_id: str = "mbl_" + "5" * 32,
    baseline_revision: int = 1,
    workspace_revision: int = 1,
    catalog: Any | None = None,
    required_empty_tables: tuple[str, ...] = (),
) -> PlanRecord:
    content = SchemiiDesignContent()
    fingerprint = design_fingerprint(content)
    catalog = catalog or _catalog()
    plan = MigrationPlan(
        id=plan_id,
        workspace_id=workspace_id,
        status="reviewable",
        workspace_revision=workspace_revision,
        design_revision=1,
        design_fingerprint=fingerprint,
        baseline_revision=baseline_revision,
        catalog_fingerprint=catalog.fingerprint,
        merged_design_fingerprint=fingerprint,
        review_digest=REVIEW_DIGEST,
        drift_status="compatible" if external_acknowledgement else "none",
        complete=True,
        apply_capable=True,
        destructive=destructive,
        requires_external_change_acknowledgement=external_acknowledgement,
        steps=[],
        external_changes=[],
        conflicts=[],
        warnings=[],
        blocking_differences=[],
        created_at=NOW,
        expires_at=NOW + timedelta(hours=1),
    )
    return PlanRecord(
        owner_id=OWNER_ID,
        baseline_id=baseline_id,
        plan=plan,
        authority=PlanAuthority(
            baseline_content=content,
            desired_content=content,
            merged_content=content,
            live_content=content,
            live_catalog=catalog,
            allow_destructive=destructive,
            connection_id=CONNECTION_ID,
            connection_revision=1,
            database="analytics",
            namespace="public",
            required_empty_tables=required_empty_tables,
        ),
    )


class _WorkspaceRepository:
    def __init__(
        self,
        *,
        revision: int = 1,
        connection_id: str = CONNECTION_ID,
        database: str = "analytics",
        namespace: str = "public",
    ) -> None:
        self.revision = revision
        self.connection_id = connection_id
        self.database = database
        self.namespace = namespace

    def get(self, owner_id: str, workspace_id: str) -> Any:
        assert (owner_id, workspace_id) == (OWNER_ID, WORKSPACE_ID)
        return SimpleNamespace(
            revision=self.revision,
            connection_id=self.connection_id,
            database=self.database,
            namespace=self.namespace,
            import_summary=SimpleNamespace(complete=True),
        )


class _MissingWorkspaceRepository:
    def get(self, owner_id: str, workspace_id: str) -> Any:
        del owner_id, workspace_id
        raise WorkspaceNotFoundError("Workspace was not found")


class _DesignRepository:
    def __init__(
        self,
        fingerprint: str,
        *,
        workspace_id: str = WORKSPACE_ID,
        revision: int = 1,
        content: SchemiiDesignContent | None = None,
    ) -> None:
        self._fingerprint = fingerprint
        self._workspace_id = workspace_id
        self._revision = revision
        self._content = content or SchemiiDesignContent()
        self.replace_calls = 0

    def get(self, owner_id: str, workspace_id: str) -> Any:
        assert (owner_id, workspace_id) == (OWNER_ID, self._workspace_id)
        return SimpleNamespace(
            revision=self._revision,
            fingerprint=self._fingerprint,
            content=self._content,
        )

    def replace(self, *_args: Any, **_kwargs: Any) -> Any:
        self.replace_calls += 1
        self._revision += 1
        self._fingerprint = design_fingerprint(self._content)
        return self.get(OWNER_ID, self._workspace_id)


class _ConcurrentDesignRepository:
    """Expose a newer desired design and reject any attempt to overwrite it."""

    def __init__(self) -> None:
        self.replace_calls = 0

    def get(self, owner_id: str, workspace_id: str) -> Any:
        assert (owner_id, workspace_id) == (OWNER_ID, WORKSPACE_ID)
        return SimpleNamespace(revision=2, fingerprint="f" * 64)

    def replace(self, *_args: Any, **_kwargs: Any) -> Any:
        self.replace_calls += 1
        raise AssertionError("a concurrent desired design must be preserved")


class _Connections:
    def for_product(self, product: str) -> "_Connections":
        assert product == "schemii"
        return self

    @contextmanager
    def use(self, owner_id: str, connection_id: str) -> Iterator[Any]:
        assert (owner_id, connection_id) == (OWNER_ID, CONNECTION_ID)
        yield SimpleNamespace(revision=1, database="analytics")


class _UncertainGateway:
    def __init__(self) -> None:
        self.execution_calls = 0

    def execute_migration(
        self,
        connection: Any,
        namespace: str,
        expected_catalog_fingerprint: str,
        statements: list[str],
        *,
        on_started: Any,
        on_intended: Any,
    ) -> Any:
        del connection, expected_catalog_fingerprint, statements, on_intended
        assert namespace == "public"
        self.execution_calls += 1
        on_started("42", TARGET_IDENTITY)
        raise PostgresCommitUncertainError()


class _SuccessfulGateway:
    def __init__(self) -> None:
        self.execution_calls = 0
        self.status_calls = 0
        self.introspection_calls = 0

    def introspect(self, connection: Any, namespace: str) -> Any:
        del connection
        assert namespace == "public"
        self.introspection_calls += 1
        return _catalog()

    def execute_migration(
        self,
        connection: Any,
        namespace: str,
        expected_catalog_fingerprint: str,
        statements: list[str],
        *,
        on_started: Any,
        on_intended: Any,
    ) -> PostgresMigrationResult:
        del connection, expected_catalog_fingerprint, statements
        assert namespace == "public"
        self.execution_calls += 1
        catalog = _catalog()
        identity = TARGET_IDENTITY
        on_started("42", identity)
        on_intended(catalog)
        return PostgresMigrationResult(
            catalog=catalog,
            transaction_id="42",
            target_identity=identity,
            completed_step_count=0,
        )

    def transaction_status(
        self,
        connection: Any,
        transaction_id: str,
    ) -> PostgresTransactionRecovery:
        del connection
        assert transaction_id == "42"
        self.status_calls += 1
        return PostgresTransactionRecovery(
            status="committed",
            target_identity=TARGET_IDENTITY,
        )


class _PreconditionGateway(_SuccessfulGateway):
    def execute_migration(self, *args: Any, **kwargs: Any) -> PostgresMigrationResult:
        self.execution_calls += 1
        assert kwargs["required_empty_tables"] == ("events",)
        raise PostgresMigrationPreconditionError(("events",))


class _PlanningEmptinessGateway:
    def __init__(self, catalog: Any, *, is_empty: bool) -> None:
        self.catalog = catalog
        self.is_empty = is_empty
        self.emptiness_calls: list[tuple[str, ...]] = []
        self.execution_calls: list[dict[str, Any]] = []

    def execute_migration(self, *args: Any, **kwargs: Any) -> PostgresMigrationResult:
        self.execution_calls.append(kwargs)
        raise PostgresMigrationStaleError(self.catalog.fingerprint)

    def introspect(self, connection: Any, namespace: str) -> Any:
        del connection
        assert namespace == "public"
        return self.catalog

    def table_emptiness(
        self,
        connection: Any,
        namespace: str,
        table_names: tuple[str, ...],
    ) -> dict[str, bool]:
        del connection
        assert namespace == "public"
        self.emptiness_calls.append(table_names)
        return {name: self.is_empty for name in table_names}

    def table_column_rebuild_blockers(
        self,
        connection: Any,
        namespace: str,
        table_names: tuple[str, ...],
    ) -> dict[str, tuple[str, ...]]:
        del connection
        assert namespace == "public"
        return {name: () for name in table_names}


class _BlockingGateway(_SuccessfulGateway):
    def __init__(self) -> None:
        super().__init__()
        self.started = Event()
        self.release = Event()

    def execute_migration(self, *args: Any, **kwargs: Any) -> PostgresMigrationResult:
        self.started.set()
        assert self.release.wait(timeout=5), "test did not release the target gateway"
        return super().execute_migration(*args, **kwargs)


class _WrongTargetGateway(_SuccessfulGateway):
    def transaction_status(
        self,
        connection: Any,
        transaction_id: str,
    ) -> PostgresTransactionRecovery:
        del connection
        assert transaction_id == "42"
        self.status_calls += 1
        return PostgresTransactionRecovery(
            status="committed",
            target_identity={
                **TARGET_IDENTITY,
                "database_oid": "24576",
                "server_address": "10.0.0.99",
            },
        )


class _MutableClock:
    def __init__(self, value: datetime = NOW) -> None:
        self.value = value

    def __call__(self) -> datetime:
        return self.value


def _seed_baseline(
    repository: InMemoryMigrationRepository,
    *,
    workspace_id: str = WORKSPACE_ID,
    catalog: Any | None = None,
    content: SchemiiDesignContent | None = None,
) -> Any:
    current = repository.current_baseline(OWNER_ID, workspace_id)
    if current is not None:
        return current
    return repository.create_baseline(
        owner_id=OWNER_ID,
        workspace_id=workspace_id,
        connection_id=CONNECTION_ID,
        connection_revision=1,
        database="analytics",
        namespace="public",
        design_revision=1,
        content=content or SchemiiDesignContent(),
        catalog=catalog or _catalog(),
        complete=True,
        issues=[],
        source="import",
        expected_predecessor_id=None,
    )


def _store_plan(
    repository: InMemoryMigrationRepository,
    *,
    baseline_catalog: Any | None = None,
    **plan_values: Any,
) -> PlanRecord:
    workspace_id = plan_values.get("workspace_id", WORKSPACE_ID)
    baseline = _seed_baseline(
        repository,
        workspace_id=workspace_id,
        catalog=baseline_catalog,
    )
    record = _plan_record(
        baseline_id=baseline.id,
        baseline_revision=baseline.revision,
        **plan_values,
    )
    repository.create_plan(record)
    return record


def _service(
    gateway: Any,
    *,
    repository: InMemoryMigrationRepository | None = None,
    clock: Any = None,
    lease_ttl: timedelta = timedelta(minutes=2),
) -> tuple[MigrationService, InMemoryMigrationRepository]:
    plan = _plan_record()
    designs = _DesignRepository(plan.plan.design_fingerprint)
    active_repository = repository or InMemoryMigrationRepository(designs)
    try:
        active_repository.get_plan(OWNER_ID, PLAN_ID)
    except MigrationNotFoundError:
        _store_plan(active_repository)
    service = MigrationService(
        repository=active_repository,
        connection_access=_Connections(),
        postgres=gateway,
        workspaces=_WorkspaceRepository(),
        designs=designs,
        execution_lease_ttl=lease_ttl,
        clock=clock or (lambda: NOW),
    )
    return service, active_repository


def _request(**changes: Any) -> MigrationExecutionCreate:
    values = {
        "review_digest": REVIEW_DIGEST,
        "confirm_destructive": False,
        "confirm_external_changes": False,
    }
    values.update(changes)
    return MigrationExecutionCreate(**values)


def _reserve_and_claim(
    repository: InMemoryMigrationRepository,
    *,
    lease_expires_at: datetime = NOW + timedelta(minutes=2),
) -> Any:
    reservation = repository.reserve_execution(
        OWNER_ID,
        PLAN_ID,
        REVIEW_DIGEST,
        False,
        False,
        reserved_at=NOW,
    )
    assert reservation.reserved_now is True
    work = repository.claim_next_execution(
        claimed_at=NOW,
        lease_owner=WORKER_ID,
        lease_expires_at=lease_expires_at,
    )
    assert work is not None
    assert work.kind == "execute"
    return work.record


def _intended_result() -> dict[str, Any]:
    catalog = _catalog()
    content = SchemiiDesignContent()
    return {
        "catalog": catalog.model_dump(mode="json"),
        "content": content.model_dump(mode="json"),
        "catalogFingerprint": catalog.fingerprint,
        "designFingerprint": design_fingerprint(content),
    }


def test_submission_only_reserves_and_duplicate_authorization_is_idempotent() -> None:
    plan_record = _plan_record(destructive=True, external_acknowledgement=True)
    designs = _DesignRepository(plan_record.plan.design_fingerprint)
    repository = InMemoryMigrationRepository(designs)
    plan_record = _store_plan(
        repository,
        destructive=True,
        external_acknowledgement=True,
    )
    gateway = _UncertainGateway()
    service = MigrationService(
        repository=repository,
        connection_access=_Connections(),
        postgres=gateway,
        workspaces=_WorkspaceRepository(),
        designs=designs,
        clock=lambda: NOW,
    )
    request = _request(
        confirm_destructive=True,
        confirm_external_changes=True,
    )

    first = service.create_execution(OWNER_ID, PLAN_ID, request)
    duplicate = service.create_execution(OWNER_ID, PLAN_ID, request)

    assert first.status == "reserved"
    assert duplicate == first
    assert gateway.execution_calls == 0

    with pytest.raises(MigrationServiceError) as missing_confirmation:
        service.create_execution(
            OWNER_ID,
            PLAN_ID,
            request.model_copy(update={"confirm_destructive": False}),
        )
    assert missing_confirmation.value.code == "destructive_confirmation_required"
    assert gateway.execution_calls == 0

    work = service.execution_coordinator.claim_next(WORKER_ID)
    assert work is not None
    terminal = service.execution_coordinator.process(work)
    assert terminal.status == "uncertain"
    assert gateway.execution_calls == 1
    assert service.execution_coordinator.claim_next(WORKER_ID) is None


def test_concurrent_duplicate_submissions_create_one_target_attempt() -> None:
    gateway = _UncertainGateway()
    service, repository = _service(gateway)
    ready = Barrier(8)

    def submit(_: int) -> str:
        ready.wait()
        return service.create_execution(OWNER_ID, PLAN_ID, _request()).id

    with ThreadPoolExecutor(max_workers=8) as pool:
        execution_ids = list(pool.map(submit, range(8)))

    assert len(set(execution_ids)) == 1
    work = service.execution_coordinator.claim_next(WORKER_ID)
    assert work is not None
    service.execution_coordinator.process(work)
    assert gateway.execution_calls == 1
    assert repository.get_execution(OWNER_ID, execution_ids[0]).execution.status == "uncertain"


def test_worker_service_error_before_target_start_is_durably_terminal() -> None:
    plan = _plan_record()
    designs = _DesignRepository(plan.plan.design_fingerprint)
    repository = InMemoryMigrationRepository(designs)
    _store_plan(repository)
    gateway = _UncertainGateway()
    service = MigrationService(
        repository=repository,
        connection_access=_Connections(),
        postgres=gateway,
        workspaces=_MissingWorkspaceRepository(),
        designs=designs,
        clock=lambda: NOW,
    )
    receipt = service.create_execution(OWNER_ID, PLAN_ID, _request())
    work = service.execution_coordinator.claim_next(WORKER_ID)
    assert work is not None

    terminal = service.execution_coordinator.process(work)

    assert terminal.id == receipt.id
    assert terminal.status == "failed"
    assert terminal.commit_outcome == "rolled_back"
    assert terminal.error_code == "workspace_not_found"
    assert gateway.execution_calls == 0
    assert service.list_recoverable_executions() == []


def test_required_empty_table_is_rechecked_and_reported_before_ddl() -> None:
    plan = _plan_record(required_empty_tables=("events",))
    designs = _DesignRepository(plan.plan.design_fingerprint)
    repository = InMemoryMigrationRepository(designs)
    _store_plan(repository, required_empty_tables=("events",))
    gateway = _PreconditionGateway()
    service = MigrationService(
        repository=repository,
        connection_access=_Connections(),
        postgres=gateway,
        workspaces=_WorkspaceRepository(),
        designs=designs,
        clock=lambda: NOW,
    )
    receipt = service.create_execution(OWNER_ID, PLAN_ID, _request())
    work = service.execution_coordinator.claim_next(WORKER_ID)
    assert work is not None

    terminal = service.execution_coordinator.process(work)

    assert terminal.id == receipt.id
    assert terminal.status == "failed"
    assert terminal.commit_outcome == "rolled_back"
    assert terminal.error_code == "postgres_migration_precondition_changed"
    assert repository.get_execution(OWNER_ID, terminal.id).error_detail == {
        "tables": ["events"]
    }
    assert gateway.execution_calls == 1


def test_review_probes_validate_and_assign_each_table_in_one_batch() -> None:
    from tests.test_postgres_gateway import FakeConnectFactory, _rebuild_safety, resolved_connection

    safety = [
        dict(_rebuild_safety(column_comments=True), table_name="z"),
        dict(_rebuild_safety(), table_name="a"),
    ]
    factory = FakeConnectFactory({
        "schemii_table_emptiness": [{"empty_0": False, "empty_1": True}],
        "schemii_column_rebuild_safety": safety,
    })
    gateway = PsycopgPostgresGateway(connect_factory=factory)
    target = resolved_connection()
    assert gateway.table_emptiness(target, "public", ["z", "a", "a"]) == {"a": False, "z": True}
    assert gateway.table_column_rebuild_blockers(target, "public", ["z", "a"]) == {
        "a": (), "z": ("Column comments would be lost.",),
    }
    for connection in factory.connections:
        assert connection.closed
        assert sum("/* schemii_" in sql for sql, _ in connection.executed) == 1
    safety[1]["table_name"] = "z"
    with pytest.raises(PostgresCatalogValidationError):
        gateway.table_column_rebuild_blockers(target, "public", ["a", "z"])
    factory.responses["schemii_column_rebuild_safety"] = [_rebuild_safety()]
    with pytest.raises(PostgresCatalogValidationError):
        gateway.table_column_rebuild_blockers(target, "public", ["a"])


def _conversion_review(
    monkeypatch: pytest.MonkeyPatch, access: Any, gateway: PsycopgPostgresGateway,
) -> tuple[MigrationService, MigrationPlanCreate]:
    catalog = _single_table_catalog()
    table = catalog.tables[0]
    other = table.columns[0].model_copy(update={"name": "other", "ordinal": 2})
    table = table.model_copy(update={"columns": (*table.columns, other)})
    catalog = catalog.model_copy(update={"tables": (table,)})
    live = import_postgres_catalog(catalog).content
    desired = live.model_copy(deep=True)
    for column in desired.tables[0].columns:
        column.data_type = "integer"
    designs = _DesignRepository(design_fingerprint(desired), content=desired)
    repository = InMemoryMigrationRepository(designs)
    _seed_baseline(repository, catalog=catalog, content=live)
    monkeypatch.setattr(gateway, "introspect", lambda *_: catalog)
    service = MigrationService(
        repository=repository, connection_access=access, postgres=gateway,
        workspaces=_WorkspaceRepository(), designs=designs, clock=lambda: NOW,
    )
    request = MigrationPlanCreate.model_validate({
        "expectedWorkspaceRevision": 1, "expectedDesignRevision": 1,
        "columnTypeConversions": [
            {"columnId": column.id, "strategy": "strict"}
            for column in reversed(desired.tables[0].columns)
        ],
    })
    return service, request


@pytest.mark.parametrize("failure", [None, "revision", "owner", "revoked", "rollback"])
def test_review_reuses_conversion_connection_but_rechecks_authority_and_rolls_back(
    monkeypatch: pytest.MonkeyPatch, failure: str | None,
) -> None:
    from tests.test_postgres_gateway import resolved_connection

    target = resolved_connection().model_copy(update={"id": CONNECTION_ID, "owner_id": OWNER_ID})

    @contextmanager
    def use(*_args: Any) -> Iterator[Any]:
        yield target

    access = SimpleNamespace(use=use, get=MagicMock(return_value=target))
    if failure == "revision":
        access.get.return_value = target.model_copy(update={"revision": 2})
    elif failure == "owner":
        access.get.return_value = target.model_copy(update={"owner_id": "other"})
    elif failure == "revoked":
        access.get.side_effect = ConnectionNotFoundError()
    connect = MagicMock()
    gateway = PsycopgPostgresGateway(connect_factory=connect)
    database = connect.return_value
    if failure == "rollback":
        database.rollback.side_effect = RuntimeError("rollback failed")
    cursor = database.cursor.return_value.__enter__.return_value
    cursor.execute.side_effect = [ValueError("private row"), None]
    cursor.fetchone.return_value = {"invalid": False}
    service, request = _conversion_review(monkeypatch, access, gateway)
    if failure:
        with pytest.raises(MigrationServiceError) as caught:
            service.create_plan(OWNER_ID, WORKSPACE_ID, request)
        assert caught.value.code == {
            "revision": "connection_changed",
            "owner": "workspace_target_changed",
            "revoked": "conversion_validation_unavailable",
            "rollback": "conversion_validation_unavailable",
        }[failure]
    else:
        plan = service.create_plan(OWNER_ID, WORKSPACE_ID, request)
        first, second = plan.column_type_conversions
        assert first.column_name == "id" and first.validation_error
        assert second.column_name == "other" and second.validation_error is None
        assert not plan.apply_capable and "private row" not in plan.model_dump_json()
    connect.assert_called_once()
    if failure != "rollback":
        access.get.assert_called_once_with(OWNER_ID, CONNECTION_ID)
    assert cursor.execute.call_count == database.rollback.call_count == (1 if failure else 2)
    database.commit.assert_not_called()
    database.close.assert_called_once()
    assert gateway.observation_snapshot()["ordinary"]["permits"] == 0


def test_conversion_batch_releases_capacity_before_handing_off_owner_lock(monkeypatch: pytest.MonkeyPatch) -> None:
    from tests.test_postgres_gateway import resolved_connection

    target = resolved_connection().model_copy(update={"id": CONNECTION_ID, "owner_id": OWNER_ID})
    profiles = SimpleNamespace(get=lambda *_: target, resolve=lambda *_: target)
    access = ConnectionService(profiles, ()).for_product("schemii")
    full, cancelled, handoff, peer_acquired = Event(), Event(), Event(), Event()
    use = access.use

    @contextmanager
    def ordered_use(*args: str) -> Iterator[Any]:
        with use(*args) as connection:
            if handoff.is_set():
                peer_acquired.set()
            yield connection
        # Force the peer's catalog lookup into the very first gap after
        # conversion work, irrespective of thread scheduling or lock fairness.
        if full.is_set() and not handoff.is_set():
            handoff.set()
            assert peer_acquired.wait(1)

    monkeypatch.setattr(access, "use", ordered_use)

    def connect(**_kwargs: Any) -> Any:
        db = MagicMock()
        db.cursor.return_value.__enter__.return_value.fetchone.return_value = {"invalid": False}
        db.cursor.return_value.fetchall.return_value = [{"cancelled": True}]
        return db

    gateway = PsycopgPostgresGateway(
        connect_factory=connect, maximum_connections=2,
        maximum_connections_per_identity=2, connection_acquire_timeout=0.05,
    )
    service, request = _conversion_review(monkeypatch, access, gateway)
    catalog = gateway.introspect(target, "public")
    validate = gateway.validate_column_conversion

    def check(*args: Any, **kwargs: Any) -> str | None:
        result = validate(*args, **kwargs)
        full.set()
        assert cancelled.wait(1)
        return result

    def inspect(connection: Any, _namespace: str) -> Any:
        with closing(gateway._connect(connection)):
            return catalog

    monkeypatch.setattr(gateway, "introspect", inspect)
    monkeypatch.setattr(gateway, "validate_column_conversion", check)
    with closing(gateway._connect(target, retained=True)), ThreadPoolExecutor(max_workers=1) as pool:
        first = pool.submit(service.create_plan, OWNER_ID, WORKSPACE_ID, request)
        assert full.wait(1)
        assert gateway.observation_snapshot()["ordinary"]["permits"] == 2
        assert gateway.cancel_console(target, 42)
        cancelled.set()
        assert handoff.wait(1)
        second = service.create_plan(OWNER_ID, WORKSPACE_ID, request)
        assert first.result(timeout=1).column_type_conversions == second.column_type_conversions
        assert all(not item.validation_error for item in second.column_type_conversions)
        assert gateway.observation_snapshot()["ordinary"]["permits"] == 1
        assert gateway.observation_snapshot()["control"]["permits"] == 0
    assert gateway.observation_snapshot()["ordinary"]["permits"] == 0


def test_execution_transition_is_revision_cas_and_rejects_illegal_edges() -> None:
    service, repository = _service(_SuccessfulGateway())
    del service
    claimed = _reserve_and_claim(repository)
    ready = Barrier(2)

    def finish(_: int) -> str:
        ready.wait()
        try:
            repository.transition_execution(
                OWNER_ID,
                claimed.execution.id,
                expected_revision=claimed.execution.revision,
                allowed_from={"reserved"},
                status="failed",
                lease_owner=claimed.lease_owner,
                commit_outcome="rolled_back",
            )
        except MigrationConflictError as error:
            return error.code
        return "transitioned"

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(finish, range(2)))

    assert sorted(outcomes) == ["migration_execution_changed", "transitioned"]

    service, repository = _service(_SuccessfulGateway())
    del service
    claimed = _reserve_and_claim(repository)
    applying = repository.transition_execution(
        OWNER_ID,
        claimed.execution.id,
        expected_revision=claimed.execution.revision,
        allowed_from={"reserved"},
        status="applying",
        lease_owner=claimed.lease_owner,
        lease_expires_at=NOW + timedelta(minutes=2),
    )
    with pytest.raises(MigrationConflictError) as illegal:
        repository.transition_execution(
            OWNER_ID,
            applying.execution.id,
            expected_revision=applying.execution.revision,
            allowed_from={"applying"},
            status="reserved",
            lease_owner=applying.lease_owner,
            lease_expires_at=NOW + timedelta(minutes=2),
        )
    assert illegal.value.code == "migration_execution_transition_invalid"


def test_transition_can_explicitly_clear_evidence_fields() -> None:
    service, repository = _service(_SuccessfulGateway())
    del service
    claimed = _reserve_and_claim(repository)
    applying = repository.transition_execution(
        OWNER_ID,
        claimed.execution.id,
        expected_revision=claimed.execution.revision,
        allowed_from={"reserved"},
        status="applying",
        lease_owner=claimed.lease_owner,
        lease_expires_at=NOW + timedelta(minutes=2),
        transaction_id="42",
        target_identity=TARGET_IDENTITY,
        error_code="old_error",
        error_detail={"old": True},
    )

    succeeded = repository.transition_execution(
        OWNER_ID,
        applying.execution.id,
        expected_revision=applying.execution.revision,
        allowed_from={"applying"},
        status="succeeded",
        lease_owner=applying.lease_owner,
        transaction_id=None,
        target_identity=None,
        error_code=None,
        error_detail=None,
    )

    assert succeeded.execution.transaction_id is None
    assert succeeded.execution.error_code is None
    assert succeeded.target_identity is None
    assert succeeded.error_detail is None
    assert succeeded.lease_owner is None
    assert succeeded.execution.recovery_available_at is None


def test_lease_renewal_prevents_a_second_worker_from_claiming_active_work() -> None:
    clock = _MutableClock()
    service, repository = _service(
        _SuccessfulGateway(),
        clock=clock,
        lease_ttl=timedelta(seconds=30),
    )
    service.create_execution(OWNER_ID, PLAN_ID, _request())
    work = service.execution_coordinator.claim_next(WORKER_ID)
    assert work is not None
    original_expiry = work.record.lease_expires_at
    assert original_expiry == NOW + timedelta(seconds=30)

    clock.value = NOW + timedelta(seconds=20)
    assert service.execution_coordinator.renew(work) is True
    clock.value = NOW + timedelta(seconds=31)
    assert service.execution_coordinator.claim_next("mls_" + "7" * 32) is None

    renewed = repository.get_execution(OWNER_ID, work.record.execution.id)
    assert renewed.lease_expires_at == NOW + timedelta(seconds=50)


def test_expired_reserved_work_is_recovered_after_restart() -> None:
    clock = _MutableClock()
    first_service, repository = _service(
        _SuccessfulGateway(),
        clock=clock,
        lease_ttl=timedelta(seconds=30),
    )
    receipt = first_service.create_execution(OWNER_ID, PLAN_ID, _request())
    assert receipt.status == "reserved"
    assert repository.get_execution(OWNER_ID, receipt.id).lease_owner is None

    gateway = _SuccessfulGateway()
    restarted_service, _ = _service(
        gateway,
        repository=repository,
        clock=clock,
        lease_ttl=timedelta(seconds=30),
    )
    worker = MigrationExecutionWorker(restarted_service.execution_coordinator)
    assert asyncio.run(worker.run_once()) is True

    terminal = repository.get_execution(OWNER_ID, receipt.id).execution
    assert terminal.status == "succeeded"
    assert terminal.commit_outcome == "committed"
    assert terminal.sync_status == "succeeded"
    assert gateway.execution_calls == 1


def test_expired_applying_work_reconciles_and_never_replays_ddl() -> None:
    clock = _MutableClock()
    gateway = _SuccessfulGateway()
    service, repository = _service(
        gateway,
        clock=clock,
        lease_ttl=timedelta(seconds=30),
    )
    claimed = _reserve_and_claim(
        repository,
        lease_expires_at=NOW + timedelta(seconds=30),
    )
    repository.transition_execution(
        OWNER_ID,
        claimed.execution.id,
        expected_revision=claimed.execution.revision,
        allowed_from={"reserved"},
        status="applying",
        lease_owner=claimed.lease_owner,
        lease_expires_at=NOW + timedelta(seconds=30),
        transaction_id="42",
        target_identity=TARGET_IDENTITY,
        intended_result=_intended_result(),
        completed_step_count=0,
    )

    clock.value = NOW + timedelta(seconds=31)
    work = service.execution_coordinator.claim_next("mls_" + "7" * 32)
    assert work is not None
    assert work.kind == "reconcile"
    terminal = service.execution_coordinator.process(work)

    assert terminal.status == "succeeded"
    assert terminal.sync_status == "succeeded"
    assert gateway.status_calls == 1
    assert gateway.execution_calls == 0


def test_committed_target_sync_is_retried_without_replaying_ddl() -> None:
    clock = _MutableClock()
    gateway = _SuccessfulGateway()
    service, repository = _service(
        gateway,
        clock=clock,
        lease_ttl=timedelta(seconds=30),
    )
    claimed = _reserve_and_claim(repository)
    applying = repository.transition_execution(
        OWNER_ID,
        claimed.execution.id,
        expected_revision=claimed.execution.revision,
        allowed_from={"reserved"},
        status="applying",
        lease_owner=claimed.lease_owner,
        lease_expires_at=NOW + timedelta(minutes=2),
        transaction_id="42",
        target_identity=TARGET_IDENTITY,
        intended_result=_intended_result(),
    )
    committed = repository.transition_execution(
        OWNER_ID,
        applying.execution.id,
        expected_revision=applying.execution.revision,
        allowed_from={"applying"},
        status="succeeded",
        lease_owner=applying.lease_owner,
        lease_expires_at=NOW + timedelta(seconds=30),
        commit_outcome="committed",
        sync_status="pending",
    )

    assert committed.lease_owner == WORKER_ID
    assert committed.execution.recovery_available_at == NOW + timedelta(seconds=30)
    assert service.execution_coordinator.claim_next("mls_" + "7" * 32) is None

    clock.value = NOW + timedelta(seconds=31)
    work = service.execution_coordinator.claim_next(WORKER_ID)
    assert work is not None
    assert work.kind == "sync"
    terminal = service.execution_coordinator.process(work)

    assert terminal.status == "succeeded"
    assert terminal.sync_status == "succeeded"
    assert terminal.revision > committed.execution.revision
    assert gateway.execution_calls == 0
    assert gateway.status_calls == 0


def test_committed_sync_advances_baseline_without_overwriting_newer_design() -> None:
    designs = _ConcurrentDesignRepository()
    repository = InMemoryMigrationRepository(designs)
    _store_plan(
        repository,
        baseline_catalog=_catalog(
            server_version="17.1",
            server_version_num=170001,
        ),
    )
    service = MigrationService(
        repository=repository,
        connection_access=_Connections(),
        postgres=_SuccessfulGateway(),
        workspaces=_WorkspaceRepository(),
        designs=designs,
        clock=lambda: NOW,
    )
    claimed = _reserve_and_claim(repository)
    applying = repository.transition_execution(
        OWNER_ID,
        claimed.execution.id,
        expected_revision=claimed.execution.revision,
        allowed_from={"reserved"},
        status="applying",
        lease_owner=claimed.lease_owner,
        lease_expires_at=NOW + timedelta(minutes=2),
        transaction_id="42",
        target_identity=TARGET_IDENTITY,
        intended_result=_intended_result(),
    )
    committed = repository.transition_execution(
        OWNER_ID,
        applying.execution.id,
        expected_revision=applying.execution.revision,
        allowed_from={"applying"},
        status="succeeded",
        lease_owner=applying.lease_owner,
        lease_expires_at=NOW + timedelta(minutes=2),
        commit_outcome="committed",
        sync_status="pending",
    )

    terminal = service.execution_coordinator.process(
        ExecutionWork(kind="sync", record=committed)
    )

    assert terminal.status == "succeeded"
    assert terminal.sync_status == "conflict"
    assert terminal.error_code == "post_commit_design_changed"
    assert designs.replace_calls == 0
    baseline = repository.current_baseline(OWNER_ID, WORKSPACE_ID)
    assert baseline is not None
    assert baseline.catalog.fingerprint == _catalog().fingerprint
    assert baseline.content == SchemiiDesignContent()
    assert baseline.source_execution_id == committed.execution.id
    assert baseline.design_revision == 1
    assert repository.blocks_workspace_lifecycle(OWNER_ID, WORKSPACE_ID) is False


def test_workspace_lifecycle_stays_blocked_until_committed_sync_is_resolved() -> None:
    workspaces = InMemoryWorkspaceRepository()
    workspace = workspaces.create(
        OWNER_ID,
        WorkspaceCreateRecord(name="Lifecycle guard"),
    )
    designs = _DesignRepository(
        _plan_record().plan.design_fingerprint,
        workspace_id=workspace.id,
    )
    repository = InMemoryMigrationRepository(designs)
    plan = _store_plan(repository, workspace_id=workspace.id)
    MigrationService(
        repository=repository,
        connection_access=_Connections(),
        postgres=_SuccessfulGateway(),
        workspaces=workspaces,
        designs=designs,
        clock=lambda: NOW,
    )
    reservation = repository.reserve_execution(
        OWNER_ID,
        PLAN_ID,
        REVIEW_DIGEST,
        False,
        False,
        reserved_at=NOW,
    )
    claimed_work = repository.claim_next_execution(
        claimed_at=NOW,
        lease_owner=WORKER_ID,
        lease_expires_at=NOW + timedelta(minutes=2),
    )
    assert claimed_work is not None
    applying = repository.transition_execution(
        OWNER_ID,
        reservation.record.execution.id,
        expected_revision=claimed_work.record.execution.revision,
        allowed_from={"reserved"},
        status="applying",
        lease_owner=WORKER_ID,
        lease_expires_at=NOW + timedelta(minutes=2),
    )
    committed = repository.transition_execution(
        OWNER_ID,
        applying.execution.id,
        expected_revision=applying.execution.revision,
        allowed_from={"applying"},
        status="succeeded",
        lease_owner=WORKER_ID,
        lease_expires_at=NOW + timedelta(minutes=2),
        commit_outcome="committed",
        sync_status="pending",
    )

    assert repository.has_active_execution(OWNER_ID, workspace.id) is False
    assert repository.blocks_workspace_lifecycle(OWNER_ID, workspace.id) is True
    next_plan_id = "mpl_" + "8" * 32
    with pytest.raises(MigrationConflictError) as blocked_plan:
        repository.create_plan(
            _plan_record(
                plan_id=next_plan_id,
                workspace_id=workspace.id,
                baseline_id=plan.baseline_id,
                baseline_revision=plan.plan.baseline_revision,
            )
        )
    assert blocked_plan.value.code == "migration_execution_active"
    with pytest.raises(WorkspaceMutationBlockedError):
        workspaces.delete(OWNER_ID, workspace.id, workspace.revision)

    settled = repository.transition_execution(
        OWNER_ID,
        committed.execution.id,
        expected_revision=committed.execution.revision,
        allowed_from={"succeeded"},
        status="succeeded",
        lease_owner=WORKER_ID,
        sync_status="conflict",
    )
    assert settled.lease_owner is None
    assert repository.blocks_workspace_lifecycle(OWNER_ID, workspace.id) is False
    workspaces.delete(OWNER_ID, workspace.id, workspace.revision)


def test_plan_creation_during_unsettled_sync_is_rejected_without_target_io() -> None:
    gateway = _SuccessfulGateway()
    service, repository = _service(gateway)
    claimed = _reserve_and_claim(repository)
    applying = repository.transition_execution(
        OWNER_ID,
        claimed.execution.id,
        expected_revision=claimed.execution.revision,
        allowed_from={"reserved"},
        status="applying",
        lease_owner=claimed.lease_owner,
        lease_expires_at=NOW + timedelta(minutes=2),
        transaction_id="42",
        target_identity=TARGET_IDENTITY,
        intended_result=_intended_result(),
    )
    repository.transition_execution(
        OWNER_ID,
        applying.execution.id,
        expected_revision=applying.execution.revision,
        allowed_from={"applying"},
        status="succeeded",
        lease_owner=applying.lease_owner,
        lease_expires_at=NOW + timedelta(minutes=2),
        commit_outcome="committed",
        sync_status="pending",
    )

    with pytest.raises(MigrationServiceError) as blocked:
        service.create_plan(
            OWNER_ID,
            WORKSPACE_ID,
            MigrationPlanCreate(
                expected_workspace_revision=1,
                expected_design_revision=1,
            ),
        )

    assert blocked.value.code == "migration_execution_active"
    assert gateway.introspection_calls == 0


def test_execution_rejects_a_stale_baseline_before_target_io() -> None:
    gateway = _SuccessfulGateway()
    service, repository = _service(gateway)
    current = repository.current_baseline(OWNER_ID, WORKSPACE_ID)
    assert current is not None
    service.create_execution(OWNER_ID, PLAN_ID, _request())
    work = service.execution_coordinator.claim_next(WORKER_ID)
    assert work is not None
    advanced = repository.create_baseline(
        owner_id=OWNER_ID,
        workspace_id=WORKSPACE_ID,
        connection_id=CONNECTION_ID,
        connection_revision=1,
        database="analytics",
        namespace="public",
        design_revision=1,
        content=SchemiiDesignContent(),
        catalog=_catalog(),
        complete=True,
        issues=[],
        source="migration",
        expected_predecessor_id=current.id,
    )

    terminal = service.execution_coordinator.process(work)

    assert terminal.status == "failed"
    assert terminal.commit_outcome == "rolled_back"
    assert terminal.error_code == "baseline_changed"
    assert gateway.execution_calls == 0
    error_detail = repository.get_execution(OWNER_ID, terminal.id).error_detail
    assert error_detail is not None
    assert error_detail["reviewedBaselineId"] == current.id
    assert error_detail["currentBaselineId"] == advanced.id


def test_layout_save_after_reservation_does_not_invalidate_target_authority() -> None:
    workspaces = InMemoryWorkspaceRepository()
    workspace = workspaces.create(
        OWNER_ID,
        WorkspaceCreateRecord(
            name="Layout-safe execution",
            connection_id=CONNECTION_ID,
            database="analytics",
            namespace="public",
        ),
    )
    fingerprint = design_fingerprint(SchemiiDesignContent())
    designs = _DesignRepository(fingerprint, workspace_id=workspace.id)
    repository = InMemoryMigrationRepository(designs)
    _store_plan(repository, workspace_id=workspace.id)
    gateway = _SuccessfulGateway()
    service = MigrationService(
        repository=repository,
        connection_access=_Connections(),
        postgres=gateway,
        workspaces=workspaces,
        designs=designs,
        clock=lambda: NOW,
    )
    service.create_execution(OWNER_ID, PLAN_ID, _request())

    saved = workspaces.update_layout(
        OWNER_ID,
        workspace.id,
        SchemiiWorkspaceLayoutUpdate(
            expected_revision=workspace.revision,
            expected_connection_revision=1,
            tables=[],
            column_orders=[],
        ),
    )
    assert saved.revision == workspace.revision + 1
    work = service.execution_coordinator.claim_next(WORKER_ID)
    assert work is not None

    terminal = service.execution_coordinator.process(work)

    assert terminal.status == "succeeded"
    assert terminal.sync_status == "succeeded"
    assert gateway.execution_calls == 1


def test_target_change_after_reservation_fails_before_target_io() -> None:
    gateway = _SuccessfulGateway()
    workspaces = _WorkspaceRepository()
    plan = _plan_record()
    designs = _DesignRepository(plan.plan.design_fingerprint)
    repository = InMemoryMigrationRepository(designs)
    _store_plan(repository)
    service = MigrationService(
        repository=repository,
        connection_access=_Connections(),
        postgres=gateway,
        workspaces=workspaces,
        designs=designs,
        clock=lambda: NOW,
    )
    service.create_execution(OWNER_ID, PLAN_ID, _request())
    workspaces.database = "other_database"
    work = service.execution_coordinator.claim_next(WORKER_ID)
    assert work is not None

    terminal = service.execution_coordinator.process(work)

    assert terminal.status == "failed"
    assert terminal.error_code == "workspace_changed"
    assert gateway.execution_calls == 0


def test_plan_creation_ignores_presentation_only_workspace_revision() -> None:
    gateway = _SuccessfulGateway()
    design = SchemiiDesignContent()
    designs = _DesignRepository(design_fingerprint(design), content=design)
    repository = InMemoryMigrationRepository(designs)
    _seed_baseline(repository)
    service = MigrationService(
        repository=repository,
        connection_access=_Connections(),
        postgres=gateway,
        workspaces=_WorkspaceRepository(revision=4),
        designs=designs,
        clock=lambda: NOW,
    )

    plan = service.create_plan(
        OWNER_ID,
        WORKSPACE_ID,
        MigrationPlanCreate(
            expected_workspace_revision=1,
            expected_design_revision=1,
        ),
    )

    assert plan.workspace_revision == 4
    assert plan.apply_capable is True
    assert gateway.introspection_calls == 1


def test_plan_creation_rejects_an_imported_workspace_without_its_atomic_baseline() -> None:
    gateway = _SuccessfulGateway()
    design = SchemiiDesignContent()
    designs = _DesignRepository(design_fingerprint(design), content=design)
    service = MigrationService(
        repository=InMemoryMigrationRepository(designs),
        connection_access=_Connections(),
        postgres=gateway,
        workspaces=_WorkspaceRepository(),
        designs=designs,
        clock=lambda: NOW,
    )

    with pytest.raises(MigrationServiceError) as missing:
        service.create_plan(
            OWNER_ID,
            WORKSPACE_ID,
            MigrationPlanCreate(
                expected_workspace_revision=1,
                expected_design_revision=1,
            ),
        )

    assert missing.value.code == "migration_baseline_missing"
    assert gateway.introspection_calls == 0


@pytest.mark.parametrize(
    ("object_kind", "changes", "blocker_code"),
    [
        pytest.param(
            "function",
            {"definition": (
                "CREATE FUNCTION renamed(value integer) RETURNS integer "
                "LANGUAGE sql AS $$ SELECT value $$"
            )},
            "routine_identity_change_unsupported",
            id="routine-name",
        ),
        pytest.param(
            "function",
            {"definition": (
                "CREATE FUNCTION echo(value bigint) RETURNS integer "
                "LANGUAGE sql AS $$ SELECT value::integer $$"
            )},
            "routine_identity_change_unsupported",
            id="routine-signature",
        ),
        pytest.param(
            "function",
            {"definition": (
                "CREATE FUNCTION echo(value integer) RETURNS bigint "
                "LANGUAGE sql AS $$ SELECT value::bigint $$"
            )},
            "routine_return_type_change_unsupported",
            id="routine-return-type",
        ),
        pytest.param(
            "function",
            {"definition": (
                "CREATE PROCEDURE echo(value integer) "
                "LANGUAGE plpgsql AS $$ BEGIN NULL; END $$"
            )},
            "routine_identity_change_unsupported",
            id="routine-kind",
        ),
        pytest.param(
            "function",
            {"definition": (
                "CREATE FUNCTION echo(renamed integer) RETURNS integer "
                "LANGUAGE sql AS $$ SELECT renamed $$"
            )},
            "routine_parameter_change_unsupported",
            id="routine-input-name",
        ),
        pytest.param(
            "function_out",
            {"definition": (
                "CREATE FUNCTION echo(OUT value bigint, OUT label text) RETURNS record "
                "LANGUAGE sql AS $$ SELECT 1::bigint, 'x'::text $$"
            )},
            "routine_parameter_change_unsupported",
            id="routine-output-type",
        ),
        pytest.param(
            "view",
            {"name": "renamed"},
            "view_identity_change_unsupported",
            id="view-name",
        ),
        pytest.param(
            "view",
            {"kind": "materialized_view"},
            "view_identity_change_unsupported",
            id="view-to-materialized",
        ),
        pytest.param(
            "materialized_view",
            {"name": "renamed"},
            "view_identity_change_unsupported",
            id="materialized-view-name",
        ),
        pytest.param(
            "materialized_view",
            {"kind": "view", "populate_on_create": None},
            "view_identity_change_unsupported",
            id="materialized-to-view",
        ),
    ],
)
def test_unsupported_object_transition_cannot_reserve_execution(
    object_kind: str,
    changes: dict[str, Any],
    blocker_code: str,
) -> None:
    routine = PostgresFunction(
        namespace="public",
        name="echo",
        kind="function",
        identity_arguments="value integer",
        arguments="value integer",
        return_type="integer",
        language="sql",
        definition=(
            "CREATE FUNCTION public.echo(value integer) RETURNS integer "
            "LANGUAGE sql AS $$ SELECT value $$"
        ),
    )
    if object_kind == "function_out":
        routine = PostgresFunction(
            namespace="public",
            name="echo",
            kind="function",
            identity_arguments="",
            arguments="OUT value integer, OUT label text",
            return_type="record",
            language="sql",
            definition=(
                "CREATE FUNCTION public.echo(OUT value integer, OUT label text) "
                "RETURNS record LANGUAGE sql AS $$ SELECT 1, 'x'::text $$"
            ),
        )
    view_fields = {
        "namespace": "public",
        "name": "constant_value",
        "columns": (
            PostgresColumn(name="value", ordinal=1, data_type="integer", nullable=True),
        ),
        "query_definition": "SELECT 1 AS value",
    }
    catalog = build_postgres_catalog(
        database="analytics",
        namespace="public",
        server_version="17.2",
        server_version_num=170002,
        server_timezone="UTC",
        tables=(),
        relationships=(),
        functions=(routine,) if object_kind in {"function", "function_out"} else (),
        views=(PostgresView(**view_fields),) if object_kind == "view" else (),
        materialized_views=(
            (PostgresMaterializedView(**view_fields, populated=True),)
            if object_kind == "materialized_view" else ()
        ),
        captured_at=NOW,
    )
    imported = import_postgres_catalog(catalog)
    assert imported.summary.complete
    baseline = imported.content
    desired = baseline.model_copy(deep=True)
    if object_kind in {"function", "function_out"}:
        desired.functions[0] = DesignFunction.model_validate(
            {**desired.functions[0].model_dump(), **changes}
        )
        assert desired.functions[0].id == baseline.functions[0].id
    else:
        desired.views[0] = DesignView.model_validate(
            {**desired.views[0].model_dump(), **changes}
        )
        assert desired.views[0].id == baseline.views[0].id
    designs = _DesignRepository(design_fingerprint(desired), content=desired)
    repository = InMemoryMigrationRepository(designs)
    _seed_baseline(repository, catalog=catalog, content=baseline)

    class Gateway(_SuccessfulGateway):
        def introspect(self, connection: Any, namespace: str) -> Any:
            self.introspection_calls += 1
            return catalog

    gateway = Gateway()
    service = MigrationService(
        repository=repository,
        connection_access=_Connections(),
        postgres=gateway,
        workspaces=_WorkspaceRepository(),
        designs=designs,
        clock=lambda: NOW,
    )
    plan = service.create_plan(
        OWNER_ID,
        WORKSPACE_ID,
        MigrationPlanCreate(expected_workspace_revision=1, expected_design_revision=1),
    )
    assert plan.status == "blocked"
    assert plan.apply_capable is False
    assert [difference.code for difference in plan.blocking_differences] == [blocker_code]
    assert plan.steps == []
    introspections_after_planning = gateway.introspection_calls

    with pytest.raises(MigrationServiceError) as rejected:
        service.create_execution(
            OWNER_ID,
            plan.id,
            _request(
                review_digest=plan.review_digest,
                confirm_destructive=True,
                confirm_external_changes=True,
            ),
        )

    assert rejected.value.code == "migration_plan_not_executable"
    assert service.list_executions(OWNER_ID, WORKSPACE_ID, 10) == []
    assert repository.claim_next_execution(
        claimed_at=NOW,
        lease_owner=WORKER_ID,
        lease_expires_at=NOW + timedelta(minutes=2),
    ) is None
    assert gateway.execution_calls == 0
    assert gateway.introspection_calls == introspections_after_planning


@pytest.mark.parametrize(
    ("is_empty", "apply_capable", "blocker_codes", "expected_preconditions"),
    [
        (True, True, [], ("events",)),
        (False, False, ["required_column_population_required"], ()),
    ],
)
def test_plan_creation_uses_exact_table_emptiness_for_required_columns(
    is_empty: bool,
    apply_capable: bool,
    blocker_codes: list[str],
    expected_preconditions: tuple[str, ...],
) -> None:
    catalog = _single_table_catalog()
    desired = import_postgres_catalog(catalog).content
    baseline_content = desired.model_copy(deep=True)
    desired.tables[0].columns.append(
        DesignColumn(
            id="column_" + "7" * 32,
            name="tenant_id",
            data_type="bigint",
            nullable=False,
        )
    )
    designs = _DesignRepository(
        design_fingerprint(desired),
        content=desired,
    )
    repository = InMemoryMigrationRepository(designs)
    _seed_baseline(repository, catalog=catalog, content=baseline_content)
    gateway = _PlanningEmptinessGateway(catalog, is_empty=is_empty)
    service = MigrationService(
        repository=repository,
        connection_access=_Connections(),
        postgres=gateway,
        workspaces=_WorkspaceRepository(),
        designs=designs,
        clock=lambda: NOW,
    )

    plan = service.create_plan(
        OWNER_ID,
        WORKSPACE_ID,
        MigrationPlanCreate(
            expected_workspace_revision=1,
            expected_design_revision=1,
        ),
    )

    assert plan.apply_capable is apply_capable
    assert [item.code for item in plan.blocking_differences] == blocker_codes
    assert gateway.emptiness_calls == [("events",)]
    stored = repository.get_plan(OWNER_ID, plan.id)
    assert stored.authority.required_empty_tables == expected_preconditions
    assert [step.operation for step in plan.steps] == (["add"] if is_empty else [])


@pytest.mark.parametrize(
    ("is_empty", "requested", "selected", "step_count_positive", "destructive"),
    [
        (True, None, True, True, False),
        (True, [], False, False, False),
        (False, None, False, False, False),
        (False, ["selected"], True, True, True),
    ],
)
def test_physical_column_reorder_is_optional_and_only_defaults_for_empty_tables(
    is_empty: bool,
    requested: list[str] | None,
    selected: bool,
    step_count_positive: bool,
    destructive: bool,
) -> None:
    catalog = build_postgres_catalog(
        database="analytics",
        namespace="public",
        server_version="17.2",
        server_version_num=170002,
        server_timezone="UTC",
        tables=(PostgresTable(
            namespace="public",
            name="events",
            kind="table",
            is_partition=False,
            columns=(
                PostgresColumn(name="id", ordinal=1, data_type="bigint", nullable=False),
                PostgresColumn(name="label", ordinal=2, data_type="text", nullable=True),
            ),
        ),),
        relationships=(),
        functions=(),
        views=(),
        materialized_views=(),
        captured_at=NOW,
    )
    baseline_content = import_postgres_catalog(catalog).content
    desired = baseline_content.model_copy(deep=True)
    desired.tables[0].columns.reverse()
    table_id = desired.tables[0].id
    request_ids = (
        None
        if requested is None
        else [table_id] if requested == ["selected"] else []
    )
    designs = _DesignRepository(design_fingerprint(desired), content=desired)
    repository = InMemoryMigrationRepository(designs)
    _seed_baseline(repository, catalog=catalog, content=baseline_content)
    gateway = _PlanningEmptinessGateway(catalog, is_empty=is_empty)
    service = MigrationService(
        repository=repository,
        connection_access=_Connections(),
        postgres=gateway,
        workspaces=_WorkspaceRepository(),
        designs=designs,
        clock=lambda: NOW,
    )

    plan = service.create_plan(
        OWNER_ID,
        WORKSPACE_ID,
        MigrationPlanCreate(
            expected_workspace_revision=1,
            expected_design_revision=1,
            allow_destructive=destructive,
            rebuild_table_ids=request_ids,
        ),
    )

    assert len(plan.column_order_rebuilds) == 1
    assert plan.column_order_rebuilds[0].selected is selected
    assert bool(plan.steps) is step_count_positive
    assert plan.destructive is destructive
    stored = repository.get_plan(OWNER_ID, plan.id)
    assert stored.authority.rebuild_table_ids == ((table_id,) if selected else ())
    assert stored.authority.required_empty_tables == (
        ("events",) if selected and is_empty else ()
    )

    service.create_execution(
        OWNER_ID,
        plan.id,
        _request(review_digest=plan.review_digest, confirm_destructive=destructive),
    )
    work = service.execution_coordinator.claim_next(WORKER_ID)
    assert work is not None
    terminal = service.execution_coordinator.process(work)
    assert terminal.error_code == "postgres_migration_stale"
    assert terminal.commit_outcome == "rolled_back"
    (arguments,) = gateway.execution_calls
    assert arguments.get("rebuild_tables", ()) == (("events",) if selected else ())
    assert (
        arguments.get("required_empty_tables", ())
        == stored.authority.required_empty_tables
    )
    assert "conversion_tables" not in arguments


def test_unresolved_rebuild_authority_never_executes_unguarded_sql() -> None:
    gateway = _SuccessfulGateway()
    service, repository = _service(gateway)
    stored = repository.get_plan(OWNER_ID, PLAN_ID)
    authority = replace(stored.authority, rebuild_table_ids=("table_" + "9" * 32,))
    repository.create_plan(replace(stored, authority=authority))

    service.create_execution(OWNER_ID, PLAN_ID, _request())
    work = service.execution_coordinator.claim_next(WORKER_ID)
    assert work is not None
    terminal = service.execution_coordinator.process(work)

    assert terminal.error_code == "physical_column_order_not_available"
    assert terminal.commit_outcome == "rolled_back"
    assert gateway.execution_calls == 0


@pytest.mark.parametrize("execution_status", ["reserved", "applying"])
def test_drift_reconciliation_is_blocked_by_unsettled_execution(
    execution_status: str,
) -> None:
    workspaces = InMemoryWorkspaceRepository()
    workspace = workspaces.create(OWNER_ID, WorkspaceCreateRecord(name="Drift guard"))
    designs = _DesignRepository(
        design_fingerprint(SchemiiDesignContent()),
        workspace_id=workspace.id,
    )
    repository = InMemoryMigrationRepository(designs)
    executing = _store_plan(repository, workspace_id=workspace.id)
    drift_plan = _plan_record(
        plan_id="mpl_" + "9" * 32,
        workspace_id=workspace.id,
        baseline_id=executing.baseline_id,
        baseline_revision=executing.plan.baseline_revision,
    )
    repository.create_plan(drift_plan)
    MigrationService(
        repository=repository,
        connection_access=_Connections(),
        postgres=_SuccessfulGateway(),
        workspaces=workspaces,
        designs=designs,
        clock=lambda: NOW,
    )
    repository.reserve_execution(
        OWNER_ID,
        PLAN_ID,
        REVIEW_DIGEST,
        False,
        False,
        reserved_at=NOW,
    )
    claimed = repository.claim_next_execution(
        claimed_at=NOW,
        lease_owner=WORKER_ID,
        lease_expires_at=NOW + timedelta(minutes=2),
    )
    assert claimed is not None
    if execution_status == "applying":
        repository.transition_execution(
            OWNER_ID,
            claimed.record.execution.id,
            expected_revision=claimed.record.execution.revision,
            allowed_from={"reserved"},
            status="applying",
            lease_owner=claimed.record.lease_owner,
            lease_expires_at=NOW + timedelta(minutes=2),
            transaction_id="42",
            target_identity=TARGET_IDENTITY,
        )
    baseline = repository.current_baseline(OWNER_ID, workspace.id)
    assert baseline is not None

    with pytest.raises(MigrationConflictError) as blocked:
        repository.reconcile_drift(
            record=drift_plan,
            expected_design_revision=1,
            resolved_content=SchemiiDesignContent(),
            live_content=SchemiiDesignContent(),
            resolutions=[],
        )

    assert blocked.value.code == "migration_execution_active"
    assert designs.replace_calls == 0
    assert repository.current_baseline(OWNER_ID, workspace.id) == baseline


def test_recovery_refuses_transaction_status_from_a_different_target() -> None:
    clock = _MutableClock()
    gateway = _WrongTargetGateway()
    service, repository = _service(
        gateway,
        clock=clock,
        lease_ttl=timedelta(seconds=30),
    )
    claimed = _reserve_and_claim(
        repository,
        lease_expires_at=NOW + timedelta(seconds=30),
    )
    applying = repository.transition_execution(
        OWNER_ID,
        claimed.execution.id,
        expected_revision=claimed.execution.revision,
        allowed_from={"reserved"},
        status="applying",
        lease_owner=claimed.lease_owner,
        lease_expires_at=NOW + timedelta(seconds=30),
        transaction_id="42",
        target_identity=TARGET_IDENTITY,
        intended_result=_intended_result(),
    )
    clock.value = NOW + timedelta(seconds=31)
    work = service.execution_coordinator.claim_next("mls_" + "7" * 32)
    assert work is not None
    assert work.kind == "reconcile"

    terminal = service.execution_coordinator.process(work)

    assert terminal.status == "reconciliation_required"
    assert terminal.commit_outcome == "uncertain"
    assert terminal.error_code == "migration_target_identity_changed"
    assert gateway.status_calls == 1
    assert gateway.execution_calls == 0
    stored = repository.get_execution(OWNER_ID, applying.execution.id)
    assert stored.error_detail is not None
    assert stored.error_detail["expectedTargetIdentity"] == TARGET_IDENTITY
    assert stored.error_detail["currentTargetIdentity"]["database_oid"] == "24576"


def test_http_submission_returns_202_while_target_io_is_blocked() -> None:
    gateway = _BlockingGateway()
    service, repository = _service(gateway)
    application = create_app(
        ApplicationServices(
            metadata=MetadataRepositories(connections=InMemoryConnectionRepository()),
            connections=_Connections(),
            postgres=gateway,
            workspaces=_WorkspaceRepository(),
            designs=service._designs,
            migrations=service,
        )
    )
    application.dependency_overrides[get_current_principal] = lambda: Principal(
        user_id=OWNER_ID,
        authentication_source="local_prototype",
    )

    try:
        with TestClient(application, base_url="http://localhost") as api:
            response = api.post(
                f"/api/v1/schemii/migration-plans/{PLAN_ID}/executions",
                json={"reviewDigest": REVIEW_DIGEST},
            )
            assert response.status_code == 202
            assert response.json()["status"] == "reserved"
            execution_id = response.json()["id"]
            assert gateway.started.wait(timeout=2)

            duplicate = api.post(
                f"/api/v1/schemii/migration-plans/{PLAN_ID}/executions",
                json={"reviewDigest": REVIEW_DIGEST},
            )
            assert duplicate.status_code == 202
            assert duplicate.json()["id"] == execution_id
            assert gateway.execution_calls == 0
            gateway.release.set()
    finally:
        gateway.release.set()

    terminal = repository.get_execution(OWNER_ID, execution_id).execution
    assert terminal.status == "succeeded"
    assert terminal.sync_status == "succeeded"
    assert gateway.execution_calls == 1


def test_durable_composition_never_silently_uses_memory_migrations() -> None:
    plan = _plan_record()
    designs = _DesignRepository(plan.plan.design_fingerprint)
    services = ApplicationServices(
        metadata=MetadataRepositories(
            connections=InMemoryConnectionRepository(),
            storage="postgresql",
            durable=True,
        ),
        connections=_Connections(),
        postgres=_SuccessfulGateway(),
        workspaces=_WorkspaceRepository(),
        designs=designs,
        migrations=None,
    )

    with pytest.raises(
        RuntimeError,
        match="Durable application services require an explicit durable migration repository",
    ):
        create_app(services)
