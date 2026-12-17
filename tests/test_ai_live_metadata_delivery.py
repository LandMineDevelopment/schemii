"""Live output stays protected after sampling, approval and process changes."""

import json
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from schemii.common.ai.pi import PiReply
from schemii.common.connections.operations import TargetOperation
from schemii.schemii.ai.models import AiCapabilities
from schemii.schemii.ai.service import AiService, AiServiceError
from test_ai_action_continuation import OWNER, _approve, _request
from test_ai_app_lifecycle import approve
from test_ai_inventory_delivery import _change, _client
from test_ai_read_execution import ReadConsole
from test_ai_read_workflow import tool_reply
from test_ai_secondary_delivery import _key, _progress
from test_ai_source_delivery import _attached, _run
from test_assistant_target_operations import disable
from test_raw_console import managed_raw as managed_raw


HEADING = "live_only_column"
WAIT = "private_wait_event"


class EmptyConsole(ReadConsole):
    def __init__(self, sample):
        super().__init__()
        self.sample = sample

    def get(self, *args):
        result = super().get(*args)
        result.results[0].row_count = int(self.sample != "empty")
        return result

    def page(self, *args):
        page = super().page(*args)
        page.columns[0].name = HEADING
        page.rows = [] if self.sample == "empty" else [["x" * 50000]]
        return page


def _read_case(sample, *, ask=False, can_sample=True):
    case = _attached(live=False, modes={"query.read": "ask" if ask else "automatic"})
    case.chat = case.repo.update_chat_policy(
        *_key(case),
        case.chat.revision,
        AiCapabilities(
            structured_data_read=can_sample,
            action_modes=case.chat.capabilities.action_modes,
        ),
    )
    case.service.cancel_turn(*_key(case), case.turn.id)
    case.turn, _ = case.repo.create_turn(*_key(case), "Describe", None, 4, 2, 100)
    case.service.services = replace(case.service.services, console=EmptyConsole(sample))
    case.service.policy = replace(case.service.policy, result_context_bytes=16384)
    case.reply = tool_reply(
        "schemii_read_query", {"sql": "SELECT * FROM items LIMIT 0"}
    )
    return case


@pytest.mark.parametrize("sample", ["empty", "capped"])
@pytest.mark.parametrize("change", ["grant", "revision", "read"])
@pytest.mark.parametrize("ask", [False, True])
def test_live_heading_stays_temporary_after_read(monkeypatch, sample, change, ask):
    case = _read_case(sample, ask=ask)
    key = _key(case)
    case.service.runtime.run.side_effect = [case.reply, PiReply(HEADING, ())]
    _run(case)
    if ask:
        (case.proposal,) = case.repo.list_proposals(*key)
        _approve(case)
        assert case.repo.resume_turn(*key, case.turn.id)
        _run(case)
    messages = json.dumps(case.service.runtime.run.call_args.kwargs["messages"])
    assert HEADING in messages and "xxxxx" not in messages
    assert case.repo.get_turn(*key, case.turn.id).status == "succeeded"
    assert HEADING not in case.repo.list_messages(*key, 100)[-1].text
    assert case.service.transient_responses(*key)[0].text == HEADING
    assert _progress(case).responses[0].text == HEADING
    if change == "read":
        disable(monkeypatch, TargetOperation.CONSOLE_READ)
    else:
        _change(case, change, monkeypatch)
    assert not case.service.transient_responses(*key)
    assert HEADING not in _progress(case).model_dump_json()
    if change == "revision":
        case.turn, _ = case.repo.create_turn(*key, "Next", None, 4, 2, 100)
        case.service.runtime.run.side_effect = [PiReply("Fresh", ())]
        _run(case)
        last = case.service.runtime.run.call_args
        assert last.args[1] == case.turn.id
        assert HEADING not in json.dumps([last.args[4:6], last.kwargs["messages"]])


