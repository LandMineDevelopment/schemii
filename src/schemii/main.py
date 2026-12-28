"""Assemble the Schemii API application."""

import asyncio
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import replace
from datetime import timedelta
from typing import AsyncIterator

from fastapi import APIRouter, FastAPI

from schemii.common.admin_config import AdminConfig
from schemii.common.ai.conversation_store import ConversationStore
from schemii.common.ai.conversations import Conversations
from schemii.common.ai.credential_lifecycle import router as activity_router
from schemii.common.ai.model_catalog import ZenModelCatalog
from schemii.common.ai.pi import PiRuntime
from schemii.common.ai.pi_pool import RuntimePool
from schemii.common.ai.prototype import PiClient
from schemii.common.ai.pi_bindings import PiBindings
from schemii.common.ai.prototype import router as pi_router
from schemii.common.ai.routes import (
    admin_router as ai_provider_admin_router,
)
from schemii.common.ai.routes import (
    router as ai_provider_router,
)
from schemii.common.ai.routes import (
    shared_codex_router as ai_shared_codex_admin_router,
)
from schemii.common.api import install_api_error_handlers, install_api_middleware
from schemii.common.api.models import ApiErrorResponse
from schemii.common.api.routes import router as runtime_router
from schemii.common.api.runtime import RuntimeConfig
from schemii.common.auth.dependencies import AccountConnectionDependencies
from schemii.common.auth.managed_connections import router as managed_connections_router
from schemii.common.auth.middleware import AuthenticationMiddleware
from schemii.common.auth.resources import router as account_resources_router
from schemii.common.auth.routes import router as auth_router
from schemii.common.auth.service import AuthService
from schemii.common.connections.routes import router as connections_router
from schemii.common.developer_inspection import install_developer_inspection
from schemii.common.frontend import COMMON_IMPORT_MAP, install_common_frontend
from schemii.common.metadata.serving import ServingOwner
from schemii.common.metadata.migrations import (
    MIGRATION_PACKAGE as COMMON_METADATA_MIGRATION_PACKAGE,
)
from schemii.common.query_executions.control_http import QueryControlMiddleware, router as controls_router
from schemii.common.query_executions.routes import router as query_executions_router
from schemii.common.tasks import join
from schemii.fleet import Fleet, load_profile
from schemii.lifespan import ServingMiddleware, running
from schemii.schemer import ai_tools as schemer_ai_tools
from schemii.schemer.admission import (
    ReportAdmission,
    ReportAdmissionMiddleware,
    run_native,
)
from schemii.schemer.ai_routes import router as schemer_ai_router
from schemii.schemer.dashboard_routes import router as dashboard_router
from schemii.schemer.frontend import SCHEMER_IMPORT_MAP, install_schemer_frontend
from schemii.schemer.metadata.migrations import (
    MIGRATION_PACKAGE as SCHEMER_METADATA_MIGRATION_PACKAGE,
)
from schemii.schemer.routes import router as schemer_router
from schemii.schemii.ai.repository import InMemoryAiRepository
from schemii.schemii.ai.service import AiService
from schemii.schemii.bulk_jobs.repository import JobRepository
from schemii.schemii.bulk_jobs.routes import router as bulk_jobs_router
from schemii.schemii.bulk_jobs.service import BulkJobService
from schemii.schemii.console.raw_session import (
    RawSessionService,
)
from schemii.schemii.console.raw_session import (
    router as raw_console_router,
)
from schemii.schemii.console.repository import (
    InMemoryConsoleRepository,
)
from schemii.schemii.console.service import ConsoleService
from schemii.schemii.console.snapshot_reads import SnapshotReads
from schemii.schemii.console.working_service import WorkingOutcomes
from schemii.schemii.frontend import install_schemii_frontend
from schemii.schemii.metadata import (
    MIGRATION_PACKAGE as SCHEMII_METADATA_MIGRATION_PACKAGE,
)
from schemii.schemii.migrations.repository import (
    InMemoryMigrationRepository,
)
from schemii.schemii.migrations.service import MigrationService
from schemii.schemii.migrations.worker import MigrationExecutionWorker
from schemii.schemii.routes import router as schemii_router
from schemii.schemoo import ai_tools
from schemii.schemoo.ai_routes import router as schemoo_ai_router
from schemii.schemoo.frontend import install_schemoo_frontend
from schemii.schemoo.metadata.migrations import (
    MIGRATION_PACKAGE as SCHEMOO_METADATA_MIGRATION_PACKAGE,
)
from schemii.schemoo.routes import router as schemoo_router
from schemii.services import ApplicationServices, build_metadata, create_services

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


