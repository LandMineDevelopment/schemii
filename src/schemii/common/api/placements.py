"""Compose a brief control request with the real product handler on its selected owner."""

from __future__ import annotations

from contextlib import nullcontext
from urllib.parse import parse_qsl

import anyio
from fastapi import APIRouter, Depends, Request
from pydantic import Field
from starlette.responses import Response

from schemii.common.auth.service import COOKIE
from schemii.common.auth.sessions import SessionEndedError, WriteSession
from schemii.common.backends import BackendUnavailableError, TargetOperation as Op
from schemii.common.connections.directory import Directory
from schemii.common.connections.enrollment import Enrollment
from schemii.common.connections.handoff import Action, Handoffs, Intent, Pinned, Resolve
from schemii.common.connections.policy import ConnectionTargetForbiddenError
from schemii.common.connections.store import ConnectionNotFoundError
from schemii.common.metadata.membership import MembershipLost
from schemii.common.metadata.models import Principal, get_current_principal
from schemii.common.metadata.routing import Dispatch, ReservationConflict

from .errors import ApiProblem
from .models import ApiModel
from .owner_ingress import Forward, Ingress, Peers

router = APIRouter(prefix="/common", tags=["runtime"])


class RequestIntent(ApiModel):
    purpose: str = Field(pattern=r"^[a-z][a-z0-9_.-]{0,63}$")
    resource: str = Field(pattern=r"^[a-zA-Z0-9_-]{1,128}$")
    item: str | None = Field(default=None, min_length=1, max_length=256)


def _page(request: Request, result: Pinned | Action) -> bytes:
    values = request.headers.getlist("query-page")
    if not values:
        return b""
    if len(values) != 1 or len(values[0]) > 2048 or result.method != "GET":
        raise PermissionError
    parent = result.path.rsplit("/", 2)[-2]
    if isinstance(result, Action) and result.path.endswith("/activity"):
        keys = {"after", "view", "revision", "streamId", "offset", "executingProposalId"}
    elif parent == "reads":
        keys = {"offset", "limit"}
    elif parent == "results":
        keys = {"cursor", "page_size"}
    else:
        raise PermissionError
    try:
        query = values[0].encode("ascii")
        for key, _ in parse_qsl(values[0], keep_blank_values=True, strict_parsing=True, max_num_fields=len(keys)):
            keys.remove(key)
    except (KeyError, ValueError):
        raise PermissionError from None
    return query


class OwnerRequests(Ingress):
    def __init__(
        self,
        directory: Directory,
        resolve: Resolve,
        peers: Peers,
        *,
        concurrency: int,
    ):
        self.handoffs = Handoffs(directory, resolve)
        super().__init__(
            peers,
            directory.routes,
            self.handoffs.place,
            self._receive,
            concurrency=concurrency,
        )

    def reserve_intent(
        self, actor: str, session: WriteSession, intent: Intent
    ) -> Response:
        key = self.handoffs.issue(actor, session, intent)
        if key is None:
            return Response(status_code=204)
        response = self._route(session, "reserve", key)
        if not isinstance(response, Response):
            raise ReservationConflict
        return response

    async def _receive(self, request: Request, decision: Dispatch) -> Response:
        session = WriteSession(request.app.state.auth, request.cookies.get(COOKIE))
        try:
            result = await anyio.to_thread.run_sync(
                self.handoffs.receive, session, decision, limiter=self.control
            )
        except (ConnectionTargetForbiddenError, BackendUnavailableError):
            raise MembershipLost() from None
        upload = isinstance(result, Pinned) and result.method == "PUT"
        if request.scope.get("copy_upload", False) != upload:
            raise PermissionError
        receipt = request.headers.getlist("x-schemii-copy-receipt")
        if receipt and not (
            receipt == ["required"] and isinstance(result, Pinned) and result.method == "POST"
            and result.path.endswith("/copy/download")
        ):
            raise PermissionError
        if isinstance(result, Pinned):
            return Forward(result.path, result.method, _page(request, result), nullcontext())
        if isinstance(result, Enrollment):
            request.state.enrollment = (result, decision, session)
            return Forward(result.path, "POST", b"", nullcontext())
        if result.plan.primary is Op.ASSIGN_ROLE:
            request.state.assignment = (decision, result, session)
        return Forward(
            result.path,
            result.method,
            result.query or _page(request, result),
            self.handoffs.deliver(result, decision),
        )


@router.post("/placements")
async def place(
    body: RequestIntent,
    request: Request,
    principal: Principal = Depends(get_current_principal),
) -> Response:
    """No SQL, user document, native data, path or destination belongs in this request."""
    ingress = getattr(request.app.state, "owner_ingress", None)
    if not isinstance(ingress, OwnerRequests):
        raise ApiProblem(404, "route_unavailable", "Owner routing is unavailable.")
    session = WriteSession(request.app.state.auth, request.cookies.get(COOKIE))
    try:
        await ingress.verify_peer(request)
        return await anyio.to_thread.run_sync(
            ingress.reserve_intent,
            principal.user_id,
            session,
            Intent(body.purpose, body.resource, body.item),
            limiter=ingress.control,
        )
    except SessionEndedError:
        raise ApiProblem(401, "session_ended", "Sign in required.") from None
    except ConnectionTargetForbiddenError as exc:
        if exc.code == "target_operation_unsupported":
            raise ApiProblem(
                422, exc.code, "This database does not support this action."
            ) from None
        raise ApiProblem(
            403, "route_denied", "This source is not available to your account."
        ) from None
    except (ConnectionNotFoundError, PermissionError):
        raise ApiProblem(
            403, "route_denied", "This source is not available to your account."
        ) from None
    except (MembershipLost, BackendUnavailableError, ReservationConflict):
        raise ApiProblem(
            503, "owner_unavailable", "The source is unavailable. Refresh to reconnect."
        ) from None


@router.post("/verify-grant", include_in_schema=False)
def verify_assignment(
    request: Request, principal: Principal = Depends(get_current_principal)
) -> Response:
    """A positive native probe is required even for grants issued on another member."""
    receipt = getattr(request.state, "assignment", None)
    if not receipt:
        raise ApiProblem(403, "route_denied", "Select an approved source first.")
    dispatch, action, session = receipt
    sources = request.app.state.services.connections
    plan = action.plan
    actor = principal.user_id
    from schemii.common.connections.routes import discovery_errors

    with discovery_errors(for_grant=True):
        with sources.for_product("admin").use_operation(
            actor,
            plan.binding.identity.profile_id,
            Op.ASSIGN_ROLE,
            placement=plan,
        ) as target:
            target.adapter.validate_grant()
        directory = sources.directory
        with directory.routes.transaction() as cursor:
            directory.routes.local.guard(cursor, role="api")
            session.require_on_cursor(cursor, actor, pin=True)
            node, number = directory.select(
                cursor, plan, dispatch.operation, locked=True
            )
            if (node, number) != (
                dispatch.selection.ticket.owner,
                dispatch.selection.publication,
            ):
                raise MembershipLost("Source changed")
            cursor.execute(
                """
                UPDATE metadata.owner_intents SET purpose='admin.verified'
                 WHERE actor=%s AND operation=%s AND evidence=%s AND purpose='admin.grant'
                   AND dispatched_at IS NOT NULL AND expires_at>clock_timestamp()
            """,
                (actor, dispatch.operation, action.evidence()),
            )
            if cursor.rowcount != 1:
                raise MembershipLost("Verification expired")
    return Response(status_code=204)
