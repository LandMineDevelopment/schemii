"""Durable assistant metadata. Query row values are deliberately absent."""

from __future__ import annotations

import copy
import json
import secrets
import threading
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Iterator, Protocol

from pydantic import Field

from schemii.common.admin_config import AiPolicy

from .models import (
    AiCapabilities,
    SchemiiActivityEvent,
    SchemiiAiOperation,
    SchemiiAiSettings,
    SchemiiChat,
    SchemiiMessage,
    SchemiiProgress,
    SchemiiProposal,
    SchemiiReadRun,
    SchemiiTurn,
)


class _StoredProposal(SchemiiProposal):
    # Comparison evidence lives beside the immutable action, never in the
    # public action, the approval request or the provider tool arguments.
    source_evidence: tuple[tuple[str, str, str], ...] = Field(default=(), exclude=True, repr=False)


def stored_action(action, evidence):
    # A protected request cannot become a legacy request just by losing
    # its evidence. The wrapper and comparison data are private to storage.
    return {"_request": action, "_sourceEvidence": evidence} if evidence else action


def _action_payload(action):
    if "_request" not in action and "_sourceEvidence" not in action:
        return action
    if not action.get("_sourceEvidence") or not isinstance(action.get("_request"), dict):
        raise AiConflictError("Proposal source information is incomplete")
    return action["_request"]


class AiRepositoryError(RuntimeError):
    pass


class AiNotFoundError(AiRepositoryError):
    pass


class AiConflictError(AiRepositoryError):
    pass


class AiCapacityError(AiRepositoryError):
    def __init__(
        self, message: str, *, resource: str = "ai_turn", limit_name: str = "maximum_concurrent_turns",
        configured_limit: int = 0, observed_value: int | None = None, turn_id: str | None = None,
    ) -> None:
        self.turn_id = turn_id
        self.resource = resource
        self.limit_name = limit_name
        self.configured_limit = configured_limit
        self.observed_value = observed_value
        super().__init__(message)


def _check_resume_capacity(policy: AiPolicy, turn_id: str, total: int, owner_total: int) -> None:
    if total >= policy.maximum_concurrent_turns:
        raise AiCapacityError(
            "Assistant turn capacity is currently full; retry continuing this request",
            turn_id=turn_id, configured_limit=policy.maximum_concurrent_turns, observed_value=total,
        )
    if owner_total >= policy.maximum_concurrent_turns_per_user:
        raise AiCapacityError(
            "Your assistant turn capacity is currently full; retry continuing this request",
            turn_id=turn_id, limit_name="maximum_concurrent_turns_per_user",
            configured_limit=policy.maximum_concurrent_turns_per_user, observed_value=owner_total,
        )


_ROW_VALUE_KEYS = {"rows", "records", "cells", "rowvalues", "resultrows"}


def _require_row_free_metadata(value: Any) -> None:
    """Fail closed if an operation/event attempts to retain result row values."""
    if isinstance(value, dict):
        for key, child in value.items():
            if str(key).replace("_", "").casefold() in _ROW_VALUE_KEYS:
                raise ValueError("Assistant metadata cannot contain query result rows")
            _require_row_free_metadata(child)
    elif isinstance(value, (list, tuple)):
        for child in value:
            _require_row_free_metadata(child)


class AiRepository(Protocol):
    def settings(self, owner_id: str) -> SchemiiAiSettings: ...
    def update_settings(self, owner_id: str, expected_revision: int, enabled: bool, provider_id: str | None, model_id: str | None, capabilities: AiCapabilities, reasoning_effort: str | None = None) -> SchemiiAiSettings: ...
    def save_preferences(self, owner_id: str, chat_id: str, expected_settings_revision: int, expected_chat_revision: int, provider_id: str, model_id: str, capabilities: AiCapabilities, reasoning_effort: str | None = None) -> tuple[SchemiiAiSettings, SchemiiChat, bool]: ...
    def list_chats(self, owner_id: str, workspace_id: str | None = None) -> list[SchemiiChat]: ...
    def create_chat(self, owner_id: str, workspace_id: str, title: str, provider_id: str, model_id: str, capabilities: AiCapabilities, reasoning_effort: str | None = None) -> SchemiiChat: ...
    def get_chat(self, owner_id: str, chat_id: str, *, include_deleted: bool = False) -> SchemiiChat: ...
    def update_chat(self, owner_id: str, chat_id: str, expected_revision: int, title: str) -> SchemiiChat: ...
    def update_chat_policy(self, owner_id: str, chat_id: str, expected_revision: int, capabilities: AiCapabilities) -> SchemiiChat: ...
    def delete_chat(self, owner_id: str, chat_id: str) -> SchemiiChat: ...
    def set_chat_runtime(self, owner_id: str, chat_id: str, *, status: str | None = None, external_session_id: str | None = None) -> SchemiiChat: ...
    def register_turn_runtime(self, owner_id: str, chat_id: str, turn_id: str, revision: int) -> bool: ...
    def clear_chat_runtime(self, owner_id: str, chat_id: str, session_id: str) -> None: ...
    def progress(self, owner_id: str, chat_id: str, after: int, revision: int | None, snapshot: bool, history_limit: int, executing_id: str | None = None) -> SchemiiProgress: ...
    def external_session_id(self, owner_id: str, chat_id: str) -> str | None: ...
    def list_messages(self, owner_id: str, chat_id: str, limit: int) -> list[SchemiiMessage]: ...
    def create_turn(self, owner_id: str, chat_id: str, text: str, result_context_operation_id: str | None, maximum_total: int, maximum_per_owner: int, history_limit: int) -> tuple[SchemiiTurn, SchemiiMessage]: ...
    def get_turn(self, owner_id: str, chat_id: str, turn_id: str) -> SchemiiTurn: ...
    def mutation_current(self, owner_id: str, chat_id: str, turn_id: str, revision: int, *, cursor: Any | None) -> bool: ...
    def claim_turn(self, owner_id: str, chat_id: str, turn_id: str) -> SchemiiTurn | None: ...
    def pause_turn(self, owner_id: str, chat_id: str, turn_id: str) -> SchemiiTurn: ...
    def resume_turn(self, owner_id: str, chat_id: str, turn_id: str) -> SchemiiTurn | None: ...
    def save_continuation(self, owner_id: str, chat_id: str, turn_id: str, state: dict[str, Any]) -> None: ...
    def continuation(self, owner_id: str, chat_id: str, turn_id: str) -> dict[str, Any] | None: ...
    def create_read_run(self, owner_id: str, chat_id: str, turn_id: str, operation_id: str, sql: str, label: str, execution_id: str, result_id: str, row_count: int | None, has_more: bool, rerun_of: str | None = None) -> SchemiiReadRun: ...
    def list_read_runs(self, owner_id: str, chat_id: str, limit: int = 50) -> list[SchemiiReadRun]: ...
    def get_read_run(self, owner_id: str, chat_id: str, run_id: str) -> SchemiiReadRun: ...
    def finish_turn(self, owner_id: str, chat_id: str, turn_id: str, text: str, *, rerun: bool = False, history_limit: int = 200) -> SchemiiTurn: ...
    def fail_turn(self, owner_id: str, chat_id: str, turn_id: str, code: str, message: str) -> SchemiiTurn: ...
    def cancel_turn(self, owner_id: str, chat_id: str, turn_id: str) -> tuple[SchemiiTurn, str | None]: ...
    def add_event(self, owner_id: str, chat_id: str, kind: str, payload: dict[str, Any]) -> SchemiiActivityEvent: ...
    def activity(self, owner_id: str, chat_id: str, after: int, limit: int = 200) -> list[SchemiiActivityEvent]: ...
    def create_proposal(self, owner_id: str, chat_id: str, turn_id: str, capability: str, action_type: str, summary: str, action: dict[str, Any], digest: str, workspace_revision: int, design_revision: int, destructive: bool, expires_at: datetime, chat_revision: int | None = None, *, source_evidence=()) -> SchemiiProposal: ...
    def list_proposals(self, owner_id: str, chat_id: str, *, persist_expiry: bool = True) -> list[SchemiiProposal]: ...
    def proposals_by_id(self, owner_id: str, chat_id: str, ids: set[str]) -> list[SchemiiProposal]: ...
    def get_proposal(self, owner_id: str, chat_id: str, proposal_id: str) -> SchemiiProposal: ...
    def proposal_action(self, owner_id: str, chat_id: str, proposal_id: str) -> dict[str, Any]: ...
    def claim_proposal(self, owner_id: str, chat_id: str, proposal_id: str, revision: int, digest: str, now: datetime) -> tuple[SchemiiProposal, dict[str, Any]]: ...
    def dismiss_proposal(self, owner_id: str, chat_id: str, proposal_id: str) -> SchemiiProposal: ...
    def create_operation(self, owner_id: str, chat_id: str, proposal_id: str, kind: str) -> SchemiiAiOperation: ...
    def begin_operation(self, owner_id: str, chat_id: str, proposal_id: str, proposal_revision: int, digest: str, chat_revision: int, capability: str, now: datetime, *, required_actions=None) -> tuple[SchemiiAiOperation, SchemiiProposal, dict[str, Any]]: ...
    def finish_operation(self, owner_id: str, chat_id: str, operation_id: str, *, status: str, resource_kind: str | None = None, resource_id: str | None = None, result_summary: dict[str, Any] | None = None, error_code: str | None = None, error_message: str | None = None) -> SchemiiAiOperation: ...
    def get_operation(self, owner_id: str, chat_id: str, operation_id: str) -> SchemiiAiOperation: ...
    def list_operations(self, owner_id: str, chat_id: str) -> list[SchemiiAiOperation]: ...
    def operation_action(self, owner_id: str, chat_id: str, operation_id: str) -> tuple[SchemiiAiOperation, dict[str, Any]]: ...
    def recover_interrupted(self) -> list[tuple[str, str, str]]: ...


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _proposal_at(proposal: SchemiiProposal, observed_at: datetime) -> SchemiiProposal:
    # A snapshot reports the same revision as the eventual expiry transition
    # without competing with an approval or another reader for the row.
    if proposal.status == "pending" and proposal.expires_at <= observed_at:
        return proposal.model_copy(update={"status": "expired", "revision": proposal.revision + 1})
    return proposal


def _progress(status, changed_chat, turn_id, turn_status, error_message, events, after):
    # The UI tracks the latest turn. Older activity is still available via
    # the paginated activity API, but must never replace the current Stop target.
    return SchemiiProgress(
        status=status, chat=changed_chat, turn_id=turn_id, turn_status=turn_status,
        error_message=error_message if turn_status == "failed" else None,
        next_sequence=events[-1].sequence if events else after,
        events=[event for event in events if turn_id and event.payload.get("turnId") == turn_id],
    )