def test_read_authority_alone_still_cannot_sample_metadata():
    case = _read_case("empty", can_sample=False)
    case.service.runtime.run.side_effect = [case.reply, PiReply("Read completed", ())]
    _run(case)
    messages = json.dumps(case.service.runtime.run.call_args.kwargs["messages"])
    assert "requiredPermission" in messages and HEADING not in messages


@pytest.fixture
def raw(managed_raw):
    app, auth, profile, manager, session = managed_raw
    ai = app.state.ai_service
    repo = ai.repository
    from schemii.schemii.console.raw_session import now

    del manager.sessions[session["id"]]
    session.update(
        id="raw_" + "a" * 32,
        consoleId="con_" + "b" * 32,
        createdAt=now(),
        lastUsedAt=now(),
    )
    session["raw"].backend_pid = 222
    manager.sessions[session["id"]] = session
    manager.postgres.console_activity = Mock(
        return_value={
            "monitoringAvailable": True,
            "waitEvent": WAIT,
            "blockerPids": [98765],
        }
    )
    chat = repo.create_chat(
        OWNER,
        session["workspaceId"],
        "Console",
        "provider",
        "model",
        AiCapabilities(
            action_modes={
                "console.inspect": "automatic",
                "console.close": "ask",
                "console.cancel": "ask",
            }
        ),
    )
    turn, _ = repo.create_turn(OWNER, chat.id, "Inspect", None, 4, 2, 100)
    ai.runtime = Mock()
    ai.runtime.status.return_value = {
        "providers": [
            {
                "id": "provider",
                "available": True,
                "models": [{"id": "model", "status": "active"}],
            }
        ]
    }
    reply = tool_reply(
        "schemii_raw_console", {"operation": "inspect", "sessionId": session["id"]}
    )
    return SimpleNamespace(
        service=ai,
        repo=repo,
        manager=manager,
        session=session,
        chat=chat,
        turn=turn,
        profile=profile,
        auth=auth,
        reply=reply,
    )


@pytest.mark.parametrize("legacy", [True, False])
@pytest.mark.parametrize("change", ["grant", "revision", "raw"])
def test_receipts_only_keep_safe_session_status(raw, monkeypatch, legacy, change):
    case = raw
    key = _key(case)
    name, args = case.reply.tool_calls[0]
    case.proposal = case.service._save_tool_proposal(
        OWNER, case.chat, case.turn.id, name, args
    )
    receipt = _approve(case)
    assert WAIT in receipt.model_dump_json()
    if legacy:
        case.repo.finish_operation(
            *key, receipt.id, status="succeeded", result_summary=receipt.result_summary
        )
    else:
        assert WAIT not in case.repo.get_operation(*key, receipt.id).model_dump_json()
    if change == "raw":
        disable(monkeypatch, TargetOperation.RAW_SESSION)
    else:
        _change(case, change, monkeypatch)
    path = "/ai/chats/" + case.chat.id
    with _client(case) as client:
        for route in (
            "/operations/" + receipt.id,
            "/operations",
            "/activity?view=snapshot",
            "/activity?view=progress",
        ):
            response = client.get(path + route)
            assert response.is_success and receipt.id in response.text
            assert "succeeded" in response.text and case.session["id"] in response.text
            assert (
                WAIT not in response.text
                and "98765" not in response.text
                and "backendPid" not in response.text
            )


def test_automatic_raw_inspection_never_becomes_durable_text(raw):
    raw.service.runtime.run.side_effect = [raw.reply, PiReply(WAIT, ())]
    _run(raw)
    assert WAIT in json.dumps(raw.service.runtime.run.call_args.kwargs["messages"])
    assert WAIT not in raw.repo.list_messages(*_key(raw), 100)[-1].text
    assert raw.service.transient_responses(*_key(raw))[0].text == WAIT


