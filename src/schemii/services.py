"""Build product services, acquiring mutable storage only for an admitted app."""

from contextlib import ExitStack
from dataclasses import dataclass
from datetime import timedelta

from schemii.common.admin_config import AdminConfig
from schemii.common.ai.pi_pool import RuntimePool
from schemii.common.api.runtime import RuntimeConfig
from schemii.common.backends.registry import BackendRegistry
from schemii.common.connections.policy import (
    CompositeConnectionTargetPolicy,
    InternalOnlyConnectionTargetPolicy,
)
from schemii.common.connections.service import ConnectionService
from schemii.common.metadata import MetadataRepositories, create_metadata_repositories
from schemii.common.metadata.capacity import ClusterMetadata
from schemii.common.metadata.member_lease import MemberLease
from schemii.schemer.dashboard_store import (
    InMemoryDashboardRepository,
    PostgresDashboardRepository,
)
from schemii.schemii.ai.repository import (
    AiRepository,
    InMemoryAiRepository,
    PostgresAiRepository,
)
from schemii.schemii.console.connection_dependencies import (
    PostgresConsoleConnectionDependencies,
)
from schemii.schemii.console.repository import (
    InMemoryConsoleRepository,
    PostgresConsoleRepository,
)
from schemii.schemii.console.service import ConsoleService
from schemii.schemii.designs.postgres_store import PostgresDesignRepository
from schemii.schemii.designs.store import DesignRepository, InMemoryDesignRepository
from schemii.schemii.migrations.repository import (
    InMemoryMigrationRepository,
    PostgresMigrationRepository,
)
from schemii.schemii.migrations.service import MigrationService
from schemii.schemii.workspaces.postgres_store import PostgresWorkspaceRepository
from schemii.schemii.workspaces.store import (
    InMemoryWorkspaceRepository,
    WorkspaceRepository,
)
from schemii.schemoo.catalog import ModelCatalogs
from schemii.schemoo.store import (
    InMemoryModelRepository,
    ModelRepository,
    PostgresModelRepository,
)


@dataclass(frozen=True)
class ApplicationServices:
    metadata: MetadataRepositories
    connections: ConnectionService
    backends: BackendRegistry
    workspaces: WorkspaceRepository
    designs: DesignRepository
    migrations: MigrationService | None = None
    console: ConsoleService | None = None
    admin_config: AdminConfig = AdminConfig()
    ai_repository: AiRepository | None = None
    models: ModelRepository | None = None
    model_catalogs: ModelCatalogs | None = None
    dashboards: InMemoryDashboardRepository | PostgresDashboardRepository | None = None
    pi_pool: RuntimePool | None = None

    def close(self) -> None:
        try:
            self.backends.close()
        finally:
            self.metadata.close()


def create_services(
    runtime_config: RuntimeConfig | None = None,
    admin_config: AdminConfig | None = None,
    *,
    metadata: MetadataRepositories | None = None,
    serving: bool = False,
) -> ApplicationServices:
    selected_runtime = runtime_config or RuntimeConfig.from_env()
    selected_admin = admin_config or AdminConfig.from_env()
    metadata = metadata or build_metadata(selected_admin)
    with ExitStack() as opening:
        opening.callback(metadata.close)
        backends = BackendRegistry.from_config(selected_admin, serving=serving)
        opening.callback(backends.close)
        result = _assemble(selected_runtime, selected_admin, metadata, backends)
        opening.pop_all()
        return result


