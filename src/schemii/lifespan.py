"""Start and retire application work only within the serving lifetime."""

import asyncio
import logging
from contextlib import AsyncExitStack, asynccontextmanager
from typing import AsyncIterator

from fastapi import FastAPI
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from schemii.common.ai.credential_lifecycle import CredentialExpiryWorker
from schemii.common.ai.model_catalog import ModelCatalogWorker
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
                response = JSONResponse({"ready": False}, status_code=503)
                return await response(scope, receive, send)
        await self.app(scope, receive, send)


async def _maintain(application: FastAPI, stop: asyncio.Event) -> None:
    state = application.state
    while not stop.is_set():
        try:
            await asyncio.wait_for(stop.wait(), timeout=60)
        except asyncio.TimeoutError:
            for job in (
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
        state.bulk_jobs.close,
    ):
        cleanup.push_async_callback(asyncio.to_thread, close)
    try:
        # Recovery is privileged serving work. Constructing services for a CLI
        # or importing the application must never interrupt another process.
        for recover, args in (
            (services.console.recover, ()),
            (state.bulk_jobs.repository.recover, ()),
            (state.ai_service.recover_interrupted, ()),
            (state.schemoo_ai.store.prune, (True,)),
            (state.schemer_ai.store.prune, (True,)),
        ):
            if not services.metadata.serving.live:
                raise RuntimeError("Lost ownership during startup")
            await join(asyncio.create_task(asyncio.to_thread(recover, *args)))

        services.migrations.set_execution_waker(worker.notify)
        cleanup.callback(services.migrations.set_execution_waker, None)
        workers = [
            worker,
            CredentialExpiryWorker(
                services.metadata.ai_credentials,
                enabled=services.admin_config.ai.credential_expiration_enabled,
            ),
        ]
        if state.ai_model_catalog is not None:
            workers.append(ModelCatalogWorker(state.ai_model_catalog))
        for background in workers:
            cleanup.push_async_callback(background.stop)
            await background.start()
        for work, name in (
            (_maintain(application, stop), "product-chat-maintenance"),
            (state.raw_console.maintain(stop), "raw-console-maintenance"),
        ):
            cleanup.push_async_callback(join, asyncio.create_task(work, name=name))
        cleanup.push_async_callback(state.report_admission.close)
        state.accepting = True
        yield
    finally:
        state.accepting = False
        stop.set()
        # Cancelling a thread await does not stop its native work. Retain
        # ownership through the entire drain, including repeated cancellation.
        await join(asyncio.create_task(cleanup.aclose(), name="schemii-shutdown"))