def _draft_case():
    case = _request("get_catalog", "automatic")
    key = _key(case)
    case.service.cancel_turn(*key, case.turn.id)
    case.chat = case.repo.update_chat_policy(
        *key,
        case.chat.revision,
        AiCapabilities(
            action_modes={"workspace.catalog": "automatic", "query.draft": "ask"}
        ),
    )
    case.turn, _ = case.repo.create_turn(*key, "Draft", None, 4, 2, 100)
    case.marker = case.gateway.catalog.fingerprint
    case.service.runtime.run.side_effect = [
        case.reply,
        tool_reply(
            "schemii_open_console",
            {"sql": "SELECT '" + case.marker + "'", "summary": case.marker},
        ),
    ]
    _run(case)
    assert case.repo.get_turn(*key, case.turn.id).status == "waiting_approval"
    case.source, case.proposal = case.repo.list_proposals(*key)
    assert case.marker in _progress(case).proposals[-1].model_dump_json()
    return case


@pytest.mark.parametrize("change", ["grant", "revision", "missing"])
@pytest.mark.parametrize("path", ["snapshot", "approve", "context"])
def test_draft_requires_original_secondary_source_after_restart(
    monkeypatch, change, path
):
    case = _draft_case()
    key = _key(case)
    case.service = AiService(case.repo, case.service.runtime, case.service.services)
    if change == "missing":
        del case.repo._proposals[case.source.id]
    else:
        _change(case, change, monkeypatch)
    if path == "snapshot":
        assert case.marker not in _progress(case).model_dump_json()
        with _client(case) as client:
            assert (
                case.marker
                not in client.get("/ai/chats/" + case.chat.id + "/proposals").text
            )
    elif path == "approve":
        with pytest.raises(AiServiceError):
            _approve(case)
        assert len(case.repo.list_operations(*key)) == 1
    else:
        assert case.marker not in json.dumps(case.service._action_context(*key))


def test_draft_can_still_be_approved_after_restart():
    case = _draft_case()
    case.service = AiService(case.repo, case.service.runtime, case.service.services)
    assert _approve(case).status == "succeeded"
    assert len(case.gateway.resolved_owners) == 1


@pytest.mark.parametrize("source", ["raw", "empty", "failed"])
def test_live_metadata_rechecked_at_stream_and_publication(raw, source, monkeypatch):
    case = raw if source == "raw" else _read_case("empty")
    if source == "failed":
        case.service.services.console.get = Mock(
            side_effect=RuntimeError("private SQL error")
        )
    key = _key(case)
    observed = []

    def respond(*args, **kwargs):
        if case.service.runtime.run.call_count == 1:
            return case.reply
        messages = json.dumps(kwargs["messages"])
        assert "private SQL error" not in messages
        marker = {"raw": WAIT, "empty": HEADING, "failed": "ai_query_failed"}[source]
        assert marker in messages
        kwargs["on_text"](marker)
        assert case.service.stream(*key)["text"] == marker
        assert marker in _progress(case).model_dump_json()
        _change(case, "grant", monkeypatch)
        observed.append((kwargs["is_authorized"](), case.service.stream(*key)))
        assert marker not in _progress(case).model_dump_json()
        return PiReply(marker, ())

    case.service.runtime.run.side_effect = respond
    _run(case)
    assert observed == [(False, {})]
    assert case.repo.get_turn(*key, case.turn.id).status == "failed"
    assert not case.service.transient_responses(*key)


@pytest.mark.parametrize("loss", [False, True])
def test_pending_draft_resume_rechecks_authority_without_publishing_evidence(
    monkeypatch, loss
):
    case = _draft_case()
    key = _key(case)
    source = case.source
    assert case.proposal.source_evidence == (("action", source.id, source.digest),)
    assert source.digest not in case.proposal.model_dump_json()
    assert source.digest not in json.dumps(
        case.repo.proposal_action(*key, case.proposal.id)
    )
    _approve(case)
    runtime = case.service.runtime
    runtime.run.reset_mock()
    runtime.run.side_effect = [PiReply(case.marker, ())]
    case.service = AiService(case.repo, runtime, case.service.services)
    if loss:
        _change(case, "grant", monkeypatch)
    assert case.repo.resume_turn(*key, case.turn.id)
    _run(case)
    if loss:
        runtime.run.assert_not_called()
        assert case.marker not in _progress(case).model_dump_json()
    else:
        runtime.run.assert_called_once()
        call = runtime.run.call_args
        prompt = json.dumps([call.args[4:6], call.kwargs["messages"]])
        assert case.marker in prompt
        assert source.digest not in prompt and "_sourceEvidence" not in prompt
        assert case.service.transient_responses(*key)[0].text == case.marker
    assert case.marker not in case.repo.list_messages(*key, 100)[-1].text


