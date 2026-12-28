"""Owner-scoped assistant conversations, proposals, and transient query results."""
from typing import Literal

from fastapi import APIRouter, BackgroundTasks, Depends, Query, Request
from schemii.common.api.errors import ApiProblem
from schemii.common.ai.limits import limit_notice, record_ai_limit
from schemii.common.ai.targets import assistant_session
from schemii.common.auth.service import COOKIE
from schemii.common.auth.sessions import WriteSession
from schemii.common.connections.file_http import SnapshotRequestBudget
from schemii.common.metadata.models import Principal, get_current_principal
from schemii.schemii.workspaces.store import WorkspaceNotFoundError
from .models import (
    SchemiiBatchApproval,
    SchemiiActivityPage,
    SchemiiProgress,
    SchemiiAiOperation,
    SchemiiAiOperationListResponse,
    SchemiiAiPreferencesResult,
    SchemiiAiPreferencesUpdate,
    SchemiiChat,
    SchemiiChatCreate,
    SchemiiChatListResponse,
    SchemiiChatPolicy,
    SchemiiChatPolicyUpdate,
    SchemiiChatUpdate,
    SchemiiMessageCreate,
    SchemiiMessageListResponse,
    SchemiiTransientResponseList,
    SchemiiProposal,
    SchemiiProposalExecutionCreate,
    SchemiiProposalListResponse,
    SchemiiQueryResult,
    SchemiiAiSettings,
    SchemiiAiSettingsUpdate,
    SchemiiTurn,
)
from .repository import AiCapacityError, AiConflictError, AiNotFoundError
from .action_policy import historical_operation
from .service import AiService, AiServiceError


async def _login(request: Request, principal: Principal = Depends(get_current_principal)):
    session = None
    if principal.authentication_source == "session":
        session = WriteSession(request.app.state.auth, request.cookies.get(COOKIE))
    marker = assistant_session.set(session)
    try:
        yield
    finally:
        assistant_session.reset(marker)


def _run(session, service, owner, chat_id, admission):
    marker = assistant_session.set(session)
    try:
        service.run_turn(owner, chat_id, admission)
    finally:
        assistant_session.reset(marker)


router = APIRouter(tags=["schemii-assistant"], dependencies=[Depends(_login)])
def _service(request: Request) -> AiService: return request.app.state.ai_service
def _resume(service, owner, chat_id, tasks):
    try:
        turn = service.ready_continuation(owner, chat_id)
    except AiCapacityError as error:
        record_ai_limit(getattr(getattr(service.services, "metadata", None), "limit_events", None), error, service.policy, owner, "schemii_ai")
        service.repository.add_event(owner, chat_id, "error", {"turnId": error.turn_id, "code": "ai_capacity_reached",
            "message": "Actions are resolved, but assistant capacity is full. Use Continue to resume; completed actions will not be repeated."})
        return
    if turn is not None:
        tasks.add_task(_run, assistant_session.get(), service, owner, chat_id, turn.admission)

@router.post("/ai/chats/{chat_id}/continue")
def continue_turn(chat_id: str, tasks: BackgroundTasks, request: Request, principal: Principal = Depends(get_current_principal)):
    turn = _call(_service(request).ready_continuation, principal.user_id, chat_id)
    if turn is not None:
        tasks.add_task(_run, assistant_session.get(), _service(request), principal.user_id, chat_id, turn.admission)
    return {"resumed": turn is not None}
def _call(function, *args, **kwargs):
    try: return function(*args, **kwargs)
    except WorkspaceNotFoundError as error:
        raise ApiProblem(404, "workspace_not_found", "Schemii workspace was not found") from error
    except AiNotFoundError as error: raise ApiProblem(404, "ai_not_found", str(error)) from error
    except AiCapacityError as error: raise ApiProblem(429, "ai_capacity_reached", str(error), retryable=True, limit_event=limit_notice(error, None)) from error
    except AiConflictError as error: raise ApiProblem(409, "ai_conflict", str(error)) from error
    except AiServiceError as error:
        policy = getattr(getattr(function, "__self__", None), "policy", None)
        notice = None if getattr(error, "_ai_limit_recorded", False) else limit_notice(error, policy, "schemii_ai")
        raise ApiProblem(error.status, error.code, str(error), details=error.details, limit_event=notice) from error