def _assemble(
    selected_runtime: RuntimeConfig,
    selected_admin: AdminConfig,
    metadata: MetadataRepositories,
    backends: BackendRegistry,
) -> ApplicationServices:
    history_limit = selected_admin.resources.design_history_actions_per_workspace
    designs: DesignRepository = (
        PostgresDesignRepository(
            metadata.connection_factory,
            history_action_limit=history_limit,
        )
        if metadata.connection_factory is not None
        else InMemoryDesignRepository(history_action_limit=history_limit)
    )
    workspaces: WorkspaceRepository = (
        PostgresWorkspaceRepository(
            metadata.connection_factory,
            max_workspaces_per_owner=(
                selected_admin.resources.maximum_workspaces_per_user
            ),
        )
        if metadata.connection_factory is not None
        else InMemoryWorkspaceRepository(
            designs=designs,
            max_workspaces_per_owner=(
                selected_admin.resources.maximum_workspaces_per_user
            ),
        )
    )
    models = (
        PostgresModelRepository(
            metadata.connection_factory,
            maximum_models_per_owner=selected_admin.resources.maximum_models_per_user,
            maximum_document_bytes=selected_admin.resources.maximum_model_document_bytes,
        )
        if metadata.connection_factory is not None
        else InMemoryModelRepository(
            maximum_models_per_owner=selected_admin.resources.maximum_models_per_user,
            maximum_document_bytes=selected_admin.resources.maximum_model_document_bytes,
        )
    )
    # External routing never grants arbitrary database access. Both deployment
    # modes require exact operator-approved identities and deny the control plane.
    target_policy = CompositeConnectionTargetPolicy(
        (
            metadata.target_policy,
            InternalOnlyConnectionTargetPolicy.from_hosts(
                selected_runtime.allowed_target_hosts
            ),
        )
    )
    execution_lease_ttl = timedelta(seconds=selected_admin.migrations.execution_lease_seconds)
    migration_repository = (
        PostgresMigrationRepository(
            metadata.connection_factory,
            member=metadata.member,
            lease_ttl=execution_lease_ttl,
            history_action_limit=history_limit,
        )
        if metadata.connection_factory is not None
        else InMemoryMigrationRepository(designs)
    )
    mutation_guard = getattr(designs, "set_mutation_guard", None)
    if callable(mutation_guard):
        mutation_guard(migration_repository.has_active_execution)
    connections = ConnectionService(
        metadata.connections,
        (workspaces, models),
        backends=backends,
        target_policy=target_policy,
        permits=metadata.permits(),
    )
    schemii_connections = connections.for_product("schemii")
    migrations = MigrationService(
        repository=migration_repository,
        connection_access=schemii_connections,
        workspaces=workspaces,
        designs=designs,
        plan_ttl=timedelta(seconds=selected_admin.migrations.review_ttl_seconds),
        execution_lease_ttl=execution_lease_ttl,
        limit_events=metadata.limit_events,
    )
    console_repository = (
        PostgresConsoleRepository(
            metadata.connection_factory,
            owner=metadata.member,
            control_factory=metadata.lanes.control if metadata.lanes else None,
        )
        if metadata.connection_factory is not None
        else InMemoryConsoleRepository()
    )
    if metadata.connection_factory is not None:
        connections.register_dependency_provider(
            PostgresConsoleConnectionDependencies(metadata.connection_factory)
        )
    console = ConsoleService(
        repository=console_repository,
        connection_access=schemii_connections,
        backends=backends,
        workspaces=workspaces,
        result_ttl=timedelta(seconds=selected_admin.console_results.result_ttl_seconds),
        row_page_size=selected_admin.console_results.page_rows,
        page_memory_bytes=selected_admin.console_results.page_memory_bytes,
        maximum_live_read_sessions=(
            selected_admin.console_results.maximum_live_read_sessions
        ),
        maximum_live_read_sessions_per_identity=min(
            selected_admin.console_results.maximum_live_read_sessions,
            max(1, selected_admin.postgres_connections.maximum_per_identity - 1),
        ),
        query_history_limit=selected_admin.console_history.limit,
        statement_limit=selected_admin.console.maximum_statements_per_run,
        transaction_idle_ttl=timedelta(
            seconds=selected_admin.console.transaction_idle_seconds
        ),
        transaction_maximum_ttl=timedelta(
            seconds=selected_admin.console.transaction_maximum_seconds
        ),
        maximum_saved_queries_per_workspace=(
            selected_admin.console.maximum_saved_queries_per_workspace
        ),
        limit_events=metadata.limit_events,
    )
    ai_repository: AiRepository = (
        PostgresAiRepository(metadata.connection_factory, selected_admin.ai)
        if metadata.connection_factory is not None
        else InMemoryAiRepository(selected_admin.ai)
    )
    return ApplicationServices(
        metadata=metadata,
        connections=connections,
        backends=backends,
        workspaces=workspaces,
        designs=designs,
        migrations=migrations,
        console=console,
        admin_config=selected_admin,
        ai_repository=ai_repository,
        models=models,
        dashboards=(
            PostgresDashboardRepository(metadata.connection_factory)
            if metadata.connection_factory is not None
            else InMemoryDashboardRepository(models=models)
        ),
        model_catalogs=ModelCatalogs(
            maximum_entries=selected_admin.schemoo.maximum_cached_catalogs,
            refresh_seconds=selected_admin.schemoo.catalog_refresh_seconds,
        ),
    )


def build_metadata(
    selected_admin: AdminConfig,
    *,
    member: MemberLease | None = None,
    lanes: ClusterMetadata | None = None,
) -> MetadataRepositories:
    return create_metadata_repositories(
        member=member,
        lanes=lanes,
        maximum_connections_per_owner=(
            selected_admin.resources.maximum_connections_per_user
        ),
        limit_event_retention_days=selected_admin.limit_events.retention_days,
        maximum_limit_events=selected_admin.limit_events.maximum_events,
        credential_inactivity_days=selected_admin.ai.credential_inactivity_days,
        credential_expiration_enabled=selected_admin.ai.credential_expiration_enabled,
    )