@pytest.mark.parametrize("loss", ["revision", "grant"])
def test_empty_heading_derived_draft_survives_only_with_its_source(monkeypatch, loss):
    case = _read_case("empty")
    key = _key(case)
    case.service.cancel_turn(*key, case.turn.id)
    case.chat = case.repo.update_chat_policy(
        *key,
        case.chat.revision,
        AiCapabilities(
            structured_data_read=True,
            action_modes={"query.read": "automatic", "query.draft": "ask"},
        ),
    )
    case.turn, _ = case.repo.create_turn(*key, "Prepare", None, 4, 2, 100)
    case.service.runtime.run.side_effect = [
        case.reply,
        tool_reply(
            "schemii_open_console", {"sql": "SELECT " + HEADING, "summary": HEADING}
        ),
    ]
    _run(case)
    _, draft = case.repo.list_proposals(*key)
    assert HEADING in _progress(case).model_dump_json()
    case.repo._continuations.clear()
    case.service = AiService(case.repo, case.service.runtime, case.service.services)
    _change(case, loss, monkeypatch)
    assert HEADING not in _progress(case).model_dump_json()
    with pytest.raises(AiServiceError):
        case.service.execute(*key, draft.id, approve(case.chat, draft))
    assert len(case.repo.list_operations(*key)) == 1


def test_raw_plan_access_is_required_through_delivery(raw, monkeypatch):
    from schemii.schemii.console.raw_session import SqlCreate

    key = _key(raw)
    raw.service.cancel_turn(*key, raw.turn.id)
    raw.chat = raw.repo.update_chat_policy(
        *key, raw.chat.revision, AiCapabilities(structured_data_read=True)
    )
    raw.turn, _ = raw.repo.create_turn(*key, "Describe the plan", None, 4, 2, 100)
    body = SqlCreate(sql="EXPLAIN SELECT 1")
    receipt = raw.manager.reserve(raw.session, body)
    raw.manager.run(raw.session, receipt, body)
    assert receipt["status"] == "succeeded"
    receipt["results"][0].update(rows=[], columns=[HEADING])
    raw.service.runtime.run.side_effect = [
        tool_reply(
            "schemii_raw_results",
            {"sessionId": raw.session["id"], "executionId": receipt["id"]},
        ),
        PiReply(HEADING, ()),
    ]
    _run(raw)
    assert HEADING in json.dumps(raw.service.runtime.run.call_args.kwargs["messages"])
    assert raw.service.transient_responses(*key)[0].text == HEADING
    disable(monkeypatch, TargetOperation.EXPLAIN)
    assert not raw.service.transient_responses(*key)
    assert HEADING not in _progress(raw).model_dump_json()


def test_owner_can_close_after_inspection_loses_its_grant(raw, monkeypatch):
    key = _key(raw)
    raw.service.runtime.run.side_effect = [
        raw.reply,
        tool_reply(
            "schemii_raw_console",
            {
                "operation": "close",
                "sessionId": raw.session["id"],
                "expectedRevision": raw.session["revision"],
            },
        ),
    ]
    _run(raw)
    _, raw.proposal = raw.repo.list_proposals(*key)
    assert raw.proposal.source_evidence
    _change(raw, "grant", monkeypatch)
    assert WAIT not in _progress(raw).model_dump_json()
    assert _approve(raw).result_summary["closed"] is True
    assert raw.session["raw"].closed