@router.get("/ai/settings", response_model=SchemiiAiSettings)
def settings(request: Request, principal: Principal = Depends(get_current_principal)): return _call(_service(request).repository.settings, principal.user_id)
@router.put("/ai/settings", response_model=SchemiiAiSettings)
def update_settings(body: SchemiiAiSettingsUpdate, request: Request, principal: Principal = Depends(get_current_principal)): return _call(_service(request).update_settings, principal.user_id, body)
@router.put("/ai/chats/{chat_id}/preferences", response_model=SchemiiAiPreferencesResult)
def save_preferences(chat_id: str, body: SchemiiAiPreferencesUpdate, tasks: BackgroundTasks, request: Request, principal: Principal = Depends(get_current_principal)):
    result = _call(_service(request).save_preferences, principal.user_id, chat_id, body)
    _resume(_service(request), principal.user_id, chat_id, tasks)
    return result
@router.get("/ai/chats", response_model=SchemiiChatListResponse)
def chats(request: Request, workspace_id: str | None = Query(None, alias="workspaceId"), principal: Principal = Depends(get_current_principal)): return SchemiiChatListResponse(chats=_call(_service(request).repository.list_chats, principal.user_id, workspace_id))
@router.post("/workspaces/{workspace_id}/ai/chats", response_model=SchemiiChat, status_code=201)
def create_chat(workspace_id: str, body: SchemiiChatCreate, request: Request, principal: Principal = Depends(get_current_principal)): return _call(_service(request).create_chat, principal.user_id, workspace_id, body)
@router.get("/ai/chats/{chat_id}", response_model=SchemiiChat)
def chat(chat_id: str, request: Request, principal: Principal = Depends(get_current_principal)): return _call(_service(request).repository.get_chat, principal.user_id, chat_id)
@router.get("/ai/chats/{chat_id}/stream")
def stream(chat_id: str, request: Request, principal: Principal = Depends(get_current_principal)):
    return _call(_service(request).stream, principal.user_id, chat_id)
@router.patch("/ai/chats/{chat_id}", response_model=SchemiiChat)
def update_chat(chat_id: str, body: SchemiiChatUpdate, request: Request, principal: Principal = Depends(get_current_principal)): return _call(_service(request).repository.update_chat, principal.user_id, chat_id, body.expected_revision, body.title)
@router.delete("/ai/chats/{chat_id}", response_model=SchemiiChat)
def delete_chat(chat_id: str, request: Request, principal: Principal = Depends(get_current_principal)): return _call(_service(request).delete_chat, principal.user_id, chat_id)
@router.get("/ai/chats/{chat_id}/messages", response_model=SchemiiMessageListResponse)
def messages(chat_id: str, request: Request, principal: Principal = Depends(get_current_principal)):
    return SchemiiMessageListResponse(messages=_call(_service(request).messages, principal.user_id, chat_id))
@router.post("/ai/chats/{chat_id}/messages", response_model=SchemiiTurn, status_code=202)
def send(chat_id: str, body: SchemiiMessageCreate, tasks: BackgroundTasks, request: Request, principal: Principal = Depends(get_current_principal)):
    turn, _ = _call(_service(request).send, principal.user_id, chat_id, body); tasks.add_task(_run, assistant_session.get(), _service(request), principal.user_id, chat_id, turn.admission); return turn
@router.get("/ai/chats/{chat_id}/transient-responses", response_model=SchemiiTransientResponseList)
def transient_responses(chat_id: str, request: Request, principal: Principal = Depends(get_current_principal)):
    return SchemiiTransientResponseList(responses=_call(_service(request).transient_responses, principal.user_id, chat_id))
@router.post("/ai/chats/{chat_id}/turns/{turn_id}/cancel", response_model=SchemiiTurn)
def cancel_turn(chat_id: str, turn_id: str, request: Request, principal: Principal = Depends(get_current_principal)):
    return _call(_service(request).cancel_turn, principal.user_id, chat_id, turn_id)
@router.get("/ai/chats/{chat_id}/activity", response_model=SchemiiProgress | SchemiiActivityPage, response_model_exclude_none=True)
def activity(
    chat_id: str, request: Request, after: int = Query(0, ge=0),
    view: Literal["events", "progress", "snapshot"] = "events",
    revision: int | None = Query(None, ge=1),
    stream_id: str | None = Query(None, alias="streamId", max_length=64),
    executing_id: str | None = Query(None, alias="executingProposalId", pattern=r"^prop_[0-9a-f]{32}$"),
    offset: int = Query(0, ge=0), principal: Principal = Depends(get_current_principal),
):
    if view != "events":
        return _call(_service(request).progress, principal.user_id, chat_id, after,
                     revision, view == "snapshot", stream_id, offset, executing_id)
    events = _call(_service(request).repository.activity, principal.user_id, chat_id, after); return SchemiiActivityPage(events=events, next_sequence=events[-1].sequence if events else after)
