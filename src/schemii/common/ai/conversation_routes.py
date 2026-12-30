"""Authenticated HTTP lifecycle for product conversations."""

from typing import Annotated, Callable, Literal

from fastapi import APIRouter, BackgroundTasks, Depends, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field

from schemii.common.metadata.models import Principal, get_current_principal
from .models import AiChatCancellation

CurrentPrincipal = Annotated[Principal, Depends(get_current_principal)]
Mode = Literal["disabled", "ask", "automatic"]


class Preferences(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reasoningEffort: Literal["default", "off", "minimal", "low", "medium", "high", "xhigh", "max"] | None = None
    modes: dict[str, Mode] = Field(default_factory=dict)
    providerId: str | None = Field(default=None, max_length=128)
    aiModelId: str | None = Field(default=None, max_length=256)


class ProviderSelection(Preferences):
    providerId: str = Field(min_length=1, max_length=128)
    aiModelId: str = Field(min_length=1, max_length=256)


class ChatPreferences(ProviderSelection):
    expectedRevision: int = Field(ge=1)


class Message(BaseModel):
    model_config = ConfigDict(extra="forbid")
    # The service enforces the configured UTF-8 byte budget.
    text: str = Field(min_length=1)
    expectedRevision: int = Field(ge=1)
    acknowledgeProviderDataPolicy: bool = False


class Approval(BaseModel):
    model_config = ConfigDict(extra="forbid")
    pendingId: str = Field(pattern=r"^approval_[0-9a-f]{32}$")
    approved: bool
    expectedRevision: int = Field(ge=1)


def conversation_router(product: str, *, subject_query: str, request_scope: bool, create: Callable,
                        cancel_handler: Callable | None = None) -> APIRouter:
    """Products own creation and decide whether subject access needs the initiating request."""
    router = APIRouter(prefix=f"/api/v1/{product}/ai", tags=[f"{product}-ai"])

    def service(request: Request):
        return getattr(request.app.state, f"{product}_ai")

    def scope(request: Request):
        return request if request_scope else None

    @router.get("/settings")
    def settings(request: Request, principal: CurrentPrincipal):
        return service(request).settings(principal.user_id)

    @router.put("/settings")
    def put_settings(body: Preferences, request: Request, principal: CurrentPrincipal):
        return service(request).settings(principal.user_id, body.model_dump(exclude_unset=True))

    @router.get("/chats")
    def chats(request: Request, principal: CurrentPrincipal,
              subject: Annotated[str | None, Query(alias=subject_query)] = None):
        return {"chats": service(request).list(principal.user_id, subject, scope(request))}

    router.add_api_route("/chats", create, methods=["POST"], status_code=201)

    @router.get("/chats/{chat_id}")
    def get(chat_id: str, request: Request, principal: CurrentPrincipal):
        return service(request).snapshot(principal.user_id, chat_id, scope(request))

    @router.post("/chats/{chat_id}/messages", status_code=202)
    def send(chat_id: str, body: Message, request: Request, background_tasks: BackgroundTasks,
             principal: CurrentPrincipal):
        conversations = service(request)
        value = conversations.send(principal.user_id, chat_id, body.model_dump(exclude_unset=True), scope(request))
        background_tasks.add_task(conversations.run, principal.user_id, chat_id, value["turnId"])
        return value

    @router.put("/chats/{chat_id}/preferences")
    def preferences(chat_id: str, body: ChatPreferences, request: Request, principal: CurrentPrincipal):
        return service(request).preferences(
            principal.user_id, chat_id, body.model_dump(exclude_unset=True), scope(request))

    @router.post("/chats/{chat_id}/approval", status_code=202)
    def approval(chat_id: str, body: Approval, request: Request, background_tasks: BackgroundTasks,
                 principal: CurrentPrincipal):
        conversations = service(request)
        value, actions, rejected = conversations.approval(
            principal.user_id, chat_id, body.model_dump(exclude_unset=True), scope(request))
        background_tasks.add_task(conversations.run, principal.user_id, chat_id, value["turnId"], actions, rejected)
        return value

    def cancel(chat_id: str, request: Request, principal: CurrentPrincipal, body: AiChatCancellation | None = None):
        return service(request).cancel(principal.user_id, chat_id, scope(request), condition=body)

    router.add_api_route("/chats/{chat_id}/cancel", cancel_handler or cancel, methods=["POST"])

    @router.delete("/chats/{chat_id}", status_code=204)
    def delete(chat_id: str, request: Request, principal: CurrentPrincipal):
        service(request).delete(principal.user_id, chat_id, scope(request))
        return Response(status_code=204)

    return router
