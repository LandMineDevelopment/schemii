"""Dashboard conversations resolve the current grant from the initiating request."""

from fastapi import Request, Response
from pydantic import Field

from schemii.common.ai.conversation_routes import CurrentPrincipal, ProviderSelection, conversation_router
from schemii.common.ai.models import AiChatCancellation
from .explanation import explain_displayed, stop_explanation
from .explanation_models import ExplanationRequest, ExplanationRoute, ExplanationStop


class ChatCreate(ProviderSelection):
    dashboardId: str = Field(pattern=r"^dashboard_[0-9a-f]{32}$")


def create(body: ChatCreate, request: Request, principal: CurrentPrincipal):
    return request.app.state.schemer_ai.create(
        principal.user_id, body.model_dump(exclude_unset=True), request
    )


def cancel(
    chat_id: str,
    request: Request,
    principal: CurrentPrincipal,
    body: ExplanationStop | AiChatCancellation | None = None,
):
    service = request.app.state.schemer_ai
    if isinstance(body, ExplanationStop):
        return stop_explanation(service, principal.user_id, chat_id, body)
    return service.cancel(principal.user_id, chat_id, request, condition=body)


def explain(
    chat_id: str, body: ExplanationRequest, request: Request, response: Response, principal: CurrentPrincipal
):
    """Explain only this displayed sample. Ask mode requires resubmitting it with approval."""
    response.headers["Cache-Control"] = "no-store"
    return explain_displayed(request.app.state.schemer_ai, principal.user_id, chat_id, request, body)


router = conversation_router(
    "schemer", subject_query="dashboard_id", request_scope=True, create=create, cancel_handler=cancel
)
router.add_api_route(
    "/chats/{chat_id}/explain", explain, methods=["POST"], route_class_override=ExplanationRoute
)
