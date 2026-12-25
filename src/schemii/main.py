"""Assemble the Schemii API application."""

import asyncio
import logging
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass, replace
from datetime import timedelta
from typing import AsyncIterator

from schemii.schemii.bulk_jobs.repository import JobRepository
from schemii.schemii.bulk_jobs.service import BulkJobService
from schemii.schemii.bulk_jobs.routes import router as bulk_jobs_router
from fastapi import APIRouter, FastAPI

from schemii.common.api import install_api_error_handlers, install_api_middleware
from schemii.common.api.models import ApiErrorResponse
from schemii.common.api.routes import router as runtime_router
from schemii.common.api.runtime import RuntimeConfig
from schemii.common.admin_config import AdminConfig
from schemii.common.ai.credential_lifecycle import CredentialExpiryWorker, router as activity_router
from schemii.common.ai.model_catalog import ModelCatalogWorker, ZenModelCatalog
from schemii.common.ai.routes import (router as ai_provider_router,
    admin_router as ai_provider_admin_router, shared_codex_router as ai_shared_codex_admin_router)
from schemii.common.connections.routes import router as connections_router
from schemii.common.connections.policy import (
    CompositeConnectionTargetPolicy,
    InternalOnlyConnectionTargetPolicy,
)
from schemii.common.connections.service import ConnectionService
from schemii.common.connections.snapshots import snapshot_registry_from_environment
from schemii.common.sqlite import writable
from schemii.common.developer_inspection import install_developer_inspection
from schemii.common.metadata import MetadataRepositories, create_metadata_repositories
from schemii.common.metadata.migrations import (
    MIGRATION_PACKAGE as COMMON_METADATA_MIGRATION_PACKAGE,
)
from schemii.common.postgres import (
    PostgresCatalogLimits,
    PostgresGateway,
    PsycopgPostgresGateway,
)
from schemii.schemer.admission import ReportAdmission, ReportAdmissionMiddleware, run_native
from schemii.schemer.routes import router as schemer_router
from schemii.schemii.designs.postgres_store import PostgresDesignRepository
from schemii.schemii.designs.store import DesignRepository, InMemoryDesignRepository
from schemii.schemii.frontend import install_schemii_frontend
from schemii.common.frontend import COMMON_IMPORT_MAP, install_common_frontend
from schemii.schemii.ai.repository import AiRepository, InMemoryAiRepository, PostgresAiRepository
from schemii.schemii.ai.service import AiService
from schemii.schemii.console.repository import (
    InMemoryConsoleRepository,
    PostgresConsoleRepository,
)
from schemii.schemii.console.service import ConsoleService
from schemii.schemii.console.snapshot_reads import SnapshotReads
from schemii.schemii.console.working_service import WorkingOutcomes
from schemii.schemii.console.connection_dependencies import PostgresConsoleConnectionDependencies
from schemii.schemii.migrations.repository import (
    InMemoryMigrationRepository,
    PostgresMigrationRepository,
)
from schemii.schemii.migrations.service import MigrationService
from schemii.schemii.migrations.worker import MigrationExecutionWorker
from schemii.schemii.metadata import (
    MIGRATION_PACKAGE as SCHEMII_METADATA_MIGRATION_PACKAGE,
)
from schemii.schemii.routes import router as schemii_router
from schemii.schemii.workspaces.store import (
    InMemoryWorkspaceRepository,
    WorkspaceRepository,
)
from schemii.schemii.workspaces.postgres_store import PostgresWorkspaceRepository
from schemii.schemoo.routes import router as schemoo_router
from schemii.schemoo.frontend import install_schemoo_frontend
from schemii.schemer.frontend import SCHEMER_IMPORT_MAP, install_schemer_frontend
from schemii.schemoo.catalog import ModelCatalogs
from schemii.schemoo.store import ModelRepository, InMemoryModelRepository, PostgresModelRepository
from schemii.schemoo.metadata.migrations import MIGRATION_PACKAGE as SCHEMOO_METADATA_MIGRATION_PACKAGE
from schemii.schemer.metadata.migrations import MIGRATION_PACKAGE as SCHEMER_METADATA_MIGRATION_PACKAGE
from schemii.schemer.dashboard_store import InMemoryDashboardRepository, PostgresDashboardRepository
from schemii.schemer.dashboard_routes import router as dashboard_router
from schemii.common.query_executions.routes import router as query_executions_router


