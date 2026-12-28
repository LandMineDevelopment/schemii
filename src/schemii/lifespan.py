"""Start and retire application work only within the serving lifetime."""

import asyncio
from contextlib import AsyncExitStack, asynccontextmanager
from typing import AsyncIterator

from fastapi import FastAPI
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from schemii.common.api.errors import not_serving_response
from schemii.common.api.routes import ReadinessResponse
from schemii.common.metadata.serving import ApplicationConnections, ServingOwner
from schemii.common.tasks import join
from schemii.maintenance import maintain


class ServingMiddleware:
    def __init__(self, app: ASGIApp):
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http":
            state = scope["app"].state
            if (
                not getattr(state, "accepting", False)
                or not state.services.metadata.serving.live
            ):
                if scope["path"] == "/api/v1/readiness":
                    metadata = getattr(
                        getattr(state, "services", None), "metadata", None
                    )
                    status = ReadinessResponse(
                        ready=False,
                        reason=(
                            "owner_lost"
                            if metadata and not metadata.serving.live
                            else "draining"
                            if hasattr(state, "accepting")
                            else "starting"
                        ),
                        metadata=metadata.storage if metadata else "unavailable",
                        persistence=("durable" if metadata.durable else "memory")
                        if metadata
                        else "unavailable",
                    )
                    response = JSONResponse(
                        status.model_dump(),
                        status_code=503,
                        headers={"Retry-After": "1"},
                    )
                else:
                    response = not_serving_response(Request(scope))
                return await response(scope, receive, send)
        await self.app(scope, receive, send)


@asynccontextmanager
async def running(application: FastAPI) -> AsyncIterator[None]:
    state = application.state
    services = state.services
    cleanup = AsyncExitStack()
    for close in (
        services.console.close,
        state.raw_console.close,
        state.snapshot_reads.close,
    ):
        cleanup.push_async_callback(asyncio.to_thread, close)
    try:

        def recover():
            services.console.recover()
            state.bulk_jobs.repository.recover(metadata.serving)
            state.ai_service.recover_interrupted()
            state.schemoo_ai.store.prune(True)
            state.schemer_ai.store.prune(True)

        metadata = services.metadata
        if metadata.member is not None:
            if not metadata.member.accepting or state.owner_ingress is None:
                raise RuntimeError("No admitted application route")
        elif metadata.durable:
            factory = metadata.connection_factory
            if not isinstance(factory, ApplicationConnections) or not isinstance(
                metadata.serving, ServingOwner
            ):
                raise RuntimeError(
                    "Startup recovery requires an owned metadata session"
                )
            await join(
                asyncio.create_task(
                    asyncio.to_thread(factory.recover, metadata.serving, recover)
                )
            )
        else:
            await join(asyncio.create_task(asyncio.to_thread(recover)))
        if not metadata.serving.live:
            raise RuntimeError("Lost ownership during startup")
        await cleanup.enter_async_context(maintain(application))
        cleanup.push_async_callback(state.report_admission.close)
        state.bulk_jobs.start()
        state.accepting = True
        yield
    finally:
        state.accepting = False
        state.migration_worker.stop_claiming()
        state.bulk_jobs.stop_admission()
        cleanup.push_async_callback(asyncio.to_thread, state.bulk_jobs.close)
        # First withdraw routing and new claims. Remaining callbacks still own
        # their leases, permits and open metadata until all native work joins.
        member = services.metadata.member
        if member and member.accepting:
            cleanup.push_async_callback(member.drain)
        # Cancelling a thread await does not stop its native work. Retain
        # ownership through the entire drain, including repeated cancellation.
        await join(asyncio.create_task(cleanup.aclose(), name="schemii-shutdown"))