def _bind(
    application: FastAPI, active_services: ApplicationServices, *, injected: bool
) -> None:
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
    if active_services.console is None:
        active_services = replace(
            active_services,
            console=ConsoleService(
                repository=InMemoryConsoleRepository(),
                connection_access=schemii_connections,
                backends=active_services.backends,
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
    migrations = active_services.migrations
    assert migrations is not None
    migration_worker = MigrationExecutionWorker(
        migrations.execution_coordinator,
        can_claim=lambda: active_services.metadata.serving.live,
        poll_interval_seconds=active_services.admin_config.migrations.worker_poll_seconds,
    )

    application.state.auth = AuthService(active_services.metadata.connection_factory)
    if hasattr(active_services.connections, "set_authority"):
        active_services.connections.set_authority(application.state.auth)
    # These long-lived services also run outside HTTP requests. Give them an
    # explicit product scope so queued work rechecks the role before opening DB.
    if injected and active_services.migrations is not None:
        migrations.set_connection_access(schemii_connections)
    if injected and active_services.console is not None:
        set_console_connection_access = getattr(
            active_services.console, "set_connection_access", None
        )
        if callable(set_console_connection_access):
            set_console_connection_access(schemii_connections)
    if application.state.auth.enabled:
        active_services.connections.register_dependency_provider(
            AccountConnectionDependencies(application.state.auth)
        )
    application.state.working_outcomes = WorkingOutcomes(
        active_services.metadata.connection_factory
    )
    application.state.snapshot_reads = SnapshotReads(active_services.connections.permits)
    application.state.auth.watch_snapshot_grants(
        application.state.snapshot_reads.grants_changing
    )

    application.state.report_admission = ReportAdmission(
        permits=active_services.connections.permits
    )
    application.state.services = active_services
    if active_services.metadata.member is not None:
        pool = active_services.pi_pool
        repository = active_services.ai_repository
        if pool is None or repository is None:
            raise RuntimeError("A fleet member requires durable AI bindings")
        application.state.pi_client = PiBindings(pool, repository.turns)
    else:
        application.state.pi_client = PiClient.from_env()
    application.state.ai_model_catalog = (
        ZenModelCatalog(
            refresh_seconds=active_services.admin_config.ai.catalog_refresh_seconds,
            max_stale_seconds=active_services.admin_config.ai.catalog_max_stale_seconds,
        )
        if active_services.admin_config.ai.enabled
        and application.state.pi_client is not None
        else None
    )
    application.state.raw_console = RawSessionService(
        active_services.console, schemii_connections
    )
    application.state.bulk_jobs = BulkJobService(
        JobRepository(
            active_services.metadata.connection_factory, active_services.workspaces
        ),
        active_services.console,
        schemii_connections,
        registry=active_services.backends,
        serving=None if active_services.metadata.member else active_services.metadata.serving,
        ledger=active_services.metadata.permits("bulk"),
        workers=active_services.admin_config.console.bulk_workers,
    )
    register_workspace_guard = getattr(
        active_services.workspaces, "add_mutation_guard", None
    )
    if callable(register_workspace_guard):

        def has_active_bulk_work(owner, workspace):
            return any(
                job["status"]
                in {"queued", "running", "cancelling", "reconciliation_required"}
                for job in application.state.bulk_jobs.repository.list(owner, workspace)
            )

        register_workspace_guard(has_active_bulk_work)
    ai_runtime = (
        PiRuntime(
            application.state.pi_client,
            active_services.metadata.ai_credentials,
            application.state.ai_model_catalog,
            active_services.admin_config.ai,
            instance_store=active_services.metadata.ai_instance_providers,
            auth=application.state.auth,
        )
        if application.state.pi_client is not None
        else None
    )
    application.state.ai_service = AiService(
        active_services.ai_repository
        or InMemoryAiRepository(active_services.admin_config.ai),
        ai_runtime,
        active_services,
        connection_access=schemii_connections,
    )
    application.state.ai_service.raw_console = application.state.raw_console
    application.state.ai_runtime = ai_runtime
    turns = application.state.ai_service.repository.turns
    turns.permits = active_services.connections.permits
    application.state.schemoo_ai = Conversations(
        ConversationStore(
            active_services.metadata.connection_factory,
            active_services.admin_config.ai,
            "schemoo", turns=turns,
        ),
        ai_runtime,
        active_services,
        ai_tools,
        auth=application.state.auth,
    )
    application.state.schemer_ai = Conversations(
        ConversationStore(
            active_services.metadata.connection_factory,
            active_services.admin_config.ai,
            "schemer",
            "dashboardId", turns=turns,
        ),
        ai_runtime,
        active_services,
        schemer_ai_tools,
        auth=application.state.auth,
    )
    application.state.migration_worker = migration_worker


def create_app(
    services: ApplicationServices | None = None,
    *,
    runtime_config: RuntimeConfig | None = None,
    developer_inspection: bool | None = None,
) -> FastAPI:
    """Create the API and connect each product router."""

    @asynccontextmanager
    async def lifespan(application: FastAPI) -> AsyncIterator[None]:
        runtime = runtime_config or RuntimeConfig.from_env()
        admin = services.admin_config if services else AdminConfig.from_env()
        profile = load_profile(runtime)
        if profile and (services is not None or developer_inspection):
            raise RuntimeError(
                "A governed deployment requires its own durable services"
            )
        fleet = profile if isinstance(profile, Fleet) else None
        migrations = (
            COMMON_METADATA_MIGRATION_PACKAGE,
            SCHEMII_METADATA_MIGRATION_PACKAGE,
            SCHEMOO_METADATA_MIGRATION_PACKAGE,
            SCHEMER_METADATA_MIGRATION_PACKAGE,
        )
        async with AsyncExitStack() as resources:
            if fleet:
                metadata = await resources.enter_async_context(
                    fleet.admit(admin, migrations)
                )
            else:
                metadata = services.metadata if services else build_metadata(admin)
                if not isinstance(metadata.serving, ServingOwner):
                    raise RuntimeError("No fleet admission")
                if profile and not metadata.durable:
                    raise RuntimeError(
                        "A governed deployment requires durable metadata"
                    )
                expected = profile.contract(migrations) if profile else None
                await resources.enter_async_context(
                    metadata.serving.admit(migrations, expected=expected)
                )

            async def close_services(active: ApplicationServices) -> None:
                await join(asyncio.create_task(asyncio.to_thread(active.close)))

            def open_services() -> ApplicationServices:
                active = services or create_services(
                    runtime, admin, metadata=metadata, serving=True
                )
                resources.push_async_callback(close_services, active)
                if fleet:
                    pool = RuntimePool.from_env(
                        private_rehearsal=fleet.discovery is None
                    )
                    return replace(active, pi_pool=pool)
                return active

            # Mount verification can block. Finish registering cleanup even
            # when the lifetime is cancelled during native startup.
            active = await join(asyncio.create_task(asyncio.to_thread(open_services)))
            _bind(application, active, injected=services is not None)
            inspect = (
                runtime.developer_inspection
                if developer_inspection is None
                else developer_inspection
            )
            if inspect:
                await asyncio.to_thread(install_developer_inspection, application)
            if fleet:
                await resources.enter_async_context(fleet.publish(application))
            async with running(application):
                yield

    application = FastAPI(
        title="Schemii",
        version="0.1.0",
        description="Unified API for Schemii, Schemoo, and Schemer",
        docs_url=None,
        redoc_url=None,
        lifespan=lifespan,
        responses={
            400: {"model": ApiErrorResponse, "description": "Invalid request"},
            404: {"model": ApiErrorResponse, "description": "Resource not found"},
            409: {"model": ApiErrorResponse, "description": "State conflict"},
            422: {
                "model": ApiErrorResponse,
                "description": "Contract validation failed",
            },
            500: {"model": ApiErrorResponse, "description": "Internal server error"},
            502: {
                "model": ApiErrorResponse,
                "description": "PostgreSQL operation failed",
            },
            503: {
                "model": ApiErrorResponse,
                "description": "Required service unavailable",
            },
        },
    )

    def on_denied(identity) -> None:
        if "schemii:access" not in identity.capabilities:
            application.state.snapshot_reads.retire_actor(identity.user["id"])

    application.add_middleware(ReportAdmissionMiddleware)
    application.add_middleware(QueryControlMiddleware)
    application.add_middleware(
        AuthenticationMiddleware, run_native=run_native, on_denied=on_denied
    )
    application.add_middleware(ServingMiddleware)
    from schemii.common.api.placements import router as placements
    application.include_router(placements, prefix="/api/v1", include_in_schema=False)
    application.include_router(auth_router)
    application.include_router(account_resources_router)
    application.include_router(managed_connections_router)
    application.include_router(raw_console_router)
    application.include_router(bulk_jobs_router)
    application.include_router(pi_router)
    application.include_router(activity_router)
    application.include_router(query_executions_router, prefix="/api/v1/common")
    application.include_router(controls_router, prefix="/api/v1/common")
    application.include_router(schemoo_ai_router)
    application.include_router(schemer_ai_router)
    install_api_middleware(
        application, import_maps=(COMMON_IMPORT_MAP, SCHEMER_IMPORT_MAP)
    )
    install_api_error_handlers(application)

    for router in COMMON_ROUTERS:
        application.include_router(router)

    for router in PRODUCT_ROUTERS:
        application.include_router(router)

    install_common_frontend(application)
    install_schemii_frontend(application)
    install_schemoo_frontend(application)
    install_schemer_frontend(application)

    return application


app = create_app()
