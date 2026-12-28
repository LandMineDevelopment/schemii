"""Bounded, cancellable snapshot reads. Publish only fully checked bodies."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Annotated, Literal

import anyio
from fastapi import APIRouter, Depends, Path, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute
from pydantic import Field
from starlette.exceptions import HTTPException
from starlette.types import Message, Receive, Scope, Send

from schemii.common.api.errors import ApiProblem
from schemii.common.api.streams import CSV_DOWNLOAD
from schemii.common.api.models import ApiModel
from schemii.common.auth.service import COOKIE
from schemii.common.backends import TargetOperation
from schemii.common.connections.operations import TargetChangedError
from schemii.common.connections.policy import ConnectionTargetForbiddenError
from schemii.common.connections.routes import discovery_errors
from schemii.common.connections.store import ConnectionNotFoundError
from schemii.common.backends.budgets import ReadBudget, ReadCancellation
from schemii.common.backends.files import SnapshotReadError
from schemii.common.tasks import join
from schemii.common.query_executions.commands import interruptible
from schemii.schemii.workspaces.snapshot_routes import Service, WorkspaceId
from schemii.schemii.workspaces.store import WorkspaceNotFoundError

from .snapshot_reads import ReadReceipt, SnapshotReads
from .snapshot_service import SnapshotReadService
from .snapshot_values import PAGE_LIMIT, Blob, Scalar, format_csv, format_page


class _ReadRoute(APIRoute):
    """Bound even chunked JSON before validation. Never echo unknown field names."""

    def get_route_handler(self):
        handler = super().get_route_handler()
        allowed = {field.alias for field in self.dependant.query_params}

        async def validated(request: Request) -> Response:
            remaining = 64 * 1024  # Accommodates JSON escaping of the 8 KiB SQL limit.

            async def receive():
                nonlocal remaining
                message = await request.receive()
                remaining -= len(message.get("body", b""))
                if remaining < 0:
                    raise HTTPException(422)
                return message

            try:
                params = request.query_params
                if params.keys() - allowed or len(params.multi_items()) != len(params):
                    raise HTTPException(422)
                return await handler(Request(request.scope, receive))
            except (RequestValidationError, HTTPException) as error:
                if isinstance(error, HTTPException) and error.status_code not in (
                    400,
                    422,
                ):
                    raise
                principal = getattr(request.state, "principal", None)
                path = request.path_params
                if (
                    principal
                    and principal.authentication_source == "session"
                    and "read_id" in path
                ):
                    await _cleanup(
                        request.app.state.snapshot_reads,
                        request.app.state.snapshot_reads.cancel,
                        principal.user_id, path["workspace_id"], path["read_id"],
                    )
                if remaining < 0:
                    raise ApiProblem(
                        422, "snapshot_limit", "The read request is too large."
                    ) from None
                raise ApiProblem(
                    422, "snapshot_invalid", "Invalid snapshot read request."
                ) from None

        return validated


router = APIRouter(
    prefix="/snapshot-workspaces/{workspace_id}/reads",
    tags=["schemii-workspaces"],
    route_class=_ReadRoute,
)
ReadId = Annotated[str, Path(pattern=r"^[a-zA-Z0-9_-]{43}$")]
_OPERATIONS = {
    "query": TargetOperation.CONSOLE_READ,
    "explain": TargetOperation.EXPLAIN,
    "browse": TargetOperation.BROWSE_ROWS,
}


class ReserveRead(ApiModel):
    operation: Literal["query", "explain", "browse"]
    fingerprint: str = Field(strict=True, pattern="^[0-9a-f]{64}$")


class Browse(ApiModel):
    operation: Literal["browse"]
    table: str = Field(strict=True, repr=False)


class QueryRead(ApiModel):
    operation: Literal["query", "explain"]
    sql: str = Field(strict=True, repr=False)


class Receipt(ApiModel):
    read_id: str
    expires_in_seconds: int


class Page(ApiModel):
    columns: list[str] = Field(repr=False)
    rows: list[list[Scalar | Blob]] = Field(repr=False)
    offset: int
    limit: int
    total_rows: int
    has_more: bool
    possibly_incomplete: bool
    stable_key: bool


def _service(
    request: Request, workspace_id: WorkspaceId, workspaces: Service
) -> SnapshotReadService:
    def session() -> None:
        identity = request.app.state.auth.authorize_session(request.cookies.get(COOKIE))
        if identity is None or identity.user["id"] != workspaces.actor:
            raise ApiProblem(401, "snapshot_denied", "Sign in required.")
        if "schemii:access" not in identity.capabilities:
            request.app.state.snapshot_reads.retire_actor(workspaces.actor)
            raise ApiProblem(403, "snapshot_denied", "Schemii access is required.")

    return SnapshotReadService(
        workspaces,
        request.app.state.snapshot_reads,
        workspace_id,
        session,
        request.path_params.get("read_id"),
    )


Reads = Annotated[SnapshotReadService, Depends(_service)]


@contextmanager
def _errors() -> Iterator[None]:
    try:
        with discovery_errors():
            try:
                yield
            except TargetChangedError:
                raise
            except (ConnectionNotFoundError, WorkspaceNotFoundError):
                raise ApiProblem(
                    404, "workspace_not_found", "Snapshot workspace was not found."
                ) from None
            except ConnectionTargetForbiddenError:
                raise ApiProblem(
                    403, "snapshot_denied", "Snapshot access is not allowed."
                ) from None
    except ApiProblem:
        raise
    except Exception:
        # Driver, storage and serialization exceptions may contain raw input,
        # column names or values. Do not propagate their messages to the host.
        raise ApiProblem(
            503,
            "snapshot_unavailable",
            "The snapshot read is unavailable.",
            retryable=True,
        ) from None


async def _cleanup(
    reads: SnapshotReads, action: Callable[..., object], *args, **kwargs
) -> None:
    if reads.permits is None:
        action(*args, **kwargs)
        return
    # A final release can return a shared slot. Join it even on disconnect.
    await join(asyncio.create_task(asyncio.to_thread(action, *args, **kwargs)))


class _ResponseCancellation(ReadCancellation):
    """A DELETE or prune on another thread must also wake a stalled ASGI send."""

    def __init__(self, delivery: anyio.CancelScope):
        super().__init__()
        self._loop = asyncio.get_running_loop()
        self._delivery = delivery

    def cancel(self) -> None:
        try:
            super().cancel()
        finally:
            try:
                self._loop.call_soon_threadsafe(self._delivery.cancel)
            except RuntimeError:
                # A late interrupt can race an already closed request loop.
                if not self._loop.is_closed():
                    raise


class _ReadResponse(Response):
    """Keep the request's cancellation signal alive through the final ASGI send."""

    def __init__(
        self, service: SnapshotReadService, build: Callable[[ReadBudget], Response]
    ):
        super().__init__()
        self.service = service
        self.build = build
        self.over_capacity = False

    @contextmanager
    def _checked(self) -> Iterator[None]:
        with _errors():
            try:
                yield
            except SnapshotReadError as error:
                if error.code == "snapshot_busy" and self.service.operation is None:
                    # A rejected third request never acquired the shared result.
                    self.over_capacity = True
                if error.code in {
                    "snapshot_stale",
                    "snapshot_denied",
                    "snapshot_limit",
                    "snapshot_invalid",
                }:
                    # A later regrant cannot turn an observed loss into a SQL error.
                    if error.code == "snapshot_denied" and self.service.access_lost:
                        raise WorkspaceNotFoundError(
                            "Snapshot workspace was not found"
                        ) from None
                    self.service.guard()
                    if error.code == "snapshot_stale":
                        if self.service.operation is not None:
                            raise TargetChangedError() from None
                        raise ApiProblem(
                            410, "snapshot_stale", "The snapshot read has expired."
                        ) from None
                    if (
                        error.code == "snapshot_denied"
                        and self.service.rejected_statement
                    ):
                        raise ApiProblem(
                            422,
                            "snapshot_denied",
                            "Use one supported SELECT or an eligible table.",
                        ) from None
                raise

    def _work(self, budget: ReadBudget) -> Response:
        with self._checked():
            budget.check()
            response = self.build(budget)
            budget.check()
            return response

    def _confirm(self) -> None:
        with self._checked():
            self.service.confirm_publication()

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        delivery = anyio.CancelScope()
        budget = ReadBudget.start(cancel=_ResponseCancellation(delivery))
        with interruptible(budget.cancel.cancel):
            await self._deliver(scope, receive, send, delivery, budget)

    async def _deliver(self, scope: Scope, receive: Receive, send: Send,
                       delivery: anyio.CancelScope, budget: ReadBudget) -> None:
        reads = self.service.reads
        publication = self.service.publication
        started = False
        delivered = False
        worker: asyncio.Task[object]

        async def disconnect() -> None:
            try:
                while (await receive())["type"] != "http.disconnect":
                    pass
            except Exception:
                # A broken receive channel cannot confirm a live client.
                pass
            if not delivered:
                budget.cancel.cancel()
                if not self.over_capacity:
                    await _cleanup(reads, self.service.cancel)

        async def checked_send(message: Message) -> None:
            nonlocal started, worker
            # Both the transition from the formatter and sending headers can
            # wait. Recheck physical and logical ownership off the event loop.
            try:
                worker = asyncio.create_task(anyio.to_thread.run_sync(self._confirm))
                await asyncio.shield(worker)
                with _errors():
                    reads.check_publication(publication)
            except ApiProblem:
                if started:
                    # The status is committed. Abort instead of sending a
                    # stale body or attempting to write another status.
                    raise asyncio.CancelledError from None
                raise
            started = True
            await send(message)

        monitor = asyncio.create_task(disconnect())
        build = asyncio.create_task(anyio.to_thread.run_sync(self._work, budget))
        worker = build
        try:
            with _errors():
                response = await asyncio.shield(build)
                # Give any disconnect already queued by the transport a turn
                # before committing the first response frame.
                await anyio.lowlevel.checkpoint()
                budget.check()
                delivery.deadline = reads.check_publication(publication).deadline
            # A stalled transport must not retain a private body indefinitely.
            with delivery:
                await response(scope, receive, checked_send)
            if delivery.cancel_called:
                if not started:
                    with _errors():
                        reads.check_publication(publication)
                raise asyncio.CancelledError
            delivered = True
        finally:
            monitor.cancel()
            try:
                if not delivered:
                    budget.cancel.cancel()
            finally:
                # Cancelling a task waiting for a native thread does not stop the
                # thread. Join it even on a failed interrupt or repeated cancellation.
                with anyio.CancelScope(shield=True):
                    while not worker.done() or not monitor.done():
                        try:
                            await asyncio.wait((worker, monitor))
                        except asyncio.CancelledError:
                            continue
                try:
                    if not worker.cancelled():
                        worker.exception()
                    if not monitor.cancelled():
                        monitor.result()
                finally:
                    if publication.lease is not None:
                        await _cleanup(reads, reads.release, publication, sent=delivered)
                    elif not delivered and not self.over_capacity:
                        await _cleanup(reads, self.service.cancel)


