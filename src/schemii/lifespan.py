"""Start and retire application work only within the serving lifetime."""

import asyncio
import logging
from contextlib import AsyncExitStack, asynccontextmanager
from typing import AsyncIterator

from fastapi import FastAPI
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from schemii.common.ai.credential_lifecycle import CredentialExpiryWorker
from schemii.common.ai.model_catalog import ModelCatalogWorker
from schemii.common.api.errors import not_serving_response
from schemii.common.api.routes import ReadinessResponse
from schemii.common.metadata.serving import ApplicationConnections
from schemii.common.tasks import join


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


async def _maintain(application: FastAPI, stop: asyncio.Event) -> None:
    state = application.state
    while not stop.is_set():
        try:
            await asyncio.wait_for(stop.wait(), timeout=60)
        except asyncio.TimeoutError:
            for job in (
                state.services.console.prune,
                state.snapshot_reads.prune,
                state.schemoo_ai.maintain,
                state.schemer_ai.maintain,
            ):
                try:
                    await asyncio.to_thread(job)
                except Exception:
                    logging.getLogger(__name__).exception(
                        "Application maintenance failed"
                    )


@asynccontextmanager
async def running(application: FastAPI) -> AsyncIterator[None]:
    state = application.state
    services = state.services
    worker = state.migration_worker
    cleanup = AsyncExitStack()
    stop = asyncio.Event()
    cleanup.callback(services.console.close)
    for close in (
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
        if metadata.durable:
            factory = metadata.connection_factory
            if not isinstance(factory, ApplicationConnections):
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
        services.migrations.set_execution_waker(worker.notify)
        cleanup.callback(services.migrations.set_execution_waker, None)
        workers: list[CredentialExpiryWorker | ModelCatalogWorker] = [
            CredentialExpiryWorker(
                services.metadata.ai_credentials,
                enabled=services.admin_config.ai.credential_expiration_enabled,
            ),
        ]
        if state.ai_model_catalog is not None:
            workers.append(ModelCatalogWorker(state.ai_model_catalog))
        for background in workers:
            cleanup.push_async_callback(background.stop)
            await join(asyncio.create_task(background.start()))
        # Admission can be lost during the initial credential sweep. No
        # migration may enter the claim loop until all startup awaits finish.
        if not metadata.serving.live:
            raise RuntimeError("Lost ownership during startup")
        cleanup.push_async_callback(worker.stop)
        await worker.start()
        for work, name in (
            (_maintain(application, stop), "product-chat-maintenance"),
            (state.raw_console.maintain(stop), "raw-console-maintenance"),
        ):
            cleanup.push_async_callback(join, asyncio.create_task(work, name=name))
        cleanup.push_async_callback(state.report_admission.close)
        state.bulk_jobs.start()
        state.accepting = True
        yield
    finally:
        state.accepting = False
        stop.set()
        worker.stop_claiming()
        state.bulk_jobs.stop_admission()
        cleanup.push_async_callback(asyncio.to_thread, state.bulk_jobs.close)
        # Cancelling a thread await does not stop its native work. Retain
        # ownership through the entire drain, including repeated cancellation.
        await join(asyncio.create_task(cleanup.aclose(), name="schemii-shutdown"))
