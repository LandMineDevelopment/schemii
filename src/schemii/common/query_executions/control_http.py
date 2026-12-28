"""Request controls precede report admission and outlive the final body send."""

from __future__ import annotations

import asyncio
import logging
import re
from typing import Literal
from urllib.parse import parse_qs, unquote

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, Field
from starlette.types import ASGIApp, Receive, Scope, Send

from schemii.common.api.errors import (
    ApiProblem,
    _response,
    metadata_storage_error_response,
)
from schemii.common.errors import MetadataStorageUnavailableError
from schemii.common.auth.middleware import permits_api
from schemii.common.backends.errors import ConsoleCancelledError
from schemii.common.metadata.models import Principal, get_current_principal
from schemii.common.tasks import join
from .commands import Commands
from .errors import ConsoleServiceError

router = APIRouter(prefix="/query-controls", tags=["common-query-controls"])
_ID = re.compile(r"ctl_[a-f0-9]{32}")
_RESULT = re.compile(
    r"/api/v1/(?:common/query-executions|schemii/workspaces/[\w-]+/console/executions)/[\w-]+/results/[\w-]+(?:/export\.csv)?"
)
_QUERY = re.compile(
    r"/api/v1/(?:schemii/workspaces/[\w-]+/console/(?:explain|(?:transactions/[\w-]+/)?executions)"
    r"|schemoo/models/[\w-]+/(?:executions|explain|parameter-values|domain-values)"
    r"|schemer/(?:query(?:/stream|/export)?|dashboards/[\w-]+/(?:tiles/(?!\.{1,2}/)[^/]{1,100}/)?"
    r"(?:executions(?:/stream)?|export|parameter-values)))"
)


_RAW = r"/api/v1/schemii/workspaces/[\w-]+/console/sessions/[\w-]+/"
_FILE = r"/api/v1/schemii/snapshot-workspaces/[\w-]+/reads"
_DOWNLOAD = re.compile(_RAW + r"copy/downloads/cpy_[a-f0-9]{32}")
_UPLOAD = re.compile(_RAW + r"copy/uploads/cpy_[a-f0-9]{32}")
_RAW_COMMAND = re.compile(_RAW + r"(?:executions|explain|copy/download)")
_READ = re.compile(_FILE + r"(?:/[\w-]+/run)?")
_FILE_GET = re.compile(_FILE + r"/[\w-]+(?:/export\.csv)?")


class Intent(BaseModel, extra="forbid"):
    path: str = Field(max_length=1536)
    method: Literal["POST", "GET", "PUT"]


def _allowed(method, path):
    patterns = {
        "GET": (_RESULT, _DOWNLOAD, _FILE_GET),
        "PUT": (_UPLOAD,),
        "POST": (_QUERY, _RAW_COMMAND, _READ),
    }
    return any(pattern.fullmatch(path) for pattern in patterns.get(method, ()))


def _commands(request) -> Commands:
    return request.app.state.services.console.commands


@router.post("", status_code=201)
def reserve(
    intent: Intent,
    request: Request,
    principal: Principal = Depends(get_current_principal),
):
    identity = getattr(request.state, "session_identity", None)
    # The browser supplies a URL path. Match the decoded path ASGI delivers
    # on dispatch, including authored dashboard tile names.
    try:
        path = unquote(intent.path, errors="strict")
    except UnicodeError:
        raise ApiProblem(422, "control_invalid", "Check the request path.") from None
    if (
        not path.isprintable()
        or path.count("/") != intent.path.count("/")
        or not _allowed(intent.method, path)
        or (identity and not permits_api(path, intent.method, identity.capabilities))
    ):
        raise ApiProblem(403, "control_denied", "This request cannot be reserved.")
    try:
        return {
            "id": _commands(request).reserve(
                principal.user_id, intent.method + " " + path
            )
        }
    except ConsoleServiceError as error:
        raise error.as_problem() from error


