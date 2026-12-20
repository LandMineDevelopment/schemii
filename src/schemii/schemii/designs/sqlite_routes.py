"""Personal SQLite desired schemas, guarded through the final response frame."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterator
from contextlib import contextmanager
import json
import re
from typing import Annotated, Literal

import anyio
from fastapi import APIRouter, Depends, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute
from starlette.exceptions import HTTPException
from starlette.types import Message, Receive, Scope, Send

from schemii.common.api.errors import ApiProblem
from schemii.common.auth.service import COOKIE
from schemii.common.auth.sessions import SessionEndedError, WriteSession
from schemii.common.connections.policy import ConnectionTargetForbiddenError
from schemii.common.connections.store import ConnectionNotFoundError
from schemii.common.errors import MetadataStorageUnavailableError
from schemii.common.sqlite.http import snapshot_problem
from schemii.common.sqlite.reader import ReadBudget, SnapshotReadError
from schemii.schemii.workspaces.routes import _workspace_conflict
from schemii.schemii.workspaces.snapshot_routes import Service, WorkspaceId
from schemii.schemii.workspaces.store import (
    WorkspaceConflictError,
    WorkspaceNotFoundError,
)

from .sqlite_definitions import SQLiteDesignError
from .sqlite_document import SQLiteDesignDocument
from .sqlite_service import (
    DesignDelivery,
    SQLiteDesignService,
    SQLiteDesignUpdate,
    SQLiteDesignView,
    public_reason,
)


def _unique(pairs: list[tuple[str, object]]) -> dict[str, object]:
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("Duplicate JSON field")
    return fields


class _DesignRequest(Request):
    async def json(self):
        return json.loads((await self.body()).decode(), object_pairs_hook=_unique)


class _DesignRoute(APIRoute):
    """Bound chunked requests before parsing. Never echo arbitrary field names."""

    def get_route_handler(self):
        handler = super().get_route_handler()
        allowed = {field.alias for field in self.dependant.query_params}

        async def validated(request: Request) -> Response:
            remaining = 16 * 1024 * 1024

            async def receive() -> Message:
                nonlocal remaining
                message = await request.receive()
                remaining -= len(message.get("body", b""))
                if remaining < 0:
                    raise HTTPException(422)
                return message

            try:
                params = request.query_params
                if (
                    params.keys() - allowed
                    or len(params.multi_items()) != len(params)
                    or (
                        "expectedRevision" in params
                        and not re.fullmatch(
                            "[1-9][0-9]{0,15}", params["expectedRevision"]
                        )
                    )
                ):
                    raise HTTPException(422)
                budget = ReadBudget.start()
                request.state.sqlite_design_budget = budget
                with anyio.CancelScope(deadline=budget.deadline):
                    return await handler(_DesignRequest(request.scope, receive))
                raise SnapshotReadError("snapshot_timeout")
            except SnapshotReadError as error:
                raise snapshot_problem(error) from None
            except (RequestValidationError, HTTPException) as error:
                if isinstance(error, HTTPException) and error.status_code not in (
                    400,
                    422,
                ):
                    raise
                if remaining < 0:
                    raise snapshot_problem(
                        SnapshotReadError("snapshot_limit")
                    ) from None
                raise ApiProblem(
                    422, "validation_error", "Invalid SQLite design request."
                ) from None

        return validated


router = APIRouter(
    prefix="/snapshot-workspaces/{workspace_id}/design",
    tags=["schemii-schema-design"],
    route_class=_DesignRoute,
)


def _service(
    request: Request, workspace_id: WorkspaceId, workspaces: Service
) -> SQLiteDesignService:
    auth = request.app.state.auth
    token = request.cookies.get(COOKIE)

    def session() -> None:
        identity = auth.authorize_session(token)
        if identity is None or identity.user["id"] != workspaces.actor:
            raise ApiProblem(401, "snapshot_denied", "Sign in required.")
        if "schemii:access" not in identity.capabilities:
            raise ApiProblem(403, "snapshot_denied", "Schemii access is required.")

    return SQLiteDesignService(
        workspaces,
        workspace_id,
        session,
        request.state.sqlite_design_budget,
        writer_session=WriteSession(auth, token),
    )


Designs = Annotated[SQLiteDesignService, Depends(_service)]
Expected = Annotated[int, Query(alias="expectedRevision", ge=1, le=2**53 - 1)]


@contextmanager
def _errors() -> Iterator[None]:
    try:
        yield
    except SessionEndedError:
        raise ApiProblem(401, "snapshot_denied", "Sign in required.") from None
    except (
        ConnectionNotFoundError,
        ConnectionTargetForbiddenError,
        WorkspaceNotFoundError,
    ):
        raise ApiProblem(
            404, "workspace_not_found", "Snapshot workspace was not found."
        ) from None
    except WorkspaceConflictError as error:
        raise _workspace_conflict(error) from None
    except SnapshotReadError as error:
        raise snapshot_problem(error) from None
    except SQLiteDesignError as error:
        code = public_reason(error.code)
        if code in {
            "sqlite_unavailable",
            "snapshot_cancelled",
            "snapshot_timeout",
            "snapshot_busy",
        }:
            raise snapshot_problem(SnapshotReadError(code)) from None
        details = {}
        if type(error.ordinal) is int and error.ordinal >= 0:
            details["ordinal"] = error.ordinal
        raise ApiProblem(
            422, code, "The SQLite definition could not be validated.", details=details
        ) from None
    except (ApiProblem, MetadataStorageUnavailableError):
        raise
    except Exception:
        # Native diagnostics may contain source SQL, file paths or private identities.
        raise ApiProblem(
            503,
            "snapshot_unavailable",
            "The SQLite design is unavailable.",
            retryable=True,
        ) from None


class _DesignResponse(Response):
    """A disconnect interrupts scratch validation and any stalled transport send."""

    def __init__(
        self,
        service: SQLiteDesignService,
        build: Callable[[], DesignDelivery],
        attachment: Literal["json", "sql"] | None = None,
    ) -> None:
        super().__init__()
        self.service = service
        self.build = build
        self.attachment = attachment

    def _work(self) -> tuple[DesignDelivery, Response]:
        delivery = self.build()
        self.service.budget.check()
        headers = {}
        if self.attachment:
            headers["Content-Disposition"] = (
                f'attachment; filename="sqlite-design.{self.attachment}"'
            )
        response = Response(
            delivery.body,
            media_type="application/sql"
            if self.attachment == "sql"
            else "application/json",
            headers=headers,
        )
        return delivery, response

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        budget = self.service.budget
        delivery = anyio.CancelScope(deadline=budget.deadline)
        started = False
        worker: asyncio.Task

        async def disconnect() -> None:
            try:
                while (await receive())["type"] != "http.disconnect":
                    pass
            except Exception:
                # A failed channel cannot prove the client is still present.
                pass
            budget.cancel.cancel()
            delivery.cancel()

        async def checked_send(message: Message) -> None:
            nonlocal worker, started
            # Awaiting the worker and sending headers can both outlive a grant.
            worker = asyncio.create_task(
                anyio.to_thread.run_sync(self.service.confirm, result.expected)
            )
            await asyncio.shield(worker)
            budget.check()
            started = True
            await send(message)

        monitor = asyncio.create_task(disconnect())
        worker = asyncio.create_task(anyio.to_thread.run_sync(self._work))
        try:
            with _errors():
                try:
                    with delivery:
                        result, response = await asyncio.shield(worker)
                        await anyio.lowlevel.checkpoint()
                        budget.check()
                        await response(scope, receive, checked_send)
                    if delivery.cancel_called:
                        budget.check()
                        raise SnapshotReadError("snapshot_timeout")
                except Exception:
                    if started:
                        # Never attempt a second status or send a stale body.
                        raise asyncio.CancelledError from None
                    raise
        finally:
            monitor.cancel()
            if not worker.done() or delivery.cancel_called:
                budget.cancel.cancel()
            # Cancelling an await cannot stop or join a native SQLite worker.
            with anyio.CancelScope(shield=True):
                while not worker.done() or not monitor.done():
                    try:
                        await asyncio.wait((worker, monitor))
                    except asyncio.CancelledError:
                        continue
            if not worker.cancelled():
                worker.exception()
            if not monitor.cancelled():
                monitor.result()


@router.get("", response_model=SQLiteDesignView)
async def get_sqlite_design(service: Designs) -> Response:
    """Read the current desired schema or its initial saved catalog."""
    return _DesignResponse(service, service.get)


@router.put("", response_model=SQLiteDesignView)
async def save_sqlite_design(body: SQLiteDesignUpdate, service: Designs) -> Response:
    """Validate replacements and save against the shared workspace revision."""
    return _DesignResponse(service, lambda: service.save(body))


@router.get("/export.json", response_model=SQLiteDesignDocument)
async def export_sqlite_design_json(
    expected_revision: Expected, service: Designs
) -> Response:
    """Download the current versioned document, including protected definitions."""
    return _DesignResponse(
        service, lambda: service.export(expected_revision, sql=False), "json"
    )


@router.get(
    "/export.sql",
    response_class=Response,
    responses={200: {"content": {"application/sql": {}}}},
)
async def export_sqlite_design_sql(
    expected_revision: Expected, service: Designs
) -> Response:
    """Recreate in isolation before delivering creation SQL."""
    return _DesignResponse(
        service, lambda: service.export(expected_revision, sql=True), "sql"
    )