@router.get("/ai/chats/{chat_id}/policy", response_model=SchemiiChatPolicy)
def policy(chat_id: str, request: Request, principal: Principal = Depends(get_current_principal)):
    value = _call(_service(request).repository.get_chat, principal.user_id, chat_id); return SchemiiChatPolicy(revision=value.revision, capabilities=value.capabilities)
@router.put("/ai/chats/{chat_id}/policy", response_model=SchemiiChatPolicy)
def update_policy(chat_id: str, body: SchemiiChatPolicyUpdate, tasks: BackgroundTasks, request: Request, principal: Principal = Depends(get_current_principal)):
    value = _call(_service(request).update_chat_policy, principal.user_id, chat_id, body.expected_revision, body.capabilities)
    _resume(_service(request), principal.user_id, chat_id, tasks)
    return SchemiiChatPolicy(revision=value.revision, capabilities=value.capabilities)
@router.get("/ai/chats/{chat_id}/proposals", response_model=SchemiiProposalListResponse)
def proposals(chat_id: str, request: Request, principal: Principal = Depends(get_current_principal)):
    service = _service(request)
    listed = _call(service.repository.list_proposals, principal.user_id, chat_id)
    visible, _ = _call(service.visible_history, principal.user_id, chat_id, listed, ())
    return SchemiiProposalListResponse(proposals=visible)
@router.post("/ai/chats/{chat_id}/proposal-batch/executions")
def execute_batch(chat_id: str, body: SchemiiBatchApproval, tasks: BackgroundTasks, request: Request, principal: Principal = Depends(get_current_principal)):
    service = _service(request)
    with service.approval_scope(principal.user_id, chat_id, tuple(item.proposal_id for item in body.items)):
        result = _call(service.execute_batch, principal.user_id, chat_id, body)
        _resume(service, principal.user_id, chat_id, tasks)
        completed = [SchemiiAiOperation.model_validate(item) for item in result["operations"]]
        result["operations"] = _call(service.visible_operations, principal.user_id, chat_id, completed)
        return result
@router.delete("/ai/chats/{chat_id}/proposals/{proposal_id}", response_model=SchemiiProposal)
def dismiss(chat_id: str, proposal_id: str, tasks: BackgroundTasks, request: Request, principal: Principal = Depends(get_current_principal)):
    service = _service(request)
    with service.approval_scope(principal.user_id, chat_id, (proposal_id,)):
        result = _call(service.repository.dismiss_proposal, principal.user_id, chat_id, proposal_id)
        _resume(service, principal.user_id, chat_id, tasks)
        visible, _ = _call(service.visible_history, principal.user_id, chat_id, [result], ())
        return visible[0]
@router.post("/ai/chats/{chat_id}/proposals/{proposal_id}/executions", response_model=SchemiiAiOperation, status_code=201)
def execute(chat_id: str, proposal_id: str, body: SchemiiProposalExecutionCreate, budget: SnapshotRequestBudget, tasks: BackgroundTasks, request: Request, principal: Principal = Depends(get_current_principal)):
    service = _service(request)
    with service.approval_scope(principal.user_id, chat_id, (proposal_id,)):
        checks = []
        result = _call(service.execute, principal.user_id, chat_id, proposal_id, body,
                       _budget=budget, _on_target_result=lambda allowed, binding: checks.append(allowed))
        _resume(service, principal.user_id, chat_id, tasks)
        # Resuming may have waited on another approval after the action finished.
        if checks:
            return result if checks[0](delivery=True) else historical_operation(result, authorized=False)
        return historical_operation(result)


@router.get("/ai/chats/{chat_id}/operations/{operation_id}", response_model=SchemiiAiOperation)
def operation(chat_id: str, operation_id: str, request: Request, principal: Principal = Depends(get_current_principal)):
    service = _service(request)
    item = _call(service.repository.get_operation, principal.user_id, chat_id, operation_id)
    return _call(service.visible_operations, principal.user_id, chat_id, [item])[0]
@router.get("/ai/chats/{chat_id}/operations", response_model=SchemiiAiOperationListResponse)
def operations(chat_id: str, request: Request, principal: Principal = Depends(get_current_principal)):
    service = _service(request)
    listed = _call(service.repository.list_operations, principal.user_id, chat_id)
    return SchemiiAiOperationListResponse(operations=_call(service.visible_operations, principal.user_id, chat_id, listed))
@router.get("/ai/chats/{chat_id}/operations/{operation_id}/query-result", response_model=SchemiiQueryResult)
def query_result(chat_id: str, operation_id: str, request: Request, cursor: str | None = None, principal: Principal = Depends(get_current_principal)): return _call(_service(request).query_result, principal.user_id, chat_id, operation_id, cursor)