CHAT_MAINTENANCE_SECONDS = 60


@dataclass(frozen=True)
class ApplicationServices:
    metadata: MetadataRepositories
    connections: ConnectionService
    postgres: PostgresGateway
    workspaces: WorkspaceRepository
    designs: DesignRepository
    migrations: MigrationService | None = None
    console: ConsoleService | None = None
    admin_config: AdminConfig = AdminConfig()
    ai_repository: AiRepository | None = None
    models: ModelRepository | None = None
    model_catalogs: ModelCatalogs | None = None
    dashboards: InMemoryDashboardRepository | PostgresDashboardRepository | None = None


def create_services(
    runtime_config: RuntimeConfig | None = None,
    admin_config: AdminConfig | None = None,
) -> ApplicationServices:
    selected_runtime = runtime_config or RuntimeConfig.from_env()
    selected_admin = admin_config or AdminConfig.from_env()
    metadata = create_metadata_repositories(
        migration_packages=(
            COMMON_METADATA_MIGRATION_PACKAGE,
            SCHEMII_METADATA_MIGRATION_PACKAGE,
            SCHEMOO_METADATA_MIGRATION_PACKAGE,
            SCHEMER_METADATA_MIGRATION_PACKAGE,
        ),
        maximum_connections_per_owner=(
            selected_admin.resources.maximum_connections_per_user
        ),
        limit_event_retention_days=selected_admin.limit_events.retention_days,
        maximum_limit_events=selected_admin.limit_events.maximum_events,
        credential_inactivity_days=selected_admin.ai.credential_inactivity_days,
        credential_expiration_enabled=selected_admin.ai.credential_expiration_enabled,
    )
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
    models = (PostgresModelRepository(metadata.connection_factory,
              maximum_models_per_owner=selected_admin.resources.maximum_models_per_user,
              maximum_document_bytes=selected_admin.resources.maximum_model_document_bytes)
              if metadata.connection_factory is not None else InMemoryModelRepository(
              maximum_models_per_owner=selected_admin.resources.maximum_models_per_user,
              maximum_document_bytes=selected_admin.resources.maximum_model_document_bytes))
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
    migration_repository = (
        PostgresMigrationRepository(
            metadata.connection_factory,
            history_action_limit=history_limit,
        )
        if metadata.connection_factory is not None
        else InMemoryMigrationRepository(designs)
    )
    mutation_guard = getattr(designs, "set_mutation_guard", None)
    if callable(mutation_guard):
        mutation_guard(migration_repository.has_active_execution)
    postgres = PsycopgPostgresGateway(
        limits=PostgresCatalogLimits(
            max_namespaces=selected_admin.postgres_catalog.maximum_namespaces,
            max_tables=selected_admin.postgres_catalog.maximum_tables,
            max_columns=selected_admin.postgres_catalog.maximum_columns,
            max_constraints=selected_admin.postgres_catalog.maximum_constraints,
            max_indexes=selected_admin.postgres_catalog.maximum_indexes,
            max_triggers=selected_admin.postgres_catalog.maximum_triggers,
            max_functions=selected_admin.postgres_catalog.maximum_functions,
            max_views=selected_admin.postgres_catalog.maximum_views,
            max_types=selected_admin.postgres_catalog.maximum_types,
            max_total_objects=(
                selected_admin.postgres_catalog.maximum_total_objects
            ),
            max_definition_bytes=(
                selected_admin.postgres_catalog.maximum_definition_bytes
            ),
            max_total_text_bytes=(
                selected_admin.postgres_catalog.maximum_total_text_bytes
            ),
        ),
        maximum_connections=selected_admin.postgres_connections.maximum_total,
        maximum_connections_per_identity=(
            selected_admin.postgres_connections.maximum_per_identity
        ),
        connection_acquire_timeout=(
            selected_admin.postgres_connections.acquire_timeout_seconds
        ),
        maximum_console_statements=(
            selected_admin.console.maximum_statements_per_run
        ),
        console_page_memory_bytes=selected_admin.console_results.page_memory_bytes,
        console_maximum_cell_bytes=(
            selected_admin.console_results.maximum_cell_bytes
        ),
        catalog_statement_timeout_seconds=(
            selected_admin.postgres_timeouts.catalog_statement_seconds
        ),
        migration_statement_timeout_seconds=(
            selected_admin.postgres_timeouts.migration_statement_seconds
        ),
        lock_timeout_seconds=selected_admin.postgres_timeouts.lock_wait_seconds,
        console_idle_transaction_seconds=(
            selected_admin.console.transaction_idle_seconds
        ),
    )
    connections = ConnectionService(
        metadata.connections,
        (workspaces, models),
        postgres=postgres,
        target_policy=target_policy,
        snapshot_registry=snapshot_registry_from_environment(),
        working_enabled=writable.enabled(),
    )
    schemii_connections = connections.for_product("schemii")
    migrations = MigrationService(
        repository=migration_repository,
        connection_access=schemii_connections,
        postgres=postgres,
        workspaces=workspaces,
        designs=designs,
        plan_ttl=timedelta(seconds=selected_admin.migrations.review_ttl_seconds),
        execution_lease_ttl=timedelta(
            seconds=selected_admin.migrations.execution_lease_seconds
        ),
        limit_events=metadata.limit_events,
    )
    console_repository = (
        PostgresConsoleRepository(metadata.connection_factory)
        if metadata.connection_factory is not None
        else InMemoryConsoleRepository()
    )
    if metadata.connection_factory is not None:
        connections.register_dependency_provider(PostgresConsoleConnectionDependencies(metadata.connection_factory))
    console = ConsoleService(
        repository=console_repository,
        connection_access=schemii_connections,
        postgres=postgres,
        workspaces=workspaces,
        result_ttl=timedelta(
            seconds=selected_admin.console_results.result_ttl_seconds
        ),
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
        postgres=postgres,
        workspaces=workspaces,
        designs=designs,
        migrations=migrations,
        console=console,
        admin_config=selected_admin,
        ai_repository=ai_repository,
        models=models,
        dashboards=(PostgresDashboardRepository(metadata.connection_factory)
                    if metadata.connection_factory is not None else InMemoryDashboardRepository(models=models)),
        model_catalogs=ModelCatalogs(maximum_entries=selected_admin.schemoo.maximum_cached_catalogs,
                                    refresh_seconds=selected_admin.schemoo.catalog_refresh_seconds),
    )