def _include_timeline(page, snapshot, messages, proposals, operations, still_executing):
    # A timed-out approval can keep running. Only reuse the timeline while
    # the same action is executing on the same turn, with no new activity.
    if page.status == "waiting_approval" and page.chat is None and not page.events and still_executing():
        page.approval_in_flight = True
        return page
    full = snapshot or page.status != "working" or page.chat is not None
    if full or any(event.payload.get("stage") in {"query", "analysis", "action"}
                   for event in page.events):
        page.proposals = proposals()
        page.operations = operations()
    if full:
        page.messages = messages()
    return page


class InMemoryAiRepository:
    """Deterministic adapter used by unit tests and storage-free deployments."""

    def __init__(self, policy: AiPolicy | None = None) -> None:
        self._lock = threading.RLock()
        self._policy = policy or AiPolicy()
        self._settings: dict[str, SchemiiAiSettings] = {}
        self._chats: dict[str, tuple[str, SchemiiChat, str | None]] = {}
        self._messages: dict[str, list[SchemiiMessage]] = {}
        self._turns: dict[str, tuple[str, SchemiiTurn]] = {}
        self._events: dict[str, list[SchemiiActivityEvent]] = {}
        self._proposals: dict[str, tuple[str, SchemiiProposal, dict[str, Any]]] = {}
        self._operations: dict[str, tuple[str, SchemiiAiOperation]] = {}
        self._continuations: dict[str, dict[str, Any]] = {}
        self._read_runs: dict[str, SchemiiReadRun] = {}

    def settings(self, owner_id: str) -> SchemiiAiSettings:
        with self._lock:
            return self._settings.get(owner_id, SchemiiAiSettings(revision=1, enabled=True)).model_copy(deep=True)

    def update_settings(self, owner_id, expected_revision, enabled, provider_id, model_id, capabilities, reasoning_effort=None):
        with self._lock:
            current = self.settings(owner_id)
            if current.revision != expected_revision:
                raise AiConflictError("Assistant settings changed")
            saved = SchemiiAiSettings(default_reasoning_effort=reasoning_effort or current.default_reasoning_effort, revision=current.revision + 1, enabled=enabled, default_provider_id=provider_id, default_model_id=model_id, default_capabilities=capabilities)
            self._settings[owner_id] = saved
            return saved.model_copy(deep=True)

    def save_preferences(self, owner_id, chat_id, expected_settings_revision, expected_chat_revision, provider_id, model_id, capabilities, reasoning_effort=None):
        with self._lock:
            current_settings = self.settings(owner_id)
            current_chat = self.get_chat(owner_id, chat_id)
            if current_settings.revision != expected_settings_revision:
                raise AiConflictError("Assistant settings changed")
            if current_chat.revision != expected_chat_revision:
                raise AiConflictError("Chat changed")
            reasoning_effort = reasoning_effort or current_chat.reasoning_effort
            reasoning_changed = reasoning_effort != current_chat.reasoning_effort
            model_changed = current_chat.provider_id != provider_id or current_chat.model_id != model_id
            if (model_changed or reasoning_changed) and current_chat.status == "working":
                raise AiConflictError("Wait for the current response to finish before changing models or reasoning levels")
            policy_changed = current_chat.capabilities != capabilities
            if model_changed or reasoning_changed or policy_changed:
                saved_chat = self._replace_chat(
                    owner_id,
                    chat_id,
                    current_chat.model_copy(
                        update={
                            "revision": current_chat.revision + 1,
                            "capabilities": capabilities,
                            "provider_id": provider_id,
                            "model_id": model_id,
                            "reasoning_effort": reasoning_effort,
                            "updated_at": _now(),
                        }
                    ),
                )
                for proposal_id, (owner, proposal, action) in list(self._proposals.items()):
                    if policy_changed and owner == owner_id and proposal.chat_id == chat_id and proposal.status == "pending":
                        self._proposals[proposal_id] = (
                            owner,
                            proposal.model_copy(update={"revision": proposal.revision + 1, "status": "dismissed"}),
                            action,
                        )
            else:
                saved_chat = current_chat
            saved_settings = SchemiiAiSettings(
                revision=current_settings.revision + 1,
                enabled=True,
                default_provider_id=provider_id,
                default_model_id=model_id,
                default_reasoning_effort=reasoning_effort,
                default_capabilities=capabilities,
            )
            self._settings[owner_id] = saved_settings
            return saved_settings.model_copy(deep=True), saved_chat.model_copy(deep=True), False

    def list_chats(self, owner_id, workspace_id=None):
        with self._lock:
            return [chat.model_copy(deep=True) for owner, chat, _ in self._chats.values() if owner == owner_id and chat.status != "deleted" and (workspace_id is None or chat.workspace_id == workspace_id)]

    def create_chat(self, owner_id, workspace_id, title, provider_id, model_id, capabilities, reasoning_effort=None):
        now = _now(); chat = SchemiiChat(reasoning_effort=reasoning_effort or "default",id=f"chat_{secrets.token_hex(16)}", workspace_id=workspace_id, revision=1, title=title, provider_id=provider_id, model_id=model_id, capabilities=capabilities, status="idle", created_at=now, updated_at=now)
        with self._lock:
            self._cleanup_locked(now)
            count = sum(
                owner == owner_id and item.workspace_id == workspace_id
                for owner, item, _ in self._chats.values()
            )
            if count >= self._policy.maximum_chats_per_workspace:
                raise AiCapacityError(
                    "This workspace has reached the configured conversation limit. Delete an old conversation before starting another.",
                    resource="ai_chat",
                    limit_name="maximum_chats_per_workspace",
                    configured_limit=self._policy.maximum_chats_per_workspace,
                    observed_value=count,
                )
            self._chats[chat.id] = (owner_id, chat, None); self._messages[chat.id] = []; self._events[chat.id] = []
        return chat.model_copy(deep=True)

    def get_chat(self, owner_id, chat_id, *, include_deleted=False):
        with self._lock:
            value = self._chats.get(chat_id)
            if value is None or value[0] != owner_id or (value[1].status == "deleted" and not include_deleted): raise AiNotFoundError("Chat was not found")
            return value[1].model_copy(deep=True)

    def external_session_id(self, owner_id: str, chat_id: str) -> str | None:
        self.get_chat(owner_id, chat_id)
        return self._chats[chat_id][2]

    def _replace_chat(self, owner_id, chat_id, chat, external=None):
        prior = self._chats[chat_id]
        self._chats[chat_id] = (owner_id, chat, prior[2] if external is None else external)
        return chat.model_copy(deep=True)

    def update_chat(self, owner_id, chat_id, expected_revision, title):
        with self._lock:
            current = self.get_chat(owner_id, chat_id)
            if current.revision != expected_revision: raise AiConflictError("Chat changed")
            return self._replace_chat(owner_id, chat_id, current.model_copy(update={"revision": current.revision + 1, "title": title, "updated_at": _now()}))

    def update_chat_policy(self, owner_id, chat_id, expected_revision, capabilities):
        with self._lock:
            current = self.get_chat(owner_id, chat_id)
            if current.revision != expected_revision: raise AiConflictError("Chat changed")
            updated = self._replace_chat(owner_id, chat_id, current.model_copy(update={"revision": current.revision + 1, "capabilities": capabilities, "updated_at": _now()}))
            for proposal_id, (owner, proposal, action) in list(self._proposals.items()):
                if owner == owner_id and proposal.chat_id == chat_id and proposal.status == "pending":
                    self._proposals[proposal_id] = (owner, proposal.model_copy(update={"revision": proposal.revision + 1, "status": "dismissed"}), action)
            return updated

    def delete_chat(self, owner_id, chat_id):
        with self._lock:
            current = self.get_chat(owner_id, chat_id)
            deleted = current.model_copy(update={"revision": current.revision + 1, "status": "deleted", "updated_at": _now()})
            self._chats.pop(chat_id, None)
            self._messages.pop(chat_id, None)
            self._events.pop(chat_id, None)
            for turn_id, (_, turn) in list(self._turns.items()):
                if turn.chat_id == chat_id:
                    self._turns.pop(turn_id, None)
                    self._continuations.pop(turn_id, None)
            self._read_runs = {key: run for key, run in self._read_runs.items() if run.chat_id != chat_id}
            for proposal_id, (_, proposal, _) in list(self._proposals.items()):
                if proposal.chat_id == chat_id:
                    self._proposals.pop(proposal_id, None)
            for operation_id, (_, operation) in list(self._operations.items()):
                if operation.chat_id == chat_id:
                    self._operations.pop(operation_id, None)
            return deleted

    def set_chat_runtime(self, owner_id, chat_id, *, status=None, external_session_id=None):
        with self._lock:
            current = self.get_chat(owner_id, chat_id)
            updated = current.model_copy(update={"status": status or current.status, "updated_at": _now()})
            return self._replace_chat(owner_id, chat_id, updated, external_session_id)

    def register_turn_runtime(self, owner_id, chat_id, turn_id, revision):
        with self._lock:
            chat = self.get_chat(owner_id, chat_id)
            if (chat.status != "working" or chat.revision != revision
                    or self.get_turn(owner_id, chat_id, turn_id).status != "running"):
                return False
            self._replace_chat(owner_id, chat_id, chat.model_copy(update={"updated_at": _now()}), turn_id)
            return True

    def clear_chat_runtime(self, owner_id, chat_id, session_id):
        with self._lock:
            current = self.get_chat(owner_id, chat_id)
            if current.status != "working" and self._chats[chat_id][2] == session_id:
                self._chats[chat_id] = (owner_id, current, None)

    def list_messages(self, owner_id, chat_id, limit):
        self.get_chat(owner_id, chat_id)
        with self._lock: return [message.model_copy(deep=True) for message in self._messages.get(chat_id, [])[-limit:]]

    def create_turn(self, owner_id, chat_id, text, result_context_operation_id, maximum_total, maximum_per_owner, history_limit):
        with self._lock:
            chat = self.get_chat(owner_id, chat_id)
            if chat.status == "waiting_approval":
                raise AiConflictError("Approve or dismiss the pending read before sending another message")
            active = [(owner, turn) for owner, turn in self._turns.values() if turn.status in {"queued", "running"}]
            owner_active = sum(owner == owner_id for owner, _ in active)
            if len(active) >= maximum_total:
                raise AiCapacityError("Assistant turn capacity is currently full", configured_limit=maximum_total, observed_value=len(active))
            if owner_active >= maximum_per_owner:
                raise AiCapacityError("Your assistant turn capacity is currently full", limit_name="maximum_concurrent_turns_per_user", configured_limit=maximum_per_owner, observed_value=owner_active)
            if any(turn.chat_id == chat_id for _, turn in active): raise AiConflictError("This chat already has an active turn")
            now = _now(); turn = SchemiiTurn(id=f"turn_{secrets.token_hex(16)}", chat_id=chat_id, status="queued", result_context_operation_id=result_context_operation_id, created_at=now)
            sequence = self._messages[chat_id][-1].sequence + 1 if self._messages[chat_id] else 1
            message = SchemiiMessage(id=f"msg_{secrets.token_hex(16)}", chat_id=chat_id, turn_id=turn.id, sequence=sequence, role="user", text=text, created_at=now)
            self._turns[turn.id] = (owner_id, turn); self._messages[chat_id].append(message)
            self._prune_history_locked(chat_id, history_limit)
            self._replace_chat(owner_id, chat_id, chat.model_copy(update={"status": "working", "updated_at": now}))
            return turn.model_copy(deep=True), message.model_copy(deep=True)

    def get_turn(self, owner_id, chat_id, turn_id):
        self.get_chat(owner_id, chat_id)
        with self._lock:
            value = self._turns.get(turn_id)
            if value is None or value[0] != owner_id or value[1].chat_id != chat_id: raise AiNotFoundError("Turn was not found")
            return value[1].model_copy(deep=True)

    def mutation_current(self, owner_id, chat_id, turn_id, revision, *, cursor):
        with self._lock:
            try:
                return (self.get_chat(owner_id, chat_id).revision == revision
                        and self.get_turn(owner_id, chat_id, turn_id).status != "cancelled")
            except AiNotFoundError:
                return False

    def claim_turn(self, owner_id, chat_id, turn_id):
        with self._lock:
            turn = self.get_turn(owner_id, chat_id, turn_id)
            if turn.status != "queued": return None
            turn = turn.model_copy(update={"status": "running", "started_at": _now()}); self._turns[turn_id] = (owner_id, turn); return turn

    def pause_turn(self, owner_id, chat_id, turn_id):
        with self._lock:
            turn = self.get_turn(owner_id, chat_id, turn_id)
            if turn.status != "running":
                raise AiConflictError("Turn is no longer running")
            turn = turn.model_copy(update={"status": "waiting_approval"})
            self._turns[turn_id] = (owner_id, turn)
            self.set_chat_runtime(owner_id, chat_id, status="waiting_approval")
            return turn.model_copy(deep=True)

    def resume_turn(self, owner_id, chat_id, turn_id):
        with self._lock:
            turn = self.get_turn(owner_id, chat_id, turn_id)
            if turn.status != "waiting_approval":
                return None
            if any(other.chat_id == chat_id and other.id != turn_id and other.status in {"queued", "running", "waiting_approval"} for _, other in self._turns.values()):
                return None
            active = [(owner, other) for owner, other in self._turns.values() if other.status in {"queued", "running"}]
            owner_active = sum(owner == owner_id for owner, _ in active)
            _check_resume_capacity(self._policy, turn_id, len(active), owner_active)
            turn = turn.model_copy(update={"status": "queued"})
            self._turns[turn_id] = (owner_id, turn)
            self.set_chat_runtime(owner_id, chat_id, status="working")
            return turn.model_copy(deep=True)

    def save_continuation(self, owner_id, chat_id, turn_id, state):
        _require_row_free_metadata(state)
        with self._lock:
            self.get_turn(owner_id, chat_id, turn_id)
            self._continuations[turn_id] = copy.deepcopy(state)

    def continuation(self, owner_id, chat_id, turn_id):
        with self._lock:
            self.get_turn(owner_id, chat_id, turn_id)
            return copy.deepcopy(self._continuations.get(turn_id))

    def create_read_run(self, owner_id, chat_id, turn_id, operation_id, sql, label, execution_id, result_id, row_count, has_more, rerun_of=None):
        with self._lock:
            self.get_turn(owner_id, chat_id, turn_id)
            self.get_operation(owner_id, chat_id, operation_id)
            if rerun_of is not None:
                self.get_read_run(owner_id, chat_id, rerun_of)
            run = SchemiiReadRun(id=f"arr_{secrets.token_hex(16)}", chat_id=chat_id, turn_id=turn_id, operation_id=operation_id, sql=sql, label=label, execution_id=execution_id, result_id=result_id, row_count=row_count, has_more=has_more, executed_at=_now(), rerun_of=rerun_of)
            self._read_runs[run.id] = run
            return run.model_copy(deep=True)

    def list_read_runs(self, owner_id, chat_id, limit=50):
        with self._lock:
            self.get_chat(owner_id, chat_id)
            runs = sorted((run for run in self._read_runs.values() if run.chat_id == chat_id), key=lambda run: run.executed_at, reverse=True)
            return [run.model_copy(deep=True) for run in runs[:max(0, limit)]]

    def get_read_run(self, owner_id, chat_id, run_id):
        with self._lock:
            self.get_chat(owner_id, chat_id)
            run = self._read_runs.get(run_id)
            if run is None or run.chat_id != chat_id:
                raise AiNotFoundError("Read run was not found")
            return run.model_copy(deep=True)

    def finish_turn(self, owner_id, chat_id, turn_id, text, *, rerun=False, history_limit=200):
        with self._lock:
            if self.get_turn(owner_id, chat_id, turn_id).status not in {"queued", "running"}:
                raise AiConflictError("Turn is no longer active")
            turn = self.get_turn(owner_id, chat_id, turn_id).model_copy(update={"status": "succeeded", "completed_at": _now(), "result_context_rerun": rerun})
            self._turns[turn_id] = (owner_id, turn)
            sequence = (self._messages[chat_id][-1].sequence if self._messages[chat_id] else 0) + 1
            self._messages[chat_id].append(SchemiiMessage(id=f"msg_{secrets.token_hex(16)}", chat_id=chat_id, turn_id=turn_id, sequence=sequence, role="assistant", text=text, created_at=_now()))
            self._prune_history_locked(chat_id, history_limit)
            self.set_chat_runtime(owner_id, chat_id, status="idle")
            return turn.model_copy(deep=True)

    def fail_turn(self, owner_id, chat_id, turn_id, code, message):
        with self._lock:
            if self.get_turn(owner_id, chat_id, turn_id).status not in {"queued", "running"}:
                raise AiConflictError("Turn is no longer active")
            turn = self.get_turn(owner_id, chat_id, turn_id).model_copy(update={"status": "failed", "error_code": code, "error_message": message, "completed_at": _now()}); self._turns[turn_id] = (owner_id, turn); self.set_chat_runtime(owner_id, chat_id, status="failed"); return turn

    def cancel_turn(self, owner_id, chat_id, turn_id):
        with self._lock:
            turn = self.get_turn(owner_id, chat_id, turn_id)
            if turn.status not in {"queued", "running", "waiting_approval"}:
                raise AiConflictError("Turn is no longer active")
            cancelled = turn.model_copy(update={"status": "cancelled", "completed_at": _now()})
            self._turns[turn_id] = (owner_id, cancelled)
            for proposal_id, (proposal_owner, proposal, action) in list(self._proposals.items()):
                if proposal_owner == owner_id and proposal.turn_id == turn_id and proposal.status == "pending":
                    self._proposals[proposal_id] = (owner_id, proposal.model_copy(update={"status": "dismissed", "revision": proposal.revision + 1}), action)
            session_id = self._chats[chat_id][2]
            self.set_chat_runtime(owner_id, chat_id, status="idle")
            return cancelled.model_copy(deep=True), session_id

    def add_event(self, owner_id, chat_id, kind, payload):
        _require_row_free_metadata(payload)
        self.get_chat(owner_id, chat_id)
        with self._lock:
            sequence = self._events[chat_id][-1].sequence + 1 if self._events[chat_id] else 1
            event = SchemiiActivityEvent(sequence=sequence, kind=kind, payload=copy.deepcopy(payload), created_at=_now())
            self._events[chat_id].append(event)
            self._events[chat_id] = self._events[chat_id][-self._policy.activity_history_limit :]
            return event

    def activity(self, owner_id, chat_id, after, limit=200):
        self.get_chat(owner_id, chat_id)
        with self._lock: return [event.model_copy(deep=True) for event in self._events[chat_id] if event.sequence > after][:limit]

    def progress(self, owner_id, chat_id, after, revision, snapshot, history_limit, executing_id=None):
        with self._lock:
            chat = self.get_chat(owner_id, chat_id)
            turn = next((turn for owner, turn in reversed(self._turns.values())
                         if owner == owner_id and turn.chat_id == chat_id), None)
            events = [event.model_copy(deep=True) for event in self._events[chat_id][-200:]
                      if event.sequence > after]
            page = _progress(chat.status, chat if chat.revision != revision else None,
                             turn.id if turn else None, turn.status if turn else None,
                             turn.error_message if turn else None, events, after)

            def still_executing():
                entry = self._proposals.get(executing_id)
                return (entry is not None and entry[0] == owner_id and entry[1].chat_id == chat_id
                        and entry[1].turn_id == page.turn_id and entry[1].status == "executing")

            return _include_timeline(
                page, snapshot, lambda: self.list_messages(owner_id, chat_id, history_limit),
                lambda: self._list_proposals(owner_id, chat_id, persist_expiry=False),
                lambda: self.list_operations(owner_id, chat_id), still_executing,
            )

    def create_proposal(self, owner_id, chat_id, turn_id, capability, action_type, summary, action, digest, workspace_revision, design_revision, destructive, expires_at, chat_revision=None, *, source_evidence=()):
        self.get_turn(owner_id, chat_id, turn_id); now = _now(); proposal = _StoredProposal(source_evidence=source_evidence, id=f"prop_{secrets.token_hex(16)}", chat_id=chat_id, turn_id=turn_id, revision=1, capability=capability, action_type=action_type, summary=summary, details=copy.deepcopy(action), digest=digest, destructive=destructive, expected_workspace_revision=workspace_revision, expected_design_revision=design_revision, status="pending", created_at=now, expires_at=expires_at)
        with self._lock:
            chat = self.get_chat(owner_id, chat_id)
            if self.get_turn(owner_id, chat_id, turn_id).status not in {"queued", "running"}:
                raise AiConflictError("Turn is no longer active")
            if chat_revision is not None and chat.revision != chat_revision:
                raise AiConflictError("Conversation permissions changed while the proposal was being prepared")
            if not getattr(chat.capabilities, capability, False):
                raise AiConflictError("The proposal's required permission is no longer enabled")
            self._proposals[proposal.id] = (owner_id, proposal, copy.deepcopy(action))
        return proposal

    def list_proposals(self, owner_id, chat_id, *, persist_expiry=True):
        with self._lock:
            self.get_chat(owner_id, chat_id)
            return self._list_proposals(owner_id, chat_id, persist_expiry=persist_expiry)

    def _list_proposals(self, owner_id, chat_id, *, persist_expiry):
        now = _now()
        result = []
        for key, (owner, proposal, action) in self._proposals.items():
            if owner != owner_id or proposal.chat_id != chat_id:
                continue
            current = _proposal_at(proposal, now)
            if persist_expiry and current is not proposal:
                self._proposals[key] = (owner, current, action)
            result.append(current.model_copy(deep=True))
        return result

    def proposals_by_id(self, owner_id, chat_id, ids):
        with self._lock:
            self.get_chat(owner_id, chat_id)
            return [proposal.model_copy(deep=True) for key in ids if key in self._proposals
                    for owner, proposal, _ in [self._proposals[key]]
                    if owner == owner_id and proposal.chat_id == chat_id]

    def get_proposal(self, owner_id, chat_id, proposal_id):
        self.get_chat(owner_id, chat_id)
        with self._lock:
            value = self._proposals.get(proposal_id)
            if value is None or value[0] != owner_id or value[1].chat_id != chat_id: raise AiNotFoundError("Proposal was not found")
            return value[1].model_copy(deep=True)

    def proposal_action(self, owner_id, chat_id, proposal_id):
        self.get_proposal(owner_id, chat_id, proposal_id); return copy.deepcopy(self._proposals[proposal_id][2])

    def claim_proposal(self, owner_id, chat_id, proposal_id, revision, digest, now):
        with self._lock:
            proposal = self.get_proposal(owner_id, chat_id, proposal_id)
            if proposal.revision != revision or proposal.digest != digest: raise AiConflictError("Proposal changed")
            if proposal.expires_at <= now: raise AiConflictError("Proposal expired")
            if proposal.status != "pending": raise AiConflictError("Proposal is no longer pending")
            updated = proposal.model_copy(update={"revision": proposal.revision + 1, "status": "executing"}); action = self._proposals[proposal_id][2]; self._proposals[proposal_id] = (owner_id, updated, action); return updated, copy.deepcopy(action)

    def dismiss_proposal(self, owner_id, chat_id, proposal_id):
        with self._lock:
            proposal = self.get_proposal(owner_id, chat_id, proposal_id)
            if proposal.status != "pending": raise AiConflictError("Proposal is no longer pending")
            updated = proposal.model_copy(update={"revision": proposal.revision + 1, "status": "dismissed"}); self._proposals[proposal_id] = (owner_id, updated, self._proposals[proposal_id][2]); return updated

    def create_operation(self, owner_id, chat_id, proposal_id, kind):
        now = _now(); operation = SchemiiAiOperation(id=f"aop_{secrets.token_hex(16)}", chat_id=chat_id, proposal_id=proposal_id, revision=1, kind=kind, status="running", created_at=now, updated_at=now)
        with self._lock: self._operations[operation.id] = (owner_id, operation)
        return operation

    def begin_operation(self, owner_id, chat_id, proposal_id, proposal_revision, digest, chat_revision, capability, now, *, required_actions=None):
        with self._lock:
            chat = self.get_chat(owner_id, chat_id)
            if chat.revision != chat_revision:
                raise AiConflictError("Conversation permissions changed; review the proposal again")
            if not getattr(chat.capabilities, capability, False):
                raise AiConflictError(
                    f"This proposal requires the {capability.replace('_', ' ')} permission"
                )
            from .action_policy import action_modes, required_action_ids
            pending = self.get_proposal(owner_id, chat_id, proposal_id)
            pending_action = self._proposals[proposal_id][2]
            required = required_actions if required_actions is not None else required_action_ids(pending.action_type, pending_action)
            if any(action_modes(chat.capabilities).get(key, "disabled") == "disabled" for key in required):
                raise AiConflictError("A required action permission is disabled; review Assistant permissions")
            proposal, action = self.claim_proposal(
                owner_id, chat_id, proposal_id, proposal_revision, digest, now
            )
            operation = self.create_operation(
                owner_id, chat_id, proposal_id, proposal.action_type
            )
            return operation, proposal, action

    def finish_operation(self, owner_id, chat_id, operation_id, **changes):
        _require_row_free_metadata(changes.get("result_summary"))
        with self._lock:
            operation = self.get_operation(owner_id, chat_id, operation_id); updated = operation.model_copy(update={**changes, "revision": operation.revision + 1, "updated_at": _now()}); self._operations[operation_id] = (owner_id, updated)
            proposal_owner, proposal, action = self._proposals[operation.proposal_id]; proposal_status = "succeeded" if updated.status == "succeeded" else "failed"; self._proposals[proposal.id] = (proposal_owner, proposal.model_copy(update={"revision": proposal.revision + 1, "status": proposal_status}), action)
            return updated

    def get_operation(self, owner_id, chat_id, operation_id):
        self.get_chat(owner_id, chat_id)
        with self._lock:
            value = self._operations.get(operation_id)
            if value is None or value[0] != owner_id or value[1].chat_id != chat_id: raise AiNotFoundError("Operation was not found")
            return value[1].model_copy(deep=True)

    def list_operations(self, owner_id, chat_id):
        self.get_chat(owner_id, chat_id)
        with self._lock:
            operations = [
                operation.model_copy(deep=True)
                for operation_owner, operation in self._operations.values()
                if operation_owner == owner_id and operation.chat_id == chat_id
            ]
            return operations[-100:]

    def operation_action(self, owner_id, chat_id, operation_id):
        operation = self.get_operation(owner_id, chat_id, operation_id); return operation, self.proposal_action(owner_id, chat_id, operation.proposal_id)

    def recover_interrupted(self):
        with self._lock:
            now = _now()
            sessions = [
                (owner, chat.id, external)
                for owner, chat, external in self._chats.values()
                if external
            ]
            for turn_id, (owner, turn) in list(self._turns.items()):
                if turn.status in {"queued", "running"}:
                    self._turns[turn_id] = (owner, turn.model_copy(update={
                        "status": "failed",
                        "error_code": "ai_server_restarted",
                        "error_message": "The assistant server restarted before this turn completed",
                        "completed_at": now,
                    }))
            for operation_id, (owner, operation) in list(self._operations.items()):
                if operation.status != "running":
                    continue
                self._operations[operation_id] = (owner, operation.model_copy(update={
                    "revision": operation.revision + 1,
                    "status": "uncertain",
                    "error_code": "ai_server_restarted",
                    "error_message": "The server restarted while this operation was running",
                    "updated_at": now,
                }))
                proposal_owner, proposal, action = self._proposals[operation.proposal_id]
                self._proposals[proposal.id] = (
                    proposal_owner,
                    proposal.model_copy(update={"revision": proposal.revision + 1, "status": "failed"}),
                    action,
                )
            for chat_id, (owner, chat, external) in list(self._chats.items()):
                status = "failed" if chat.status == "working" else chat.status
                self._chats[chat_id] = (owner, chat.model_copy(update={"status": status, "updated_at": now}), external)
            self._cleanup_locked(now)
            return sessions

    def _cleanup_locked(self, now):
        cutoff = now - timedelta(days=self._policy.chat_retention_days)
        for chat_id, (owner, chat, _) in list(self._chats.items()):
            if chat.status != "working" and chat.updated_at < cutoff:
                self.delete_chat(owner, chat_id)

    def _prune_history_locked(self, chat_id, limit):
        messages = self._messages.get(chat_id, [])
        if len(messages) <= limit:
            return
        removed = messages[:-limit]
        self._messages[chat_id] = messages[-limit:]
        retained_turns = {message.turn_id for message in self._messages[chat_id] if message.turn_id}
        removed_turns = {message.turn_id for message in removed if message.turn_id} - retained_turns
        for turn_id in removed_turns:
            turn = self._turns.get(turn_id)
            if turn is None or turn[1].status in {"queued", "running", "waiting_approval"}:
                continue
            self._turns.pop(turn_id, None)
            self._continuations.pop(turn_id, None)
            self._read_runs = {key: run for key, run in self._read_runs.items() if run.turn_id != turn_id}
            for key, run in self._read_runs.items():
                if run.rerun_of and run.rerun_of not in self._read_runs:
                    self._read_runs[key] = run.model_copy(update={"rerun_of": None})
            proposal_ids = [proposal_id for proposal_id, (_, proposal, _) in self._proposals.items() if proposal.turn_id == turn_id]
            for proposal_id in proposal_ids:
                self._proposals.pop(proposal_id, None)
                for operation_id, (_, operation) in list(self._operations.items()):
                    if operation.proposal_id == proposal_id:
                        self._operations.pop(operation_id, None)
                        self._read_runs = {key: run for key, run in self._read_runs.items() if run.operation_id != operation_id}
        for key, run in self._read_runs.items():
            if run.rerun_of and run.rerun_of not in self._read_runs:
                self._read_runs[key] = run.model_copy(update={"rerun_of": None})


