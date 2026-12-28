"""Validation of private Pi events. No request dispatch or per-app state."""

from dataclasses import dataclass
import json

from schemii.common.metadata.limit_events import LimitEventNotice


class PiError(RuntimeError):
    def __init__(self, code, message=None, status=502, *, limit_event=None):
        self.code = code
        self.status = status
        self.limit_event = limit_event
        super().__init__(message or MESSAGES.get(code, MESSAGES["provider_failed"]))


MESSAGES = {
    "runtime_interrupted": "The connection to the AI runtime was interrupted. The request was not replayed.",
    "provider_failed": "The AI provider request failed. Retry or reconnect your account.",
    "provider_request_rejected": "The provider rejected the AI request format. Reconnecting will not fix this; the request needs to be corrected.",
    "rate_limited": "The selected provider has reached its usage or rate limit. Wait and retry, or explicitly select another available model. No fallback model was used.",
    "billing_required": "The selected provider requires billing or credits. Check that provider account or explicitly select another model. No fallback model was used.",
    "provider_access_denied": "The provider denied access. Check your API key, billing setup, or model access, then retry. No fallback model was used.",
    "credentials_required": "Connect your own provider account before running this request.",
    "instance_access_denied": "An administrator has not enabled this AI provider for your account, app, and database.",
    "instance_policy_changed": "The administrator changed this connection's model or reasoning. Start a new response with the current settings.",
    "credentials_changed": "Your AI credentials were disconnected, replaced, or expired. Reconnect and try again.",
    "reasoning_unsupported": "The selected model does not support this reasoning effort. Choose an available level or Model default.",
    "model_unavailable": "This model is not available through the connected provider account. Choose another model; your conversation is kept. No fallback model was used.",
    "cancelled": "The AI request was cancelled.",
    "timeout": "The AI request exceeded the configured time limit. Ask a narrower question and retry.",
    "busy": "AI capacity is currently in use. Wait for a running request to finish.",
    "context_too_large": "The AI context exceeds the configured size limit. Start a new chat or request fewer rows or a smaller model scope.",
    "response_too_large": "The AI response exceeds the configured size limit. Ask for a shorter answer or split the work into smaller requests.",
    "permission_changed": "Assistant permissions changed. Request a new response.",
    "tool_denied": "The model requested a tool that is not enabled for this turn.",
    "invalid_response": "The AI runtime returned an invalid response. Try again.",
    "unavailable": "The AI runtime is temporarily unavailable. Try again shortly.",
}


@dataclass(frozen=True)
class PiReply:
    text: str
    tool_calls: tuple[tuple[str, dict], ...]
    assistant_message: dict | None = None
    tool_call_ids: tuple[str, ...] = ()


def decode_reply(event, policy):
    text, calls = event.get("text"), event.get("toolCalls", [])
    if not isinstance(text, str) or not isinstance(calls, list):
        raise PiError("invalid_response")
    content_bytes = len(text.encode()) + _json_bytes(calls)
    if content_bytes > policy.response_bytes:
        raise size_error(policy, "response_bytes", content_bytes, "response_content")
    result = []
    for call in calls:
        # Transport carries untrusted calls; only the server
        # dispatcher authorizes execution and returns useful
        # permission denials to the model.
        if (
            not isinstance(call, dict)
            or not isinstance(call.get("name"), str)
            or not call["name"].strip()
        ):
            raise PiError("invalid_response")
        if not isinstance(call.get("arguments"), dict):
            raise PiError("invalid_response")
        result.append((call["name"], call["arguments"]))
    message = event.get("assistantMessage")
    ids = tuple(call.get("id", "") for call in calls)
    if message is not None:
        native_bytes = _json_bytes(message)
        if native_bytes > policy.context_bytes:
            raise size_error(policy, "context_bytes", native_bytes, "native_response")
        if (
            not isinstance(message, dict)
            or message.get("role") != "assistant"
            or not isinstance(message.get("content"), list)
        ):
            raise PiError("invalid_response")
        parts = message["content"]
        if any(
            not isinstance(part, dict)
            or part.get("type") not in {"text", "thinking", "toolCall"}
            for part in parts
        ):
            raise PiError("invalid_response")
        replay_calls = [
            {
                "id": part.get("id"),
                "name": part.get("name"),
                "arguments": part.get("arguments"),
            }
            for part in parts
            if part["type"] == "toolCall"
        ]
        replay_text = [part.get("text") for part in parts if part["type"] == "text"]
        if (
            replay_calls != calls
            or any(not isinstance(item, str) for item in replay_text)
            or "".join(replay_text) != text
            or any(not isinstance(item, str) or not item for item in ids)
            or len(set(ids)) != len(ids)
        ):
            raise PiError("invalid_response")
    return PiReply(text, tuple(result), message, ids)


def _json_bytes(value):
    return len(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode())


def size_error(policy, name, observed, source):
    return PiError(
        "context_too_large" if name == "context_bytes" else "response_too_large",
        status=413,
        limit_event=LimitEventNotice(
            "ai_" + source, "ai." + name, getattr(policy, name), observed
        ),
    )


def runtime_notice(policy, value):
    """Trust only numeric, known private-runtime limit descriptors."""
    if not isinstance(value, dict):
        return None
    name = value.get("name")
    allowed = {
        "maximum_concurrent_turns": policy.maximum_concurrent_turns,
        "maximum_concurrent_turns_per_user": policy.maximum_concurrent_turns_per_user,
        "credential_overlap_guard": 1,
        "response_bytes": policy.response_bytes,
        "context_bytes": policy.context_bytes,
    }
    configured, observed = value.get("configured"), value.get("observed")
    if (
        name not in allowed
        or type(configured) is not int
        or configured != allowed[name]
        or type(observed) is not int
        or observed < 0
    ):
        return None
    if name in {"response_bytes", "context_bytes"}:
        source = value.get("source")
        if source not in {
            "request_context",
            "native_response",
            "response_stream",
            "response_content",
        }:
            return None
        return LimitEventNotice("ai_" + source, "ai." + name, configured, observed)
    credential = name == "credential_overlap_guard"
    return LimitEventNotice(
        "ai_provider_credential" if credential else "ai_turn",
        name if credential else "ai." + name,
        configured,
        observed,
    )
