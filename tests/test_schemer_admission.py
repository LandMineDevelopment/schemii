"""Short, synthetic controls for the report admission boundary."""

import asyncio
import threading
from types import SimpleNamespace as NS

import anyio
import httpx2
import pytest

from schemii.main import create_app
from schemii.schemer.admission import (
    ReportAdmission,
    ReportAdmissionMiddleware,
    release_source,
)
from schemii.schemer.service import reserve_read


def test_burst_is_bounded_before_authentication_and_controls_still_work():
    app = create_app()
    unblock = threading.Event()
    calls = []

    def resolve(token):
        if token == "control":
            return {"id": "viewer"}
        calls.append(token)
        assert unblock.wait(3)

    app.state.auth = NS(
        enabled=True, resolve=resolve, capabilities=lambda _: ["schemer:access"]
    )
    gate = app.state.report_admission = ReportAdmission(
        interactive=2, wait_seconds=0.05
    )
    base = "/api/v1/schemer/"
    paths = [
        "plan",
        "query",
        "query/stream",
        "dashboards",
        "dashboards/d/context",
        "dashboards/d/parameter-values",
        "dashboards/d/executions",
        "dashboards/d/executions/stream",
        "dashboards/d/tiles/t/plan",
        "dashboards/d/tiles/t/executions",
        "dashboards/d/tiles/t/executions/stream",
    ]

    async def scenario():
        async with httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=app),
            base_url="https://localhost",
            headers={"Origin": "https://localhost"},
        ) as client:
            blockers = [
                asyncio.create_task(client.get(base + "dashboards/d/context"))
                for _ in range(2)
            ]
            try:
                with anyio.fail_after(2):
                    while len(calls) < 2:
                        await asyncio.sleep(0.001)
                    burst = await asyncio.gather(
                        *[client.post(base + paths[i % len(paths)]) for i in range(98)]
                    )
                    assert len(calls) == 2
                    for response in burst:
                        assert response.status_code == 503
                        assert response.headers["Retry-After"] == "1"
                        error = response.json()["error"]
                        assert (
                            error["retryable"]
                            and error["code"] == "report_capacity_exceeded"
                        )
                        assert error["requestId"] == response.headers["X-Request-ID"]
                    headers = {"Cookie": "schemii_session=control"}
                    assert (await client.get("/api/v1/readiness")).status_code == 200
                    cancel = await client.delete(
                        "/api/v1/common/query-executions/missing", headers=headers
                    )
                    assert cancel.status_code == 404  # Authenticated owner lookup ran.
                    export = await client.post(base + "query/export", headers=headers)
                    assert (
                        export.status_code == 403
                    )  # Independent lane, still no author rights.
            finally:
                unblock.set()
                assert [r.status_code for r in await asyncio.gather(*blockers)] == [
                    401,
                    401,
                ]
            assert (
                gate.interactive.value == 2
                and gate.interactive.statistics().tasks_waiting == 0
            )
            assert gate.exports.value == 2

    asyncio.run(scenario())


def test_fifo_handoff_skips_cancelled_waiter_and_releases_before_delivery():
    async def scenario():
        gate = ReportAdmission(interactive=1)
        order = []
        release = asyncio.Event()
        delivered = asyncio.Event()

        async def endpoint(scope, receive, send):
            order.append(scope["index"])
            if scope["index"] == 0:
                await release.wait()
                release_source()
                await delivered.wait()

        middleware = ReportAdmissionMiddleware(endpoint)
        scope = dict(
            type="http",
            method="POST",
            path="/api/v1/schemer/query",
            app=NS(state=NS(report_admission=gate)),
        )
        tasks = [
            asyncio.create_task(middleware(dict(scope, index=i), None, None))
            for i in range(3)
        ]
        with anyio.fail_after(1):
            await asyncio.sleep(0)
            assert gate.interactive.statistics().tasks_waiting == 2
            tasks[1].cancel()
            with pytest.raises(asyncio.CancelledError):
                await tasks[1]
            tasks.append(
                asyncio.create_task(middleware(dict(scope, index=3), None, None))
            )
            release.set()
            await asyncio.gather(*tasks[2:])
            assert order == [0, 2, 3]
            delivered.set()
            await tasks[0]
            assert gate.interactive.value == 1

    asyncio.run(scenario())


def test_shutdown_joins_late_reservation_and_surfaces_cleanup_failure():
    async def scenario():
        gate = ReportAdmission(exports=1)
        entered, unblock = threading.Event(), threading.Event()
        cancelled = []

        def reserve(*args, **options):
            entered.set()
            assert unblock.wait(2)
            return NS(id="late")

        def cancel(owner, workspace, receipt):
            cancelled.append(receipt)
            raise RuntimeError("cleanup failed")

        async def endpoint(scope, receive, send):
            await reserve_read(
                NS(reserve_read_target=reserve, cancel=cancel),
                "viewer",
                NS(connection_id="c", database="d", namespace="n"),
                ["select 1"],
            )

        middleware = ReportAdmissionMiddleware(endpoint)
        scope = dict(
            type="http",
            method="POST",
            path="/api/v1/schemer/dashboards/d/tiles/t/export",
            app=NS(state=NS(report_admission=gate)),
        )
        with anyio.fail_after(2):
            request = asyncio.create_task(middleware(scope, None, None))
            while not entered.is_set():
                await asyncio.sleep(0.001)
            shutdown = asyncio.create_task(gate.close())
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            request.cancel()
            assert gate.exports.value == 0 and not shutdown.done()
            unblock.set()
            with pytest.raises(RuntimeError, match="cleanup failed"):
                await request
            await shutdown
            assert cancelled == ["late"] and gate.exports.value == 1
            assert not await gate.acquire(gate.interactive)

    asyncio.run(scenario())