def _receipt(receipt: ReadReceipt, status: int) -> Response:
    body = Receipt(
        read_id=receipt.read_id, expires_in_seconds=receipt.expires_in_seconds
    )
    return Response(
        body.model_dump_json(by_alias=True),
        status_code=status,
        media_type="application/json",
    )


@router.post("", status_code=201, response_model=Receipt)
async def reserve_read(body: ReserveRead, service: Reads) -> Response:
    def reserve(budget: ReadBudget) -> Response:
        receipt = service.reserve(_OPERATIONS[body.operation], body.fingerprint, budget)
        return _receipt(receipt, 201)

    return _ReadResponse(service, reserve)


@router.post("/{read_id}/run", response_model=Receipt)
async def run_read(
    read_id: ReadId, body: Browse | QueryRead, service: Reads
) -> Response:
    def run(budget: ReadBudget) -> Response:
        statement = body.table if isinstance(body, Browse) else body.sql
        receipt = service.execute(_OPERATIONS[body.operation], statement, budget)
        return _receipt(receipt, 200)

    return _ReadResponse(service, run)


@router.get("/{read_id}", response_model=Page)
async def read_page(
    read_id: ReadId,
    service: Reads,
    offset: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=PAGE_LIMIT),
) -> Response:
    def page(budget: ReadBudget) -> Response:
        with service.delivery(budget, export=False) as retained:
            result = format_page(
                retained.result, offset=offset, limit=limit, check=budget.check
            )
            result["possibly_incomplete"] = retained.truncated
            result["stable_key"] = retained.stable_key
            body = Page.model_validate(result)
            return Response(
                body.model_dump_json(by_alias=True), media_type="application/json"
            )

    return _ReadResponse(service, page)


@router.get(
    "/{read_id}/export.csv",
    response_class=Response,
    responses=CSV_DOWNLOAD,
)
async def export_read(read_id: ReadId, service: Reads) -> Response:
    def export(budget: ReadBudget) -> Response:
        with service.delivery(budget, export=True) as retained:
            return Response(
                format_csv(retained.result, check=budget.check),
                media_type="text/csv",
                headers={"Content-Disposition": 'attachment; filename="snapshot.csv"'},
            )

    return _ReadResponse(service, export)


@router.delete("/{read_id}", status_code=204)
def retire_read(read_id: ReadId, service: Reads) -> Response:
    with _errors():
        try:
            service.guard()
        finally:
            service.cancel()
    return Response(status_code=204)