COMMON_ROUTERS: tuple[APIRouter, ...] = (
    runtime_router,
    connections_router,
    ai_provider_router,
    ai_provider_admin_router,
    ai_shared_codex_admin_router,
)


PRODUCT_ROUTERS: tuple[APIRouter, ...] = (
    schemii_router,
    schemoo_router,
    schemer_router,
    dashboard_router,
)


def create_app(
    services: ApplicationServices | None = None,
    *,
    runtime_config: RuntimeConfig | None = None,
    developer_inspection: bool = False,
) -> FastAPI:
    """Create the API and connect each product router."""
    active_services = services or create_services(runtime_config)
    schemii_connections = active_services.connections.for_product("schemii")
    if active_services.migrations is None:
        if active_services.metadata.durable:
            raise RuntimeError(
                "Durable application services require an explicit durable migration repository"
            )
        migration_repository = InMemoryMigrationRepository(active_services.designs)
        mutation_guard = getattr(active_services.designs, "set_mutation_guard", None)
        if callable(mutation_guard):
            mutation_guard(migration_repository.has_active_execution)
        active_services = replace(
            active_services,
            migrations=MigrationService(
                repository=migration_repository,
                connection_access=schemii_connections,
                postgres=active_services.postgres,
                workspaces=active_services.workspaces,
                designs=active_services.designs,
                plan_ttl=timedelta(
                    seconds=active_services.admin_config.migrations.review_ttl_seconds
                ),
                execution_lease_ttl=timedelta(
                    seconds=active_services.admin_config.migrations.execution_lease_seconds
                ),
                limit_events=active_services.metadata.limit_events,
            ),
        )
    assert active_services.migrations is not None
    if active_services.console is None:
        active_services = replace(
            active_services,
            console=ConsoleService(
                repository=InMemoryConsoleRepository(),
                connection_access=schemii_connections,
                postgres=active_services.postgres,
                workspaces=active_services.workspaces,
                result_ttl=timedelta(
                    seconds=active_services.admin_config.console_results.result_ttl_seconds
                ),
                row_page_size=active_services.admin_config.console_results.page_rows,
                page_memory_bytes=(
                    active_services.admin_config.console_results.page_memory_bytes
                ),
                maximum_live_read_sessions=(
                    active_services.admin_config.console_results.maximum_live_read_sessions
                ),
                maximum_live_read_sessions_per_identity=min(
                    active_services.admin_config.console_results.maximum_live_read_sessions,
                    max(
                        1,
                        active_services.admin_config.postgres_connections.maximum_per_identity
                        - 1,
                    ),
                ),
                query_history_limit=active_services.admin_config.console_history.limit,
                statement_limit=(
                    active_services.admin_config.console.maximum_statements_per_run
                ),
                transaction_idle_ttl=timedelta(
                    seconds=active_services.admin_config.console.transaction_idle_seconds
                ),
                transaction_maximum_ttl=timedelta(
                    seconds=active_services.admin_config.console.transaction_maximum_seconds
                ),
                maximum_saved_queries_per_workspace=(
                    active_services.admin_config.console.maximum_saved_queries_per_workspace
                ),
                limit_events=active_services.metadata.limit_events,
            ),
        )
    migration_worker = MigrationExecutionWorker(
        active_services.migrations.execution_coordinator,
        poll_interval_seconds=active_services.admin_config.migrations.worker_poll_seconds,
    )

    @asynccontextmanager
    async def lifespan(application: FastAPI) -> AsyncIterator[None]:
        await asyncio.to_thread(application.state.bulk_jobs.repository.recover)
        await asyncio.to_thread(application.state.ai_service.recover_interrupted)
        await asyncio.to_thread(application.state.schemoo_ai.store.prune, True)
        await asyncio.to_thread(application.state.schemer_ai.store.prune, True)
        chat_maintenance_stop = asyncio.Event()
        async def maintain_chats():
            while not chat_maintenance_stop.is_set():
                try:
                    await asyncio.wait_for(chat_maintenance_stop.wait(), timeout=CHAT_MAINTENANCE_SECONDS)
                except asyncio.TimeoutError:
                    try:
                        await asyncio.to_thread(application.state.snapshot_reads.prune)
                    except Exception:
                        logging.getLogger(__name__).error("Snapshot read maintenance failed")
                    try:
                        await asyncio.to_thread(application.state.schemoo_ai.maintain)
                        await asyncio.to_thread(application.state.schemer_ai.maintain)
                    except Exception:
                        logging.getLogger(__name__).exception("Product chat maintenance failed")
        chat_maintenance=asyncio.create_task(maintain_chats(), name="product-chat-maintenance")
        active_services.migrations.set_execution_waker(migration_worker.notify)
        await migration_worker.start()
        credential_worker = CredentialExpiryWorker(
            active_services.metadata.ai_credentials,
            enabled=active_services.admin_config.ai.credential_expiration_enabled,
        )
        await credential_worker.start()
        catalog_worker = (
            ModelCatalogWorker(application.state.ai_model_catalog)
            if application.state.ai_model_catalog is not None else None
        )
        if catalog_worker is not None:
            await catalog_worker.start()
        raw_maintenance_stop = asyncio.Event()
        raw_maintenance = asyncio.create_task(
            application.state.raw_console.maintain(raw_maintenance_stop),
            name="raw-console-maintenance",
        )
        try:
            yield
        finally:
            raw_maintenance_stop.set()
            chat_maintenance_stop.set()

            async def join_maintenance(task):
                await task

            async def close_owned_resources():
                # Callbacks run in reverse order, including after a stop fails.
                # Metadata admission stays open until every consumer is joined
                # or reports its own failure; native leases still own release.
                async with AsyncExitStack() as cleanup:
                    cleanup.push_async_callback(asyncio.to_thread, active_services.metadata.close)
                    cleanup.push_async_callback(migration_worker.stop)
                    cleanup.callback(active_services.migrations.set_execution_waker, None)
                    assert active_services.console is not None
                    cleanup.callback(active_services.console.close)
                    cleanup.push_async_callback(asyncio.to_thread, application.state.raw_console.close)
                    cleanup.push_async_callback(asyncio.to_thread, application.state.snapshot_reads.close)
                    cleanup.push_async_callback(asyncio.to_thread, application.state.bulk_jobs.close)
                    cleanup.push_async_callback(credential_worker.stop)
                    if catalog_worker is not None:
                        cleanup.push_async_callback(catalog_worker.stop)
                    cleanup.push_async_callback(join_maintenance, chat_maintenance)
                    cleanup.push_async_callback(join_maintenance, raw_maintenance)
                    cleanup.push_async_callback(application.state.report_admission.close)

            closing = asyncio.create_task(close_owned_resources(), name="schemii-shutdown")
            interrupted = False
            while not closing.done():
                try:
                    # Cancelling to_thread doesn't stop its actual native work.
                    # Keep ownership and join cleanup even after repeated cancel.
                    await asyncio.shield(closing)
                except asyncio.CancelledError:
                    interrupted = True
            closing.result()
            if interrupted:
                raise asyncio.CancelledError

    application = FastAPI(
        title="Schemii",
        version="0.1.0",
        description="Unified API for Schemii, Schemoo, and Schemer",
        lifespan=lifespan,
        responses={
            400: {"model": ApiErrorResponse, "description": "Invalid request"},
            404: {"model": ApiErrorResponse, "description": "Resource not found"},
            409: {"model": ApiErrorResponse, "description": "State conflict"},
            422: {"model": ApiErrorResponse, "description": "Contract validation failed"},
            500: {"model": ApiErrorResponse, "description": "Internal server error"},
            502: {"model": ApiErrorResponse, "description": "PostgreSQL operation failed"},
            503: {"model": ApiErrorResponse, "description": "Required service unavailable"},
        },
    )
    from schemii.common.ai.prototype import PiClient, router as pi_router

    from schemii.common.auth.service import AuthService
    from schemii.common.auth.routes import router as auth_router
    from schemii.common.auth.middleware import AuthenticationMiddleware
    application.state.auth = AuthService(active_services.metadata.connection_factory)
    if hasattr(active_services.connections, "set_authority"):
        active_services.connections.set_authority(application.state.auth)
    # These long-lived services also run outside HTTP requests. Give them an
    # explicit product scope so queued work rechecks the role before opening DB.
    if services is not None and services.migrations is not None:
        active_services.migrations.set_connection_access(schemii_connections)
    if services is not None and services.console is not None:
        set_console_connection_access = getattr(
            active_services.console, "set_connection_access", None
        )
        if callable(set_console_connection_access):
            set_console_connection_access(schemii_connections)
    from schemii.common.auth.dependencies import AccountConnectionDependencies
    if application.state.auth.enabled:
        active_services.connections.register_dependency_provider(AccountConnectionDependencies(application.state.auth))
    application.state.working_outcomes = WorkingOutcomes(active_services.metadata.connection_factory)
    application.state.snapshot_reads = SnapshotReads()
    application.state.auth.watch_snapshot_grants(application.state.snapshot_reads.grants_changing)

    def on_denied(identity) -> None:
        if "schemii:access" not in identity.capabilities:
            application.state.snapshot_reads.retire_actor(identity.user["id"])

    application.add_middleware(
        AuthenticationMiddleware, run_native=run_native, on_denied=on_denied
    )
    application.state.report_admission = ReportAdmission()
    application.add_middleware(ReportAdmissionMiddleware)
    application.include_router(auth_router)
    from schemii.common.auth.resources import router as account_resources_router
    application.include_router(account_resources_router)
    from schemii.common.auth.managed_connections import router as managed_connections_router
    application.include_router(managed_connections_router)
    application.state.services = active_services
    application.state.pi_client = PiClient.from_env()
    application.state.ai_model_catalog = (
        ZenModelCatalog(
            refresh_seconds=active_services.admin_config.ai.catalog_refresh_seconds,
            max_stale_seconds=active_services.admin_config.ai.catalog_max_stale_seconds,
        )
        if active_services.admin_config.ai.enabled and application.state.pi_client is not None
        else None
    )
    from schemii.schemii.console.raw_session import RawSessionService, router as raw_console_router
    application.state.raw_console = RawSessionService(active_services.console, schemii_connections, active_services.postgres)
    application.include_router(raw_console_router)
    application.state.bulk_jobs = BulkJobService(
        JobRepository(active_services.metadata.connection_factory),
        active_services.console, schemii_connections, active_services.postgres,
    )
    register_workspace_guard = getattr(
        active_services.workspaces, "add_mutation_guard", None
    )
    if callable(register_workspace_guard):
        def has_active_bulk_work(owner, workspace):
            return any(
                job["status"] in {"queued", "running", "cancelling", "reconciliation_required"}
                for job in application.state.bulk_jobs.repository.list(owner, workspace)
            )

        register_workspace_guard(has_active_bulk_work)
    application.include_router(bulk_jobs_router)
    application.include_router(pi_router)
    application.include_router(activity_router)
    application.include_router(query_executions_router, prefix="/api/v1/common")
    from schemii.common.ai.pi import PiRuntime
    ai_runtime = (
        PiRuntime(application.state.pi_client, active_services.metadata.ai_credentials,
                  application.state.ai_model_catalog, active_services.admin_config.ai,
                  instance_store=active_services.metadata.ai_instance_providers,
                  auth=application.state.auth)
        if application.state.pi_client is not None else None
    )
    application.state.ai_service = AiService(
        active_services.ai_repository
        or InMemoryAiRepository(active_services.admin_config.ai),
        ai_runtime,
        active_services,
        connection_access=schemii_connections,
    )
    application.state.ai_service.raw_console = application.state.raw_console
    from schemii.common.ai.conversation_store import ConversationStore
    from schemii.common.ai.conversations import Conversations
    from schemii.schemoo import ai_tools
    from schemii.schemoo.ai_routes import router as schemoo_ai_router
    from schemii.schemer import ai_tools as schemer_ai_tools
    from schemii.schemer.ai_routes import router as schemer_ai_router
    application.state.ai_runtime = ai_runtime
    application.state.schemoo_ai = Conversations(
        ConversationStore(active_services.metadata.connection_factory,active_services.admin_config.ai,"schemoo"),
        ai_runtime,active_services,ai_tools,auth=application.state.auth,
    )
    application.state.schemer_ai = Conversations(
        ConversationStore(active_services.metadata.connection_factory,active_services.admin_config.ai,"schemer","dashboardId"),
        ai_runtime,active_services,schemer_ai_tools,auth=application.state.auth,
    )
    application.include_router(schemoo_ai_router)
    application.include_router(schemer_ai_router)
    application.state.migration_worker = migration_worker
    install_api_middleware(application, import_maps=(COMMON_IMPORT_MAP, SCHEMER_IMPORT_MAP))
    install_api_error_handlers(application)

    for router in COMMON_ROUTERS:
        application.include_router(router)

    for router in PRODUCT_ROUTERS:
        application.include_router(router)

    if developer_inspection:
        install_developer_inspection(application)
    install_common_frontend(application)
    install_schemii_frontend(application)
    install_schemoo_frontend(application)
    install_schemer_frontend(application)

    return application


runtime_config = RuntimeConfig.from_env()
app = create_app(
    runtime_config=runtime_config,
    developer_inspection=runtime_config.developer_inspection,
)
