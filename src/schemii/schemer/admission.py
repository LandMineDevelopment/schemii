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
        self._active: set[anyio.CancelScope] = set()
        self._drained = asyncio.Event()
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
        for scope in tuple(self._active):
            scope.cancel()
        if self._active:
            await self._drained.wait()


class _Source:
    def __init__(self, admission, lane, scope):
        self.admission = admission
        self.lane = lane
        self.scope = scope
        admission._active.add(scope)
        admission._drained.clear()

    def release(self):
        if self.scope in self.admission._active:
            self.admission._active.remove(self.scope)
            self.lane.release()
            if not self.admission._active:
                self.admission._drained.set()


_source: ContextVar[_Source | None] = ContextVar("report_source", default=None)


def release_source():
    """After joining workers and closing results, relinquish only source capacity."""
    source = _source.get()
    if source is not None:
        source.release()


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
            return await report_capacity_response(Request(scope))(scope, receive, send)

        with anyio.CancelScope() as owner:
            source = _Source(admission, lane, owner)
            token = _source.set(source)
            started = False

            async def send_response(message):
                nonlocal started
                # JSON is fully materialized. NDJSON and CSV still own source
                # work after sending headers and release it in their producer.
                if message["type"] == "http.response.start":
                    content_type = Headers(raw=message["headers"]).get(
                        "content-type", ""
                    )
                    if content_type.startswith("application/json"):
                        source.release()
                await send(message)
                if message["type"] == "http.response.start":
                    started = True

            try:
                await self.app(scope, receive, send_response)
            finally:
                _source.reset(token)
                source.release()

        # Shutdown can cancel authentication or planning before call_next has
        # seen headers. Reply outside the cancelled scope, never restart a stream.
        if owner.cancel_called and not started:
            await report_capacity_response(Request(scope))(scope, receive, send)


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