class PostgresAiRepository:
    """PostgreSQL adapter retaining authority and SQL, never query rows."""

    def __init__(self, connection_factory: Callable[[], Any], policy: AiPolicy | None = None) -> None:
        self._connection_factory = connection_factory
        self._policy = policy or AiPolicy()

    @contextmanager
    def _transaction(self) -> Iterator[Any]:
        with self._connection_factory() as connection:
            with connection.transaction(): yield connection

    @staticmethod
    def _chat(row) -> SchemiiChat:
        return SchemiiChat(reasoning_effort=row.get("reasoning_effort", "default"), id=row["id"], workspace_id=row["workspace_id"], revision=row["revision"], title=row["title"], provider_id=row["provider_id"], model_id=row["model_id"], capabilities=AiCapabilities.model_validate(row["capabilities"]), status=row["status"], created_at=row["created_at"], updated_at=row["updated_at"])

    @staticmethod
    def _turn(row) -> SchemiiTurn:
        return SchemiiTurn(id=row["id"], chat_id=row["chat_id"], status=row["status"], result_context_operation_id=row["result_context_operation_id"], result_context_rerun=row["result_context_rerun"], error_code=row["error_code"], error_message=row["error_message"], created_at=row["created_at"], started_at=row["started_at"], completed_at=row["completed_at"])

    @staticmethod
    def _message(row) -> SchemiiMessage:
        return SchemiiMessage.model_validate(row)

    @staticmethod
    def _proposal(row) -> SchemiiProposal:
        return _StoredProposal(source_evidence=row["action"].get("_sourceEvidence", ()), id=row["id"], chat_id=row["chat_id"], turn_id=row["turn_id"], revision=row["revision"], capability=row["capability"], action_type=row["action_type"], summary=row["summary"], details=_action_payload(row["action"]), digest=row["digest"], destructive=row["destructive"], expected_workspace_revision=row["expected_workspace_revision"], expected_design_revision=row["expected_design_revision"], status=row["status"], created_at=row["created_at"], expires_at=row["expires_at"])

    @staticmethod
    def _operation(row) -> SchemiiAiOperation:
        return SchemiiAiOperation(id=row["id"], chat_id=row["chat_id"], proposal_id=row["proposal_id"], revision=row["revision"], kind=row["kind"], status=row["status"], resource_kind=row["resource_kind"], resource_id=row["resource_id"], result_summary=row["result_summary"], error_code=row["error_code"], error_message=row["error_message"], created_at=row["created_at"], updated_at=row["updated_at"])

    def settings(self, owner_id):
        with self._transaction() as connection, connection.cursor() as cursor:
            cursor.execute("SELECT * FROM schemii.ai_settings WHERE owner_id = %s", (owner_id,)); row = cursor.fetchone()
            if row is None: return SchemiiAiSettings(revision=1, enabled=True)
            return SchemiiAiSettings(default_reasoning_effort=row.get("default_reasoning_effort", "default"), revision=row["revision"], enabled=row["enabled"], default_provider_id=row["default_provider_id"], default_model_id=row["default_model_id"], default_capabilities=AiCapabilities.model_validate(row["capabilities"]))

    def update_settings(self, owner_id, expected_revision, enabled, provider_id, model_id, capabilities, reasoning_effort=None):
        with self._transaction() as connection, connection.cursor() as cursor:
            cursor.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (f"ai-settings:{owner_id}",))
            cursor.execute("SELECT * FROM schemii.ai_settings WHERE owner_id=%s FOR UPDATE", (owner_id,)); row = cursor.fetchone(); current = row["revision"] if row else 1
            if current != expected_revision: raise AiConflictError("Assistant settings changed")
            reasoning_effort = reasoning_effort or (row.get("default_reasoning_effort", "default") if row else "default")
            cursor.execute("INSERT INTO schemii.ai_settings (owner_id, revision, enabled, default_provider_id, default_model_id, capabilities, default_reasoning_effort) VALUES (%s,%s,%s,%s,%s,%s::jsonb,%s) ON CONFLICT (owner_id) DO UPDATE SET revision=EXCLUDED.revision, enabled=EXCLUDED.enabled, default_provider_id=EXCLUDED.default_provider_id, default_model_id=EXCLUDED.default_model_id, default_reasoning_effort=EXCLUDED.default_reasoning_effort, capabilities=EXCLUDED.capabilities, updated_at=clock_timestamp() RETURNING *", (owner_id, current + 1, enabled, provider_id, model_id, capabilities.model_dump_json(by_alias=True), reasoning_effort)); saved = cursor.fetchone()
        return SchemiiAiSettings(default_reasoning_effort=saved.get("default_reasoning_effort", "default"), revision=saved["revision"], enabled=saved["enabled"], default_provider_id=saved["default_provider_id"], default_model_id=saved["default_model_id"], default_capabilities=AiCapabilities.model_validate(saved["capabilities"]))

    def save_preferences(self, owner_id, chat_id, expected_settings_revision, expected_chat_revision, provider_id, model_id, capabilities, reasoning_effort=None):
        with self._transaction() as connection, connection.cursor() as cursor:
            self._cleanup(cursor)
            cursor.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (f"ai-settings:{owner_id}",))
            cursor.execute("SELECT * FROM schemii.ai_settings WHERE owner_id=%s FOR UPDATE", (owner_id,))
            settings_row = cursor.fetchone()
            settings_revision = settings_row["revision"] if settings_row else 1
            if settings_revision != expected_settings_revision:
                raise AiConflictError("Assistant settings changed")
            cursor.execute("SELECT * FROM schemii.ai_chats WHERE owner_id=%s AND id=%s AND status<>'deleted' FOR UPDATE", (owner_id, chat_id))
            chat_row = cursor.fetchone()
            if chat_row is None or chat_row["revision"] != expected_chat_revision:
                raise AiConflictError("Chat changed or was deleted")
            current_chat = self._chat(chat_row)
            reasoning_effort = reasoning_effort or current_chat.reasoning_effort
            reasoning_changed = reasoning_effort != current_chat.reasoning_effort
            model_changed = current_chat.provider_id != provider_id or current_chat.model_id != model_id
            if (model_changed or reasoning_changed) and current_chat.status == "working":
                raise AiConflictError("Wait for the current response to finish before changing models or reasoning levels")
            policy_changed = current_chat.capabilities != capabilities
            if model_changed or reasoning_changed or policy_changed:
                cursor.execute(
                    "UPDATE schemii.ai_chats SET revision=revision+1,provider_id=%s,model_id=%s,reasoning_effort=%s,capabilities=%s::jsonb,updated_at=clock_timestamp() WHERE owner_id=%s AND id=%s AND revision=%s RETURNING *",
                    (provider_id, model_id, reasoning_effort, capabilities.model_dump_json(by_alias=True), owner_id, chat_id, expected_chat_revision),
                )
                saved_chat = self._chat(cursor.fetchone())
                if policy_changed:
                    cursor.execute("UPDATE schemii.ai_proposals SET revision=revision+1,status='dismissed' WHERE owner_id=%s AND chat_id=%s AND status='pending'", (owner_id, chat_id))
            else:
                saved_chat = current_chat
            cursor.execute(
                "INSERT INTO schemii.ai_settings (owner_id,revision,enabled,default_provider_id,default_model_id,capabilities,default_reasoning_effort) VALUES (%s,%s,TRUE,%s,%s,%s::jsonb,%s) ON CONFLICT (owner_id) DO UPDATE SET revision=EXCLUDED.revision,enabled=TRUE,default_provider_id=EXCLUDED.default_provider_id,default_model_id=EXCLUDED.default_model_id,default_reasoning_effort=EXCLUDED.default_reasoning_effort,capabilities=EXCLUDED.capabilities,updated_at=clock_timestamp() RETURNING *",
                (owner_id, settings_revision + 1, provider_id, model_id, capabilities.model_dump_json(by_alias=True), reasoning_effort),
            )
            saved_settings_row = cursor.fetchone()
        saved_settings = SchemiiAiSettings(
            revision=saved_settings_row["revision"],
            enabled=saved_settings_row["enabled"],
            default_provider_id=saved_settings_row["default_provider_id"],
            default_model_id=saved_settings_row["default_model_id"],
            default_reasoning_effort=saved_settings_row.get("default_reasoning_effort", "default"),
            default_capabilities=AiCapabilities.model_validate(saved_settings_row["capabilities"]),
        )
        return saved_settings, saved_chat, False

    def list_chats(self, owner_id, workspace_id=None):
        with self._transaction() as connection, connection.cursor() as cursor:
            cursor.execute("SELECT * FROM schemii.ai_chats WHERE owner_id=%s AND status<>'deleted' AND (%s::text IS NULL OR workspace_id=%s) ORDER BY updated_at DESC", (owner_id, workspace_id, workspace_id)); return [self._chat(row) for row in cursor.fetchall()]

    def create_chat(self, owner_id, workspace_id, title, provider_id, model_id, capabilities, reasoning_effort=None):
        chat_id=f"chat_{secrets.token_hex(16)}"
        with self._transaction() as connection, connection.cursor() as cursor:
            self._cleanup(cursor)
            cursor.execute(
                "SELECT count(*) AS total FROM schemii.ai_chats WHERE owner_id=%s AND workspace_id=%s AND status<>'deleted'",
                (owner_id, workspace_id),
            )
            if cursor.fetchone()["total"] >= self._policy.maximum_chats_per_workspace:
                raise AiCapacityError(
                    "This workspace has reached the configured conversation limit. Delete an old conversation before starting another.",
                    resource="ai_chat",
                    limit_name="maximum_chats_per_workspace",
                    configured_limit=self._policy.maximum_chats_per_workspace,
                    observed_value=self._policy.maximum_chats_per_workspace,
                )
            cursor.execute("INSERT INTO schemii.ai_chats (id,owner_id,workspace_id,title,provider_id,model_id,capabilities,reasoning_effort) VALUES (%s,%s,%s,%s,%s,%s,%s::jsonb,%s) RETURNING *", (chat_id,owner_id,workspace_id,title,provider_id,model_id,capabilities.model_dump_json(by_alias=True),reasoning_effort or "default")); return self._chat(cursor.fetchone())

    def get_chat(self, owner_id, chat_id, *, include_deleted=False):
        with self._transaction() as connection, connection.cursor() as cursor:
            cursor.execute("SELECT * FROM schemii.ai_chats WHERE owner_id=%s AND id=%s", (owner_id,chat_id)); row=cursor.fetchone()
            if row is None or (row["status"]=="deleted" and not include_deleted): raise AiNotFoundError("Chat was not found")
            return self._chat(row)

    def external_session_id(self, owner_id, chat_id):
        with self._transaction() as connection, connection.cursor() as cursor:
            cursor.execute("SELECT external_session_id FROM schemii.ai_chats WHERE owner_id=%s AND id=%s AND status<>'deleted'",(owner_id,chat_id)); row=cursor.fetchone()
            if row is None: raise AiNotFoundError("Chat was not found")
            return row["external_session_id"]

    def update_chat(self, owner_id, chat_id, expected_revision, title):
        with self._transaction() as connection, connection.cursor() as cursor:
            cursor.execute("UPDATE schemii.ai_chats SET revision=revision+1,title=%s,updated_at=clock_timestamp() WHERE owner_id=%s AND id=%s AND revision=%s AND status<>'deleted' RETURNING *",(title,owner_id,chat_id,expected_revision)); row=cursor.fetchone()
            if row is None: raise AiConflictError("Chat changed or was deleted")
            return self._chat(row)

    def update_chat_policy(self, owner_id, chat_id, expected_revision, capabilities):
        with self._transaction() as connection, connection.cursor() as cursor:
            cursor.execute("UPDATE schemii.ai_chats SET revision=revision+1,capabilities=%s::jsonb,updated_at=clock_timestamp() WHERE owner_id=%s AND id=%s AND revision=%s AND status<>'deleted' RETURNING *",(capabilities.model_dump_json(by_alias=True),owner_id,chat_id,expected_revision)); row=cursor.fetchone()
            if row is None: raise AiConflictError("Chat changed or was deleted")
            cursor.execute("UPDATE schemii.ai_proposals SET revision=revision+1,status='dismissed' WHERE owner_id=%s AND chat_id=%s AND status='pending'",(owner_id,chat_id)); return self._chat(row)

    def delete_chat(self, owner_id, chat_id):
        with self._transaction() as connection, connection.cursor() as cursor:
            cursor.execute("SELECT * FROM schemii.ai_chats WHERE owner_id=%s AND id=%s AND status<>'deleted' FOR UPDATE", (owner_id, chat_id))
            row = cursor.fetchone()
            if row is None:
                raise AiNotFoundError("Chat was not found")
            deleted = self._chat(row).model_copy(update={"revision": row["revision"] + 1, "status": "deleted", "updated_at": _now()})
            cursor.execute("DELETE FROM schemii.ai_chats WHERE owner_id=%s AND id=%s", (owner_id, chat_id))
            return deleted

    def set_chat_runtime(self, owner_id, chat_id, *, status=None, external_session_id=None):
        with self._transaction() as connection, connection.cursor() as cursor:
            cursor.execute("UPDATE schemii.ai_chats SET status=COALESCE(%s,status), external_session_id=COALESCE(%s,external_session_id), updated_at=clock_timestamp() WHERE owner_id=%s AND id=%s AND status<>'deleted' RETURNING *",(status,external_session_id,owner_id,chat_id)); row=cursor.fetchone()
            if row is None: raise AiNotFoundError("Chat was not found")
            return self._chat(row)

    def register_turn_runtime(self, owner_id, chat_id, turn_id, revision):
        # Take the same chat lock as cancellation and replacement. Check the
        # turn in the next statement so a lock wait cannot leave a stale view.
        with self._transaction() as connection, connection.cursor() as cursor:
            cursor.execute("""
                SELECT id FROM schemii.ai_chats WHERE owner_id=%s AND id=%s
                AND status='working' AND revision=%s FOR UPDATE
            """, (owner_id, chat_id, revision))
            if cursor.fetchone() is None:
                return False
            cursor.execute("""
                UPDATE schemii.ai_chats SET external_session_id=%s, updated_at=clock_timestamp()
                WHERE owner_id=%s AND id=%s AND EXISTS (
                    SELECT 1 FROM schemii.ai_turns WHERE owner_id=%s AND chat_id=%s
                    AND id=%s AND status='running'
                ) RETURNING id
            """, (turn_id, owner_id, chat_id, owner_id, chat_id, turn_id))
            return cursor.fetchone() is not None

    def clear_chat_runtime(self, owner_id, chat_id, session_id):
        with self._transaction() as connection, connection.cursor() as cursor:
            cursor.execute(
                "UPDATE schemii.ai_chats SET external_session_id=NULL WHERE owner_id=%s AND id=%s AND status NOT IN ('working','deleted') AND external_session_id=%s",
                (owner_id, chat_id, session_id),
            )

    def list_messages(self, owner_id, chat_id, limit):
        self.get_chat(owner_id,chat_id)
        with self._transaction() as connection, connection.cursor() as cursor:
            return self._list_messages(cursor, chat_id, limit)

    def _list_messages(self, cursor, chat_id, limit):
        cursor.execute("""
            SELECT id,chat_id,turn_id,sequence,role,text,created_at FROM (
                SELECT * FROM schemii.ai_messages WHERE chat_id=%s ORDER BY sequence DESC LIMIT %s
            ) recent ORDER BY sequence
        """, (chat_id, limit))
        return [self._message(row) for row in cursor.fetchall()]

    def create_turn(self, owner_id, chat_id, text, result_context_operation_id, maximum_total, maximum_per_owner, history_limit):
        turn_id=f"turn_{secrets.token_hex(16)}"; message_id=f"msg_{secrets.token_hex(16)}"; now=_now()
        with self._transaction() as connection, connection.cursor() as cursor:
            cursor.execute("SELECT pg_advisory_xact_lock(hashtextextended('ai-turn-capacity', 0))")
            cursor.execute("SELECT * FROM schemii.ai_chats WHERE owner_id=%s AND id=%s AND status<>'deleted' FOR UPDATE",(owner_id,chat_id)); chat=cursor.fetchone()
            if chat is None: raise AiNotFoundError("Chat was not found")
            if chat["status"] == "waiting_approval":
                raise AiConflictError("Approve or dismiss the pending read before sending another message")
            cursor.execute("SELECT count(*) AS total, count(*) FILTER (WHERE owner_id=%s) AS owner_total FROM schemii.ai_turns WHERE status IN ('queued','running')",(owner_id,)); counts=cursor.fetchone()
            if counts["total"] >= maximum_total:
                raise AiCapacityError("Assistant turn capacity is currently full", configured_limit=maximum_total, observed_value=counts["total"])
            if counts["owner_total"] >= maximum_per_owner:
                raise AiCapacityError("Your assistant turn capacity is currently full", limit_name="maximum_concurrent_turns_per_user", configured_limit=maximum_per_owner, observed_value=counts["owner_total"])
            cursor.execute("SELECT 1 FROM schemii.ai_turns WHERE chat_id=%s AND status IN ('queued','running','waiting_approval')",(chat_id,))
            if cursor.fetchone(): raise AiConflictError("This chat already has an active turn")
            cursor.execute("INSERT INTO schemii.ai_turns (id,chat_id,owner_id,status,result_context_operation_id) VALUES (%s,%s,%s,'queued',%s) RETURNING *",(turn_id,chat_id,owner_id,result_context_operation_id)); turn=self._turn(cursor.fetchone())
            cursor.execute("SELECT COALESCE(max(sequence),0)+1 AS next FROM schemii.ai_messages WHERE chat_id=%s",(chat_id,)); sequence=cursor.fetchone()["next"]
            cursor.execute("INSERT INTO schemii.ai_messages (id,chat_id,turn_id,sequence,role,text) VALUES (%s,%s,%s,%s,'user',%s) RETURNING id,chat_id,turn_id,sequence,role,text,created_at",(message_id,chat_id,turn_id,sequence,text)); message=self._message(cursor.fetchone())
            cursor.execute("UPDATE schemii.ai_chats SET status='working',updated_at=clock_timestamp() WHERE id=%s",(chat_id,)); self._prune_messages(cursor,chat_id,history_limit)
            return turn,message

    def get_turn(self, owner_id, chat_id, turn_id):
        with self._transaction() as connection, connection.cursor() as cursor:
            cursor.execute("SELECT turn.* FROM schemii.ai_turns turn JOIN schemii.ai_chats chat ON chat.id=turn.chat_id WHERE turn.owner_id=%s AND turn.chat_id=%s AND turn.id=%s AND chat.status<>'deleted'",(owner_id,chat_id,turn_id)); row=cursor.fetchone()
            if row is None: raise AiNotFoundError("Turn was not found")
            return self._turn(row)

    def mutation_current(self, owner_id, chat_id, turn_id, revision, *, cursor):
        """Check the approved turn on the metadata writer's existing checkout."""
        if cursor is None:
            return False
        cursor.execute(
            """
            SELECT 1 FROM schemii.ai_chats c
            JOIN schemii.ai_turns t ON t.owner_id=c.owner_id AND t.chat_id=c.id
            WHERE c.owner_id=%s AND c.id=%s AND t.id=%s AND c.revision=%s
              AND c.status <> 'deleted' AND t.status <> 'cancelled'
            """,
            (owner_id, chat_id, turn_id, revision),
        )
        return cursor.fetchone() is not None

    def claim_turn(self, owner_id, chat_id, turn_id):
        with self._transaction() as connection, connection.cursor() as cursor:
            cursor.execute("UPDATE schemii.ai_turns SET status='running',started_at=clock_timestamp() WHERE owner_id=%s AND chat_id=%s AND id=%s AND status='queued' RETURNING *",(owner_id,chat_id,turn_id)); row=cursor.fetchone(); return self._turn(row) if row else None

    def pause_turn(self, owner_id, chat_id, turn_id):
        with self._transaction() as connection, connection.cursor() as cursor:
            cursor.execute("SELECT id FROM schemii.ai_chats WHERE owner_id=%s AND id=%s AND status<>'deleted' FOR UPDATE", (owner_id, chat_id))
            if cursor.fetchone() is None:
                raise AiNotFoundError("Chat was not found")
            cursor.execute("UPDATE schemii.ai_turns SET status='waiting_approval' WHERE owner_id=%s AND chat_id=%s AND id=%s AND status='running' RETURNING *", (owner_id, chat_id, turn_id))
            row = cursor.fetchone()
            if row is None:
                raise AiConflictError("Turn is no longer running")
            cursor.execute("UPDATE schemii.ai_chats SET status='waiting_approval',updated_at=clock_timestamp() WHERE id=%s", (chat_id,))
            return self._turn(row)

    def resume_turn(self, owner_id, chat_id, turn_id):
        with self._transaction() as connection, connection.cursor() as cursor:
            cursor.execute("SELECT pg_advisory_xact_lock(hashtextextended('ai-turn-capacity', 0))")
            cursor.execute("SELECT id FROM schemii.ai_chats WHERE owner_id=%s AND id=%s AND status<>'deleted' FOR UPDATE", (owner_id, chat_id))
            if cursor.fetchone() is None:
                raise AiNotFoundError("Chat was not found")
            cursor.execute("SELECT 1 FROM schemii.ai_turns WHERE chat_id=%s AND id<>%s AND status IN ('queued','running','waiting_approval')", (chat_id, turn_id))
            if cursor.fetchone():
                return None
            cursor.execute("SELECT status FROM schemii.ai_turns WHERE owner_id=%s AND chat_id=%s AND id=%s", (owner_id, chat_id, turn_id))
            turn = cursor.fetchone()
            if turn is None or turn["status"] != "waiting_approval":
                return None
            cursor.execute("SELECT count(*) AS total, count(*) FILTER (WHERE owner_id=%s) AS owner_total FROM schemii.ai_turns WHERE status IN ('queued','running')", (owner_id,))
            counts = cursor.fetchone()
            _check_resume_capacity(self._policy, turn_id, counts["total"], counts["owner_total"])
            cursor.execute("UPDATE schemii.ai_turns SET status='queued' WHERE owner_id=%s AND chat_id=%s AND id=%s AND status='waiting_approval' RETURNING *", (owner_id, chat_id, turn_id))
            row = cursor.fetchone()
            if row is None:
                return None
            cursor.execute("UPDATE schemii.ai_chats SET status='working',updated_at=clock_timestamp() WHERE id=%s", (chat_id,))
            return self._turn(row)

    def save_continuation(self, owner_id, chat_id, turn_id, state):
        _require_row_free_metadata(state)
        with self._transaction() as connection, connection.cursor() as cursor:
            cursor.execute("INSERT INTO schemii.ai_turn_continuations(turn_id,state) SELECT turn.id,%s::jsonb FROM schemii.ai_turns turn JOIN schemii.ai_chats chat ON chat.id=turn.chat_id WHERE turn.owner_id=%s AND turn.chat_id=%s AND turn.id=%s AND chat.status<>'deleted' ON CONFLICT(turn_id) DO UPDATE SET state=EXCLUDED.state,updated_at=clock_timestamp() RETURNING turn_id", (json.dumps(state), owner_id, chat_id, turn_id))
            if cursor.fetchone() is None:
                raise AiNotFoundError("Turn was not found")

    def continuation(self, owner_id, chat_id, turn_id):
        self.get_turn(owner_id, chat_id, turn_id)
        with self._transaction() as connection, connection.cursor() as cursor:
            cursor.execute("SELECT state FROM schemii.ai_turn_continuations WHERE turn_id=%s", (turn_id,))
            row = cursor.fetchone()
            return row["state"] if row else None

    def create_read_run(self, owner_id, chat_id, turn_id, operation_id, sql, label, execution_id, result_id, row_count, has_more, rerun_of=None):
        self.get_turn(owner_id, chat_id, turn_id)
        self.get_operation(owner_id, chat_id, operation_id)
        if rerun_of is not None:
            self.get_read_run(owner_id, chat_id, rerun_of)
        with self._transaction() as connection, connection.cursor() as cursor:
            cursor.execute("INSERT INTO schemii.ai_read_runs(id,chat_id,turn_id,operation_id,sql,label,execution_id,result_id,row_count,has_more,rerun_of) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING *", (f"arr_{secrets.token_hex(16)}", chat_id, turn_id, operation_id, sql, label, execution_id, result_id, row_count, has_more, rerun_of))
            return SchemiiReadRun.model_validate(cursor.fetchone())

    def list_read_runs(self, owner_id, chat_id, limit=50):
        self.get_chat(owner_id, chat_id)
        with self._transaction() as connection, connection.cursor() as cursor:
            cursor.execute("SELECT * FROM schemii.ai_read_runs WHERE chat_id=%s ORDER BY executed_at DESC,id DESC LIMIT %s", (chat_id, max(0, limit)))
            return [SchemiiReadRun.model_validate(row) for row in cursor.fetchall()]

    def get_read_run(self, owner_id, chat_id, run_id):
        self.get_chat(owner_id, chat_id)
        with self._transaction() as connection, connection.cursor() as cursor:
            cursor.execute("SELECT * FROM schemii.ai_read_runs WHERE chat_id=%s AND id=%s", (chat_id, run_id))
            row = cursor.fetchone()
            if row is None:
                raise AiNotFoundError("Read run was not found")
            return SchemiiReadRun.model_validate(row)

    def finish_turn(self, owner_id, chat_id, turn_id, text, *, rerun=False, history_limit=200):
        with self._transaction() as connection, connection.cursor() as cursor:
            cursor.execute("SELECT id FROM schemii.ai_chats WHERE owner_id=%s AND id=%s FOR UPDATE", (owner_id, chat_id))
            cursor.execute("UPDATE schemii.ai_turns SET status='succeeded',result_context_rerun=%s,completed_at=clock_timestamp() WHERE owner_id=%s AND chat_id=%s AND id=%s AND status='running' RETURNING *",(rerun,owner_id,chat_id,turn_id)); row=cursor.fetchone()
            if row is None: raise AiConflictError("Turn is no longer running")
            cursor.execute("SELECT COALESCE(max(sequence),0)+1 AS next FROM schemii.ai_messages WHERE chat_id=%s",(chat_id,)); sequence=cursor.fetchone()["next"]
            cursor.execute("INSERT INTO schemii.ai_messages (id,chat_id,turn_id,sequence,role,text) VALUES (%s,%s,%s,%s,'assistant',%s)",(f"msg_{secrets.token_hex(16)}",chat_id,turn_id,sequence,text)); cursor.execute("UPDATE schemii.ai_chats SET status='idle',updated_at=clock_timestamp() WHERE owner_id=%s AND id=%s",(owner_id,chat_id)); self._prune_messages(cursor,chat_id,history_limit); return self._turn(row)

    def fail_turn(self, owner_id, chat_id, turn_id, code, message):
        with self._transaction() as connection, connection.cursor() as cursor:
            cursor.execute("SELECT id FROM schemii.ai_chats WHERE owner_id=%s AND id=%s FOR UPDATE", (owner_id, chat_id))
            cursor.execute("UPDATE schemii.ai_turns SET status='failed',error_code=%s,error_message=%s,completed_at=clock_timestamp() WHERE owner_id=%s AND chat_id=%s AND id=%s AND status IN ('queued','running') RETURNING *",(code,message,owner_id,chat_id,turn_id)); row=cursor.fetchone()
            if row is None: raise AiConflictError("Turn is no longer active")
            cursor.execute("UPDATE schemii.ai_chats SET status='failed',updated_at=clock_timestamp() WHERE owner_id=%s AND id=%s",(owner_id,chat_id)); return self._turn(row)

    def cancel_turn(self, owner_id, chat_id, turn_id):
        with self._transaction() as connection, connection.cursor() as cursor:
            cursor.execute(
                "SELECT external_session_id FROM schemii.ai_chats WHERE owner_id=%s AND id=%s AND status<>'deleted' FOR UPDATE",
                (owner_id, chat_id),
            )
            chat = cursor.fetchone()
            if chat is None:
                raise AiNotFoundError("Chat was not found")
            cursor.execute(
                "UPDATE schemii.ai_turns SET status='cancelled',completed_at=clock_timestamp() WHERE owner_id=%s AND chat_id=%s AND id=%s AND status IN ('queued','running','waiting_approval') RETURNING *",
                (owner_id, chat_id, turn_id),
            )
            row = cursor.fetchone()
            if row is None:
                raise AiConflictError("Turn is no longer active")
            cursor.execute("UPDATE schemii.ai_proposals SET status='dismissed',revision=revision+1 WHERE owner_id=%s AND chat_id=%s AND turn_id=%s AND status='pending'", (owner_id, chat_id, turn_id))
            cursor.execute(
                "UPDATE schemii.ai_chats SET status='idle',updated_at=clock_timestamp() WHERE owner_id=%s AND id=%s",
                (owner_id, chat_id),
            )
            return self._turn(row), chat["external_session_id"]

    @staticmethod
    def _prune_messages(cursor, chat_id, limit):
        cursor.execute(
            """
            WITH boundary AS (
                SELECT sequence
                FROM schemii.ai_messages
                WHERE chat_id=%s
                ORDER BY sequence DESC
                OFFSET %s LIMIT 1
            ), old_turns AS (
                SELECT message.turn_id
                FROM schemii.ai_messages message, boundary
                WHERE message.chat_id=%s AND message.turn_id IS NOT NULL
                GROUP BY message.turn_id, boundary.sequence
                HAVING max(message.sequence) <= boundary.sequence
            )
            DELETE FROM schemii.ai_turns turn
            WHERE turn.chat_id=%s
              AND turn.status NOT IN ('queued','running','waiting_approval')
              AND turn.id IN (SELECT turn_id FROM old_turns)
            """,
            (chat_id, limit, chat_id, chat_id),
        )
        cursor.execute(
            "DELETE FROM schemii.ai_messages WHERE chat_id=%s AND turn_id IS NULL AND id IN (SELECT id FROM schemii.ai_messages WHERE chat_id=%s ORDER BY sequence DESC OFFSET %s)",
            (chat_id, chat_id, limit),
        )

    def add_event(self, owner_id, chat_id, kind, payload):
        _require_row_free_metadata(payload)
        with self._transaction() as connection, connection.cursor() as cursor:
            cursor.execute("INSERT INTO schemii.ai_activity_events (chat_id,owner_id,kind,payload) SELECT %s,%s,%s,%s::jsonb WHERE EXISTS (SELECT 1 FROM schemii.ai_chats WHERE id=%s AND owner_id=%s AND status<>'deleted') RETURNING id,kind,payload,created_at",(chat_id,owner_id,kind,json.dumps(payload),chat_id,owner_id)); row=cursor.fetchone()
            if row is None: raise AiNotFoundError("Chat was not found")
            cursor.execute(
                "DELETE FROM schemii.ai_activity_events WHERE chat_id=%s AND id IN (SELECT id FROM schemii.ai_activity_events WHERE chat_id=%s ORDER BY id DESC OFFSET %s)",
                (chat_id, chat_id, self._policy.activity_history_limit),
            )
            return SchemiiActivityEvent(sequence=row["id"],kind=row["kind"],payload=row["payload"],created_at=row["created_at"])

    def activity(self, owner_id, chat_id, after, limit=200):
        with self._transaction() as connection, connection.cursor() as cursor:
            cursor.execute("SELECT event.id,event.kind,event.payload,event.created_at FROM schemii.ai_activity_events event JOIN schemii.ai_chats chat ON chat.id=event.chat_id WHERE event.owner_id=%s AND event.chat_id=%s AND event.id>%s AND chat.status<>'deleted' ORDER BY event.id LIMIT %s",(owner_id,chat_id,after,limit)); return [SchemiiActivityEvent(sequence=row["id"],kind=row["kind"],payload=row["payload"],created_at=row["created_at"]) for row in cursor.fetchall()]

    def progress(self, owner_id, chat_id, after, revision, snapshot, history_limit, executing_id=None):
        # The status, actions and messages belong to one snapshot even if
        # another tab submits a prompt between reads. No locks across requests.
        with self._transaction() as connection, connection.cursor() as cursor:
            cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            cursor.execute("""
                SELECT chat.status, CASE WHEN chat.revision IS DISTINCT FROM %s
                        THEN to_jsonb(chat) END AS changed_chat,
                       latest.id AS turn_id, latest.status AS turn_status, latest.error_message,
                       (SELECT json_agg(recent ORDER BY recent.sequence) FROM (
                            SELECT id AS sequence, kind, payload, created_at
                            FROM schemii.ai_activity_events
                            WHERE owner_id=chat.owner_id AND chat_id=chat.id AND id>%s
                            ORDER BY id DESC LIMIT 200
                       ) recent) AS events
                FROM schemii.ai_chats chat
                LEFT JOIN LATERAL (
                    SELECT id, status, error_message FROM schemii.ai_turns
                    WHERE chat_id=chat.id AND owner_id=chat.owner_id
                    ORDER BY created_at DESC LIMIT 1
                ) latest ON true
                WHERE chat.owner_id=%s AND chat.id=%s AND chat.status<>'deleted'
            """, (revision, after, owner_id, chat_id))
            row = cursor.fetchone()
            if row is None:
                raise AiNotFoundError("Chat was not found")
            chat = self._chat(row["changed_chat"]) if row["changed_chat"] else None
            events = [SchemiiActivityEvent.model_validate(item) for item in row["events"] or []]
            page = _progress(row["status"], chat, row["turn_id"], row["turn_status"],
                             row["error_message"], events, after)

            def still_executing():
                if executing_id is None:
                    return False
                cursor.execute("""
                    SELECT 1 FROM schemii.ai_proposals
                    WHERE id=%s AND owner_id=%s AND chat_id=%s AND turn_id=%s AND status='executing'
                """, (executing_id, owner_id, chat_id, page.turn_id))
                return cursor.fetchone() is not None

            return _include_timeline(
                page, snapshot, lambda: self._list_messages(cursor, chat_id, history_limit),
                lambda: self._list_proposals(cursor, owner_id, chat_id),
                lambda: self._list_operations(cursor, owner_id, chat_id), still_executing,
            )

    def create_proposal(self, owner_id, chat_id, turn_id, capability, action_type, summary, action, digest, workspace_revision, design_revision, destructive, expires_at, chat_revision=None, *, source_evidence=()):
        proposal_id=f"prop_{secrets.token_hex(16)}"
        with self._transaction() as connection, connection.cursor() as cursor:
            cursor.execute("SELECT revision,capabilities FROM schemii.ai_chats WHERE owner_id=%s AND id=%s AND status<>'deleted' FOR UPDATE", (owner_id, chat_id))
            chat = cursor.fetchone()
            if chat is None:
                raise AiNotFoundError("Chat was not found")
            capabilities = AiCapabilities.model_validate(chat["capabilities"])
            cursor.execute("SELECT status FROM schemii.ai_turns WHERE owner_id=%s AND chat_id=%s AND id=%s", (owner_id, chat_id, turn_id))
            active_turn = cursor.fetchone()
            if active_turn is None or active_turn["status"] not in {"queued", "running"}:
                raise AiConflictError("Turn is no longer active")
            if chat_revision is not None and chat["revision"] != chat_revision:
                raise AiConflictError("Conversation permissions changed while the proposal was being prepared")
            if not getattr(capabilities, capability, False):
                raise AiConflictError("The proposal's required permission is no longer enabled")
            action = stored_action(action, source_evidence)
            cursor.execute("INSERT INTO schemii.ai_proposals (id,chat_id,turn_id,owner_id,capability,action_type,summary,action,digest,expected_workspace_revision,expected_design_revision,destructive,expires_at) VALUES (%s,%s,%s,%s,%s,%s,%s,%s::jsonb,%s,%s,%s,%s,%s) RETURNING *",(proposal_id,chat_id,turn_id,owner_id,capability,action_type,summary,json.dumps(action),digest,workspace_revision,design_revision,destructive,expires_at)); return self._proposal(cursor.fetchone())

    def list_proposals(self, owner_id, chat_id, *, persist_expiry=True):
        with self._transaction() as connection, connection.cursor() as cursor:
            if persist_expiry:
                cursor.execute(
                    "UPDATE schemii.ai_proposals SET revision=revision+1,status='expired' WHERE owner_id=%s AND chat_id=%s AND status='pending' AND expires_at<=clock_timestamp()",
                    (owner_id, chat_id),
                )
            return self._list_proposals(cursor, owner_id, chat_id)

    def _list_proposals(self, cursor, owner_id, chat_id):
        cursor.execute(
            "SELECT *, CURRENT_TIMESTAMP AS observed_at FROM schemii.ai_proposals WHERE owner_id=%s AND chat_id=%s ORDER BY created_at",
            (owner_id, chat_id),
        )
        return [_proposal_at(self._proposal(row), row["observed_at"]) for row in cursor.fetchall()]

    def proposals_by_id(self, owner_id, chat_id, ids):
        with self._transaction() as connection, connection.cursor() as cursor:
            cursor.execute(
                "SELECT * FROM schemii.ai_proposals WHERE owner_id=%s AND chat_id=%s AND id=ANY(%s)",
                (owner_id, chat_id, list(ids)),
            )
            return [self._proposal(row) for row in cursor.fetchall()]

    def get_proposal(self, owner_id, chat_id, proposal_id):
        with self._transaction() as connection, connection.cursor() as cursor:
            cursor.execute("SELECT * FROM schemii.ai_proposals WHERE owner_id=%s AND chat_id=%s AND id=%s",(owner_id,chat_id,proposal_id)); row=cursor.fetchone()
            if row is None: raise AiNotFoundError("Proposal was not found")
            return self._proposal(row)

    def proposal_action(self, owner_id, chat_id, proposal_id):
        with self._transaction() as connection, connection.cursor() as cursor:
            cursor.execute("SELECT action FROM schemii.ai_proposals WHERE owner_id=%s AND chat_id=%s AND id=%s",(owner_id,chat_id,proposal_id)); row=cursor.fetchone()
            if row is None: raise AiNotFoundError("Proposal was not found")
            return _action_payload(row["action"])

    def claim_proposal(self, owner_id, chat_id, proposal_id, revision, digest, now):
        with self._transaction() as connection, connection.cursor() as cursor:
            cursor.execute("UPDATE schemii.ai_proposals SET revision=revision+1,status=CASE WHEN expires_at<=%s THEN 'expired' ELSE 'executing' END WHERE owner_id=%s AND chat_id=%s AND id=%s AND revision=%s AND digest=%s AND status='pending' RETURNING *",(now,owner_id,chat_id,proposal_id,revision,digest)); row=cursor.fetchone()
            if row is None or row["status"]=="expired": raise AiConflictError("Proposal changed, expired, or was already used")
            return self._proposal(row),_action_payload(row["action"])

    def dismiss_proposal(self, owner_id, chat_id, proposal_id):
        with self._transaction() as connection, connection.cursor() as cursor:
            cursor.execute("UPDATE schemii.ai_proposals SET revision=revision+1,status='dismissed' WHERE owner_id=%s AND chat_id=%s AND id=%s AND status='pending' RETURNING *",(owner_id,chat_id,proposal_id)); row=cursor.fetchone()
            if row is None: raise AiConflictError("Proposal is no longer pending")
            return self._proposal(row)

    def create_operation(self, owner_id, chat_id, proposal_id, kind):
        operation_id=f"aop_{secrets.token_hex(16)}"
        with self._transaction() as connection, connection.cursor() as cursor:
            cursor.execute("INSERT INTO schemii.ai_operations (id,proposal_id,chat_id,owner_id,kind,status) VALUES (%s,%s,%s,%s,%s,'running') RETURNING *",(operation_id,proposal_id,chat_id,owner_id,kind)); return self._operation(cursor.fetchone())

    def begin_operation(self, owner_id, chat_id, proposal_id, proposal_revision, digest, chat_revision, capability, now, *, required_actions=None):
        operation_id = f"aop_{secrets.token_hex(16)}"
        field = AiCapabilities.model_fields.get(capability)
        capability_key = field.serialization_alias or field.alias if field else None
        if capability_key is None:
            raise AiConflictError("Proposal requires an unknown permission")
        with self._transaction() as connection, connection.cursor() as cursor:
            cursor.execute(
                "SELECT revision,capabilities FROM schemii.ai_chats WHERE owner_id=%s AND id=%s AND status<>'deleted' FOR UPDATE",
                (owner_id, chat_id),
            )
            chat = cursor.fetchone()
            if (
                chat is None
                or chat["revision"] != chat_revision
                or not getattr(AiCapabilities.model_validate(chat["capabilities"]), capability, False)
            ):
                raise AiConflictError(
                    "Conversation permissions changed or the proposal's required permission is no longer enabled"
                )
            cursor.execute(
                """
                UPDATE schemii.ai_proposals
                SET revision=revision+1,status='executing'
                WHERE owner_id=%s AND chat_id=%s AND id=%s
                  AND revision=%s AND digest=%s
                  AND status='pending' AND expires_at>%s
                RETURNING *
                """,
                (
                    owner_id,
                    chat_id,
                    proposal_id,
                    proposal_revision,
                    digest,
                    now,
                ),
            )
            proposal_row = cursor.fetchone()
            if proposal_row is None:
                raise AiConflictError(
                    "Proposal changed, expired, was already used, or its required permission is no longer enabled"
                )
            from .action_policy import action_modes, required_action_ids
            required = required_actions if required_actions is not None else required_action_ids(proposal_row["action_type"], _action_payload(proposal_row["action"]))
            modes = action_modes(AiCapabilities.model_validate(chat["capabilities"]))
            if any(modes.get(key, "disabled") == "disabled" for key in required):
                raise AiConflictError("A required action permission is disabled; review Assistant permissions")
            cursor.execute(
                "INSERT INTO schemii.ai_operations (id,proposal_id,chat_id,owner_id,kind,status) VALUES (%s,%s,%s,%s,%s,'running') RETURNING *",
                (operation_id, proposal_id, chat_id, owner_id, proposal_row["action_type"]),
            )
            return self._operation(cursor.fetchone()), self._proposal(proposal_row), _action_payload(proposal_row["action"])

    def finish_operation(self, owner_id, chat_id, operation_id, **changes):
        _require_row_free_metadata(changes.get("result_summary"))
        with self._transaction() as connection, connection.cursor() as cursor:
            cursor.execute("UPDATE schemii.ai_operations SET revision=revision+1,status=%s,resource_kind=%s,resource_id=%s,result_summary=%s::jsonb,error_code=%s,error_message=%s,updated_at=clock_timestamp() WHERE owner_id=%s AND chat_id=%s AND id=%s RETURNING *",(changes["status"],changes.get("resource_kind"),changes.get("resource_id"),__import__('json').dumps(changes.get("result_summary")) if changes.get("result_summary") is not None else None,changes.get("error_code"),changes.get("error_message"),owner_id,chat_id,operation_id)); row=cursor.fetchone()
            if row is None: raise AiNotFoundError("Operation was not found")
            cursor.execute("UPDATE schemii.ai_proposals SET revision=revision+1,status=%s WHERE id=%s",("succeeded" if changes["status"]=="succeeded" else "failed",row["proposal_id"])); return self._operation(row)

    def get_operation(self, owner_id, chat_id, operation_id):
        with self._transaction() as connection, connection.cursor() as cursor:
            cursor.execute("SELECT * FROM schemii.ai_operations WHERE owner_id=%s AND chat_id=%s AND id=%s",(owner_id,chat_id,operation_id)); row=cursor.fetchone()
            if row is None: raise AiNotFoundError("Operation was not found")
            return self._operation(row)

    def list_operations(self, owner_id, chat_id):
        with self._transaction() as connection, connection.cursor() as cursor:
            return self._list_operations(cursor, owner_id, chat_id)

    def _list_operations(self, cursor, owner_id, chat_id):
        cursor.execute(
            "SELECT recent.* FROM (SELECT operation.* FROM schemii.ai_operations operation JOIN schemii.ai_chats chat ON chat.id=operation.chat_id WHERE operation.owner_id=%s AND operation.chat_id=%s AND chat.status<>'deleted' ORDER BY operation.created_at DESC LIMIT 100) recent ORDER BY recent.created_at",
            (owner_id, chat_id),
        )
        return [self._operation(row) for row in cursor.fetchall()]

    def operation_action(self, owner_id, chat_id, operation_id):
        with self._transaction() as connection, connection.cursor() as cursor:
            cursor.execute("SELECT operation.*, proposal.action FROM schemii.ai_operations operation JOIN schemii.ai_proposals proposal ON proposal.id=operation.proposal_id WHERE operation.owner_id=%s AND operation.chat_id=%s AND operation.id=%s",(owner_id,chat_id,operation_id)); row=cursor.fetchone()
            if row is None: raise AiNotFoundError("Operation was not found")
            return self._operation(row),_action_payload(row["action"])

    def recover_interrupted(self):
        with self._transaction() as connection, connection.cursor() as cursor:
            cursor.execute(
                "SELECT owner_id,id,external_session_id FROM schemii.ai_chats WHERE external_session_id IS NOT NULL"
            )
            sessions = [
                (row["owner_id"], row["id"], row["external_session_id"])
                for row in cursor.fetchall()
            ]
            cursor.execute(
                "UPDATE schemii.ai_turns SET status='failed',error_code='ai_server_restarted',error_message='The assistant server restarted before this turn completed',completed_at=clock_timestamp() WHERE status IN ('queued','running')"
            )
            cursor.execute(
                "UPDATE schemii.ai_operations SET revision=revision+1,status='uncertain',error_code='ai_server_restarted',error_message='The server restarted while this operation was running',updated_at=clock_timestamp() WHERE status='running'"
            )
            cursor.execute(
                "UPDATE schemii.ai_proposals SET revision=revision+1,status='failed' WHERE status='executing'"
            )
            cursor.execute(
                "UPDATE schemii.ai_proposals SET revision=revision+1,status='expired' WHERE status='pending' AND expires_at<=clock_timestamp()"
            )
            cursor.execute(
                "UPDATE schemii.ai_chats SET status='failed',updated_at=clock_timestamp() WHERE status='working'"
            )
            self._cleanup(cursor)
            return sessions

    def _cleanup(self, cursor):
        cursor.execute(
            "DELETE FROM schemii.ai_chats WHERE status='deleted' OR (status<>'working' AND updated_at < clock_timestamp() - (%s * interval '1 day'))",
            (self._policy.chat_retention_days,),
        )
