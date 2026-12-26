"""Dashboard conversations resolve the current grant from the initiating request."""

from fastapi import Request
from pydantic import Field

from schemii.common.ai.conversation_routes import CurrentPrincipal, ProviderSelection, conversation_router


class ChatCreate(ProviderSelection):
    dashboardId: str = Field(pattern=r"^dashboard_[0-9a-f]{32}$")


def create(body: ChatCreate, request: Request, principal: CurrentPrincipal):
    return request.app.state.schemer_ai.create(principal.user_id, body.model_dump(exclude_unset=True), request)


router = conversation_router("schemer", subject_query="dashboard_id", request_scope=True, create=create)
