"""Join local keepers and independently claimed maintenance before shutdown."""

import asyncio
from collections.abc import AsyncIterator, Callable
from contextlib import AsyncExitStack, asynccontextmanager
from functools import partial
import logging
from random import uniform
from typing import Any

from fastapi import FastAPI

from schemii.common.ai.credential_lifecycle import CredentialExpiryWorker
from schemii.common.ai.model_catalog import ModelCatalogWorker
from schemii.common.metadata.maintenance import Maintenance
from schemii.common.tasks import join
from schemii.schemii.console.receipts import maintain_receipts


async def _periodic(
    stop: asyncio.Event,
    interval: int,
    jobs: tuple[Callable[[], Any], ...],
    *,
    fleet: bool = False,
) -> None:
    while not stop.is_set():
        # Stagger independent apps. Database time determines shared due dates.
        delay = interval * uniform(0.8, 1.2) if fleet else interval
        try:
            await asyncio.wait_for(stop.wait(), timeout=delay)
            return
        except asyncio.TimeoutError:
            pass
        for job in jobs:
            if stop.is_set():
                return
            try:
                await asyncio.to_thread(job)
            except Exception:
                task = asyncio.current_task()
                logging.getLogger(__name__).warning(
                    "Background maintenance did not complete: %s",
                    task.get_name() if task else "maintenance",
                )


def _fleet(state, member, lanes, expire):
    services = state.services
    chats = state.ai_service.repository
    models = state.schemoo_ai.store
    reports = state.schemer_ai.store
    if lanes is None or not all(
        store.turns.permits for store in (chats, models, reports)
    ):
        raise RuntimeError("Fleet maintenance requires admitted assistant repositories")
    tasks = {
        "console": partial(
            maintain_receipts,
            ttl=services.admin_config.console_results.result_ttl_seconds,
        ),
        "schemii": chats.maintain,
        "schemoo": models.maintain,
        "schemer": reports.maintain,
    }
    if expire:
        tasks["credentials"] = services.metadata.ai_credentials.maintain
    scheduler = Maintenance(member, lanes.ordinary)

    def sweep():
        if member.accepting:
            scheduler.sweep(tasks)

    return sweep


@asynccontextmanager
async def maintain(application: FastAPI) -> AsyncIterator[None]:
    state = application.state
    services = state.services
    metadata = services.metadata
    member = getattr(metadata, "member", None)
    worker = state.migration_worker
    expire = services.admin_config.ai.credential_expiration_enabled
    stop = asyncio.Event()
    async with AsyncExitStack() as cleanup:
        services.migrations.set_execution_waker(worker.notify)
        cleanup.callback(services.migrations.set_execution_waker, None)
        workers: list[CredentialExpiryWorker | ModelCatalogWorker] = []
        if member is None:
            workers.append(
                CredentialExpiryWorker(metadata.ai_credentials, enabled=expire)
            )
        else:
            sweep = _fleet(state, member, metadata.lanes, expire)
        if state.ai_model_catalog is not None:
            # This process owns its own cache and refresh budget.
            workers.append(ModelCatalogWorker(state.ai_model_catalog))
        for background in workers:
            cleanup.push_async_callback(background.stop)
            await join(asyncio.create_task(background.start()))
        if not metadata.serving.live:
            raise RuntimeError("Lost ownership during startup")
        cleanup.push_async_callback(worker.stop)
        await worker.start(member=member)

        def start(name, coroutine):
            cleanup.push_async_callback(join, asyncio.create_task(coroutine, name=name))

        local = (
            services.console.prune,
            state.snapshot_reads.prune,
            state.schemoo_ai.maintain,
            state.schemer_ai.maintain,
        )
        try:
            start("owner-cleanup", _periodic(stop, 60, local))
            start("raw-console-maintenance", state.raw_console.maintain(stop))
            if member is not None:
                start("fleet-maintenance", _periodic(stop, 5, (sweep,), fleet=True))
                if state.pi_client is not None:
                    start(
                        "pi-controls",
                        _periodic(stop, 2, (state.pi_client.reap,), fleet=True),
                    )
            yield
        finally:
            worker.stop_claiming()
            stop.set()
