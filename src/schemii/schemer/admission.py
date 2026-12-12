"""Process-local source admission before report authentication or planning."""

import asyncio
from contextvars import ContextVar
from functools import partial

import anyio
from starlette.datastructures import Headers
from starlette.requests import Request

from schemii.common.api.errors import report_capacity_response


class ReportAdmission:
    """One event loop per application. Both queues hand off permits in FIFO order."""

    def __init__(self, *, interactive=4, exports=2, wait_seconds=0.2):
        self.interactive = anyio.Semaphore(interactive, max_value=interactive)
        self.exports = anyio.Semaphore(exports, max_value=exports)
        self.wait_seconds = wait_seconds
        # A run/page and its current-authority check can overlap. Neither can
        # take the workers needed to interrupt them or the default executor.
        self.workers = anyio.CapacityLimiter(2 * (interactive + exports))
        self.cleanup = anyio.CapacityLimiter(2)
        # A response may outlive its source permit and still need metadata.
        self._active: dict[anyio.CancelScope, asyncio.Task] = {}
        self._closing = False

    async def acquire(self, lane):
        if self._closing:
            return False
        try:
            lane.acquire_nowait()
        except anyio.WouldBlock:
            if lane.statistics().tasks_waiting >= 2 * lane.max_value:
                return False
            with anyio.move_on_after(self.wait_seconds) as deadline:
                await lane.acquire()
            if deadline.cancelled_caught:
                return False
            if self._closing:
                lane.release()
                return False
        return True

    async def close(self):
        self._closing = True
        pending = []
        for scope, task in tuple(self._active.items()):
            # A terminal send may itself initiate shutdown. Never join oneself.
            scope.cancel()
            if task is not asyncio.current_task():
                pending.append(task)
        if pending:
            with anyio.CancelScope(shield=True):
                await asyncio.wait(pending)


class _Source:
    def __init__(self, admission, lane):
        self.admission = admission
        self.lane = lane
        self.rejection_timeout = None

    def release(self):
        if self.lane is not None:
            self.lane.release()
            self.lane = None


_source: ContextVar[_Source | None] = ContextVar("report_source", default=None)


def release_source():
    """After joining workers and closing results, relinquish only source capacity."""
    source = _source.get()
    if source is not None:
        source.release()


async def send_busy(scope, receive, send, timeout=1):
    # Busy responses have no delivery reservation. Give the transport at most
    # the retry interval, even for a rejected long-running CSV request.
    with anyio.fail_after(min(timeout, 1)):
        await report_capacity_response(Request(scope))(scope, receive, send)


def defer_rejection(timeout):
    """Unwind FastAPI's request, plan and stream before sending a busy response."""
    source = _source.get()
    if source is None:
        return False
    source.release()
    source.rejection_timeout = timeout
    return True


class ReportAdmissionMiddleware:
    """Wrap the entire ASGI call, including authentication and streaming cleanup."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope["method"] == "DELETE":
            return await self.app(scope, receive, send)
        path = scope["path"]
        prefix = "/api/v1/schemer/"
        if not path.startswith(prefix) or path[len(prefix) :].partition("/")[0] not in {
            "plan",
            "query",
            "dashboards",
        }:
            return await self.app(scope, receive, send)

        admission = scope["app"].state.report_admission
        lane = (
            admission.exports
            if path.rstrip("/").endswith("/export")
            else admission.interactive
        )
        if not await admission.acquire(lane):
            return await send_busy(scope, receive, send)

        owner = anyio.CancelScope()
        source = _Source(admission, lane)
        started = finished = False

        async def send_response(message):
            nonlocal started, finished
            if message["type"] == "http.response.start":
                started = True
                # JSON is materialized. NDJSON and CSV release in the producer.
                content_type = Headers(raw=message.get("headers", [])).get(
                    "content-type", ""
                )
                if content_type.startswith("application/json"):
                    source.release()
            await send(message)
            if message["type"] == "http.response.body" and not message.get("more_body"):
                finished = True

        async def dispatch():
            with owner:
                token = _source.set(source)
                try:
                    await self.app(scope, receive, send_response)
                    if source.rejection_timeout is not None:
                        await send_busy(
                            scope, receive, send_response, source.rejection_timeout
                        )
                finally:
                    source.release()
                    _source.reset(token)
                    admission._active.pop(owner, None)

        # Translate raw ASGI task cancellation to cooperative scope cancellation.
        # This lets FastAPI join synchronous handlers before returning a permit,
        # without putting a response queue between the producer and the socket.
        task = asyncio.create_task(dispatch())
        admission._active[owner] = task
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            owner.cancel()
            await join(task)
            raise

        if owner.cancel_called and not finished:
            if started:
                # Headers are committed. Abort the transport without a terminal
                # body so a partial CSV cannot look like a successful download.
                raise asyncio.CancelledError("Report interrupted by shutdown")
            await send_busy(scope, receive, send)


async def join(task):
    """A cancelled await never proves a native operation has stopped."""
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        with anyio.CancelScope(shield=True):
            while not task.done():
                try:
                    await asyncio.shield(task)
                except asyncio.CancelledError:
                    continue
            task.result()  # Surface failures, including failed cleanup.
        raise


async def run_native(function, *args, **kwargs):
    source = _source.get()
    if source is None:
        return await asyncio.to_thread(function, *args, **kwargs)
    work = anyio.to_thread.run_sync(
        partial(function, *args, **kwargs), limiter=source.admission.workers
    )
    return await join(asyncio.create_task(work))


async def run_cleanup(function, *args):
    source = _source.get()
    work = anyio.to_thread.run_sync(
        function, *args, limiter=source.admission.cleanup if source else None
    )
    return await join(asyncio.create_task(work))
