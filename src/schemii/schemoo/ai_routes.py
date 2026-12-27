"""Model conversations, including creation before a model has been saved."""

from fastapi import Request
from pydantic import Field

from schemii.common.ai.conversation_routes import CurrentPrincipal, ProviderSelection, conversation_router
from schemii.common.connections.models import ConnectionId
from .api_errors import api_errors


class ChatCreate(ProviderSelection):
    modelId: str = Field(default="", pattern=r"^(?:model_[0-9a-f]{32})?$")
    sourceConnectionId: ConnectionId | None = None


def create(body: ChatCreate, request: Request, principal: CurrentPrincipal):
    with api_errors():
        return request.app.state.schemoo_ai.create(principal.user_id, body.model_dump(exclude_unset=True))


router = conversation_router("schemoo", subject_query="model_id", request_scope=False, create=create)