@router.get("/{key}")
@router.delete("/{key}")
def status(
    key: str, request: Request, principal: Principal = Depends(get_current_principal)
):
    """Only a state. Never disclose an execution, actor, workspace or result."""
    try:
        return {
            "state": _commands(request).status(
                principal.user_id, key, stop=request.method == "DELETE"
            )
        }
    except ConsoleServiceError as error:
        raise error.as_problem() from error


async def _form(request, receive):
    # Only the small form envelope. Never buffer file uploads or query streams.
    chunks = bytearray()
    async for chunk in request.stream():
        if len(chunks) + len(chunk) > 1024 * 1024:
            raise ApiProblem(
                413, "control_form_size", "The export request is too large."
            )
        chunks.extend(chunk)
    try:
        fields = parse_qs(chunks.decode(), max_num_fields=4, keep_blank_values=True)
    except ValueError as error:
        raise ApiProblem(
            422, "control_form_invalid", "Check the export request."
        ) from error
    first = True

    async def replay():
        nonlocal first
        if first:
            first = False
            return {"type": "http.request", "body": bytes(chunks), "more_body": False}
        return await receive()

    return fields.get("control", []), replay


async def _work(fn, *args):
    return await join(asyncio.create_task(asyncio.to_thread(fn, *args)))


class QueryControlMiddleware:
    def __init__(self, app: ASGIApp):
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        request = Request(scope, receive)
        method, path = request.method, scope["path"]
        keys = request.headers.getlist("query-control")
        download = _DOWNLOAD.fullmatch(path)
        export = download or path.endswith(("/export", "/export.csv"))
        if not keys and not export:
            return await self.app(scope, receive, send)
        try:
            if (
                method in {"POST", "GET"}
                and export
                and request.headers.get("content-type", "").startswith(
                    "application/x-www-form-urlencoded"
                )
                and (_allowed("GET", path) or _allowed("POST", path))
            ):
                form, receive = await _form(request, receive)
                keys += form
                if form and _allowed("GET", path):
                    method = "GET"
                    scope = dict(scope, method=method)
        except ApiProblem as error:
            return await _response(request, error)(scope, receive, send)
        if not keys:
            return await self.app(scope, receive, send)
        try:
            if (
                len(keys) != 1
                or not _ID.fullmatch(keys[0])
                or not _allowed(method, path)
            ):
                raise ApiProblem(422, "control_invalid", "Check the request control.")
            actor = get_current_principal(request).user_id
            claim = asyncio.create_task(asyncio.to_thread(
                _commands(request).claim, actor, keys[0], method + " " + path
            ))
            try:
                live = await join(claim)
            except asyncio.CancelledError:
                # join waited for the native write. No handler consumed its claim.
                await _work(claim.result().finish, False)
                raise
        except MetadataStorageUnavailableError as error:
            return await metadata_storage_error_response(request, error)(
                scope, receive, send
            )
        except (ConsoleServiceError, ApiProblem) as error:
            problem = (
                error.as_problem() if isinstance(error, ConsoleServiceError) else error
            )
            return await _response(request, problem)(scope, receive, send)

        started = sent = False
        code = 0

        async def deliver(message):
            nonlocal started, sent, code
            headers = message["type"] == "http.response.start"
            if headers:
                code = message["status"]
            if code < 400 and not live.accepted:
                await _work(live.check)
            await send(message)
            if headers:
                started = True
            elif message["type"] == "http.response.body" and not message.get(
                "more_body"
            ):
                sent = True

        try:
            with live.listen():
                await _work(live.check)
                await self.app(scope, receive, deliver)
                # The last body may precede a managed background execution.
                live.completed = sent and code < 400
        except ConsoleCancelledError:
            if started:
                # Never send an empty final frame after a partial CSV.
                raise asyncio.CancelledError("Query delivery interrupted") from None
            problem = (
                ApiProblem(409, "query_stopped", "Delivery stopped.")
                if live.stopped
                else ApiProblem(
                    503,
                    "control_unconfirmed",
                    "The request outcome could not be confirmed.",
                )
            )
            await _response(request, problem)(scope, receive, send)
        finally:
            try:
                await _work(live.finish)
            except Exception:
                logging.getLogger(__name__).warning(
                    "Request completion remains unconfirmed"
                )
