"""Trusted ingress handoffs. Stateless paths and durable controls bypass this layer."""

from __future__ import annotations

import asyncio
import re
from collections.abc import Awaitable, Callable
from ipaddress import ip_address
from typing import Any, Protocol
from contextlib import AbstractContextManager
from urllib.parse import quote
from uuid import UUID

import anyio
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.types import ASGIApp, Receive, Scope, Send

from schemii.common.auth.service import COOKIE
from schemii.common.auth.sessions import SessionEndedError, WriteSession
from schemii.common.errors import MetadataStorageUnavailableError
from schemii.common.metadata.routing import (
    Dispatch,
    ReservationConflict,
    Routes,
    Selection,
)
from schemii.common.tasks import join

from .errors import ApiProblem, _response
from .origins import same_origin

_CONTROL = "/_schemii/resolve"
_ACTION = re.compile(r"/api/v1/common/operations/([a-f0-9]{32})/(reserve|dispatch(?:/upload)?)")


Peers = frozenset[str] | Callable[[], Awaitable[frozenset[str]]]


class Placement(Protocol):
    def __call__(
        self, cursor: Any, actor: str, operation: UUID, *, locked: bool, session: WriteSession
    ) -> Selection: ...


class Ingress:
    """Construct only after admission, using verified private ingress addresses."""

    def __init__(
        self,
        peers: Peers,
        routes: Routes,
        place: Placement,
        dispatch: Callable[[Request, Dispatch], Awaitable[Response]],
        *,
        concurrency: int,
    ):
        if not peers or concurrency <= 0:
            raise ValueError("Expected trusted peers and positive routing capacity")
        self.peers = peers if callable(peers) else frozenset(str(ip_address(peer)) for peer in peers)
        self.routes, self.place, self.dispatch = routes, place, dispatch
        self.control = anyio.CapacityLimiter(concurrency)
        self.slots = asyncio.BoundedSemaphore(concurrency)

    async def addresses(self) -> frozenset[str]:
        return await self.peers() if callable(self.peers) else self.peers

    async def verify_peer(self, request: Request) -> None:
        if not request.client or request.client.host not in await self.addresses():
            raise ApiProblem(403, "route_denied", "Handoff denied.")

    def _route(
        self, session: WriteSession, action: str, key: UUID
    ) -> Dispatch | Response:
        def authorize(cursor: Any, operation: UUID, *, locked: bool) -> Selection:
            actor = session.actor_on_cursor(cursor, pin=locked)
            selected = self.place(
                cursor, actor, operation, locked=locked, session=session
            )
            if selected.actor != actor:
                raise PermissionError
            if locked:
                session.require_on_cursor(cursor, actor, pin=True)
            return selected

        if action == "resolve":
            owner = self.routes.resolve(key, authorize)
            return Response(
                status_code=204, headers={"X-Schemii-Owner": owner.route_id.hex}
            )
        if action == "reserve":
            reservation = self.routes.reserve(key, authorize)
            return JSONResponse({"reservation": reservation.hex}, status_code=201)
        return self.routes.consume(key, authorize)

    async def admit(self, request: Request, action: str, raw_key: str) -> Response:
        headers = request.headers
        if (
            headers.getlist("x-schemii-hop") != [action]
            or headers.getlist("x-schemii-owner")
            or (action != "resolve" and headers.getlist("x-schemii-reservation"))
            or request.method != "POST"
            or request.scope.get("query_string")
            or not re.fullmatch(r"[a-f0-9]{32}", raw_key)
            or not same_origin(headers)
        ):
            raise ApiProblem(403, "route_denied", "Handoff denied.")
        await self.verify_peer(request)
        token = request.cookies.get(COOKIE)
        if not token:
            raise SessionEndedError
        if self.slots.locked():
            raise MetadataStorageUnavailableError("Routing busy")
        session = WriteSession(request.app.state.auth, token)
        async with self.slots:
            task = anyio.to_thread.run_sync(
                self._route, session, action, UUID(raw_key), limiter=self.control
            )
            result = await join(asyncio.create_task(task))
        if isinstance(result, Response):
            return result
        local = self.routes.local
        if not local.live or local.ref != result.selection.ticket.owner:
            raise MetadataStorageUnavailableError("Lost operation owner")
        # Only the exact receiver gets a readable Request. Product admission and
        # write/outcome guards still apply before touching or committing a target.
        # Set only after the exact owner, ticket, actor and reservation pass.
        if result.selection.lane is not None:
            request.scope["schemii.retained"] = True
        response = await self.dispatch(request, result)
        if 300 <= response.status_code < 400:
            raise ApiProblem(503, "owner_unavailable", "Check the operation status.")
        return response


class Forward(Response):
    """A pre-authorized destination in this app. Do not redirect or buffer a live body."""

    def __init__(self, path: str, method: str, query: bytes, guard: AbstractContextManager):
        super().__init__()
        if not path.startswith("/api/v1/") or method not in {"POST", "GET", "PUT", "PATCH", "DELETE"}:
            raise PermissionError
        self.path, self.method, self.query, self.guard = path, method, query, guard

    async def deliver(self, app: ASGIApp, scope: Scope, receive: Receive, send: Send) -> None:
        headers = [
            (name, value)
            for name, value in scope["headers"]
            if not name.lower().startswith(b"x-schemii-")
            or (name.lower() == b"x-schemii-copy-receipt" and value == b"required")
        ]
        routed = dict(
            scope, path=self.path, raw_path=quote(self.path).encode(), method=self.method,
            query_string=self.query, headers=headers,
        )
        with self.guard:
            await app(routed, receive, send)


class OwnerIngressMiddleware:
    def __init__(self, app: ASGIApp):
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        path = scope["path"]
        match = _ACTION.fullmatch(path)
        if path != _CONTROL and not match:
            return await self.app(scope, receive, send)
        request = Request(scope, receive)
        ingress: Ingress | None = getattr(request.app.state, "owner_ingress", None)
        if not ingress:
            return await Response(status_code=404)(scope, receive, send)
        if match:
            key, action = match.groups()
            scope["copy_upload"] = action == "dispatch/upload"
            if scope["copy_upload"]:
                action = "dispatch"
        else:
            keys = request.headers.getlist("x-schemii-reservation")
            key, action = keys[0] if len(keys) == 1 else "", "resolve"
        try:
            response = await ingress.admit(request, action, key)
        except SessionEndedError:
            response = _response(
                request, ApiProblem(401, "session_ended", "Sign in required.")
            )
        except PermissionError:
            response = _response(
                request, ApiProblem(403, "route_denied", "Handoff denied.")
            )
        except ReservationConflict:
            response = _response(
                request,
                ApiProblem(409, "route_conflict", "Check the operation status."),
            )
        except MetadataStorageUnavailableError:
            response = _response(
                request,
                ApiProblem(503, "owner_unavailable", "Check the operation status."),
            )
        except ApiProblem as problem:
            response = _response(request, problem)
        if isinstance(response, Forward):
            await response.deliver(self.app, scope, receive, send)
            return
        response.headers["Cache-Control"] = "no-store"
        await response(scope, receive, send)