def test_serialized_proposal_without_its_evidence_cannot_become_a_local_draft():
    from schemii.schemii.ai.repository import (
        AiConflictError,
        PostgresAiRepository,
        stored_action,
    )

    proposal = _draft_case().proposal
    row = proposal.model_dump()
    action = row.pop("details")
    row["action"] = json.loads(
        json.dumps(stored_action(action, proposal.source_evidence))
    )
    restored = PostgresAiRepository._proposal(row)
    assert restored.source_evidence == proposal.source_evidence
    assert restored.details == action
    assert restored.model_dump() == proposal.model_dump()
    del row["action"]["_sourceEvidence"]
    with pytest.raises(AiConflictError):
        PostgresAiRepository._proposal(row)


def test_losing_secondary_grant_during_claim_stops_dispatch(monkeypatch):
    case = _draft_case()
    begin = case.repo.begin_operation

    def claim(*args, **kwargs):
        result = begin(*args, **kwargs)
        _change(case, "grant", monkeypatch)
        return result

    monkeypatch.setattr(case.repo, "begin_operation", claim)
    with pytest.raises(AiServiceError, match="permissions changed"):
        _approve(case)
    assert case.repo.list_operations(*_key(case))[-1].status == "failed"
    assert case.marker not in _progress(case).model_dump_json()


@pytest.mark.parametrize("source", ["read", "raw"])
def test_legacy_live_answer_is_removed_from_history_and_next_prompt(raw, source):
    case = raw if source == "raw" else _read_case("empty")
    key = _key(case)
    case.service.runtime.run.side_effect = [case.reply, PiReply("Answer", ())]
    _run(case)
    # Simulate the text written by the previous server for a zero-row result
    # or an inspection whose result included backend diagnostics.
    saved = case.repo._messages[case.chat.id][-1]
    assert saved.role == "assistant"
    saved.text = HEADING
    assert HEADING not in case.service.messages(*key)[-1].text
    assert HEADING not in _progress(case).model_dump_json()
    case.turn, _ = case.repo.create_turn(*key, "Next", None, 4, 2, 100)
    case.service.runtime.run.side_effect = [PiReply("New answer", ())]
    _run(case)
    call = case.service.runtime.run.call_args
    assert call.args[1] == case.turn.id
    assert HEADING not in json.dumps([call.args[4:6], call.kwargs["messages"]])


@pytest.mark.parametrize("tool", ["schemii_list_read_runs", "schemii_get_read_results"])
def test_read_references_in_a_new_turn_keep_result_authority(tool, monkeypatch):
    case = _read_case("empty")
    key = _key(case)
    case.service.runtime.run.side_effect = [case.reply, PiReply("First result", ())]
    _run(case)
    (run,) = case.repo.list_read_runs(*key)
    case.turn, _ = case.repo.create_turn(*key, "Revisit", None, 4, 2, 100)
    marker = run.id if tool == "schemii_list_read_runs" else HEADING
    args = {} if tool == "schemii_list_read_runs" else {"runIds": [run.id]}
    call = {"type": "toolCall", "id": "read", "name": tool, "arguments": args}
    reply = PiReply(
        "", ((tool, args),), {"role": "assistant", "content": [call]}, ("read",)
    )
    case.service.runtime.run.side_effect = [reply, PiReply(marker, ())]
    _run(case)
    assert marker in json.dumps(case.service.runtime.run.call_args.kwargs["messages"])
    assert marker in [item.text for item in case.service.transient_responses(*key)]
    disable(monkeypatch, TargetOperation.CONSOLE_READ)
    assert not case.service.transient_responses(*key)
    assert marker not in case.service.messages(*key)[-1].text
    assert len(case.service.services.console.requests) == 1


def test_read_run_cannot_borrow_another_operations_proof():
    case = _read_case("empty")
    key = _key(case)
    case.service.runtime.run.side_effect = [case.reply, PiReply("First result", ())]
    _run(case)
    (run,) = case.repo.list_read_runs(*key)
    case.repo._read_runs[run.id].operation_id = "aop_" + "0" * 32
    case.service.services.console.page = Mock()
    with pytest.raises(AiServiceError, match="does not match"):
        case.service.query_result(*key, run.operation_id, None)
    case.service.services.console.page.assert_not_called()
