"""Cross-workspace assistant results must stay bound after the tool returns."""

import json
from unittest.mock import MagicMock

import pytest

from schemii.common.ai.pi import PiReply
from schemii.common.connections.operations import TargetOperation
from schemii.schemii.ai.models import AiCapabilities
from schemii.schemii.ai.repository import PostgresAiRepository
from test_ai_action_continuation import OWNER, _approve, _paused, _request
from test_ai_app_lifecycle import approve
from test_ai_inventory_delivery import INVENTORIES, _change, _client, _extra_profile
from test_ai_read_workflow import tool_reply
from test_assistant_target_operations import disable
from test_schemii_managed_background_connections import _revoke


def _key(case):
    return OWNER, case.chat.id


def _progress(case):
    return case.service.progress(*_key(case), 0, case.chat.revision, True, None, 0)


def _during_picker(case, monkeypatch, change):
    repository = case.service.services.connections._repository
    original = repository.list_for_picker
    waited = []

    def picker(*args):
        rows = original(*args)
        if not waited:
            waited.append(True)
            _change(case, change, monkeypatch)
        return rows

    monkeypatch.setattr(repository, "list_for_picker", picker)
    return waited


@pytest.mark.parametrize("name", INVENTORIES)
@pytest.mark.parametrize("change", ["grant", "revision"])
@pytest.mark.parametrize("path", ["provider", "stream", "progress", "cached"])
def test_inventory_rechecks_selection_after_picker_wait(
    monkeypatch, name, change, path
):
    case = _request(name, "automatic")
    observed = []
    marker = case.profile.name

    def run(*args, **kwargs):
        if case.service.runtime.run.call_count == 1:
            return case.reply
        assert case.profile.id in json.dumps(kwargs["messages"])
        kwargs["on_text"](marker)
        if path != "cached":
            waited = _during_picker(case, monkeypatch, change)
            if path == "provider":
                visible = kwargs["is_authorized"]()
            elif path == "progress":
                visible = bool(_progress(case).stream)
            else:
                visible = bool(case.service.stream(*_key(case)))
            observed.append((waited, visible))
        return PiReply(marker, ())

    case.service.runtime.run.side_effect = run
    case.service.run_turn(*_key(case), case.turn.id)
    if path == "cached":
        assert case.service.transient_responses(*_key(case))[0].text == marker
        waited = _during_picker(case, monkeypatch, change)
        observed.append((waited, bool(case.service.transient_responses(*_key(case)))))
    assert observed == [([True], False)]
    assert not case.gateway.resolved_owners


@pytest.mark.parametrize("change", ["grant", "revision", "generation"])
@pytest.mark.parametrize("path", ["automatic", "approved", "prior"])
def test_secondary_stream_checks_the_same_source_as_the_provider(
    monkeypatch, change, path
):
    case = _request("get_catalog", "automatic") if path == "automatic" else _paused()
    key = _key(case)
    if path != "automatic":
        receipt = _approve(case)
        if path == "prior":
            case.repo.save_continuation(
                *key, case.turn.id, {"usedOperationIds": [receipt.id], "toolRounds": 2}
            )
        assert case.repo.resume_turn(*key, case.turn.id)
    marker = case.gateway.catalog.fingerprint
    seen = []

    def run(*args, **kwargs):
        if path == "automatic" and case.service.runtime.run.call_count == 1:
            return case.reply
        assert marker in json.dumps(kwargs["messages"])
        kwargs["on_text"](marker)
        for changed in (False, True):
            if changed:
                _change(case, change, monkeypatch)
            stream = case.service.stream(*key)
            page = _progress(case)
            seen.append(
                (
                    kwargs["is_authorized"](),
                    stream.get("text"),
                    page.stream and page.stream.text,
                )
            )
        return PiReply(marker, ())

    case.service.runtime.run.side_effect = run
    case.service.run_turn(*key, case.turn.id)
    assert seen == [(True, marker, marker), (False, None, None)]
    assert case.repo.get_turn(*key, case.turn.id).error_code == "permission_changed"
    assert len(case.gateway.resolved_owners) == 1


@pytest.mark.parametrize(
    "change", ["grant", "revision", "permission", "legacy", "missing"]
)
def test_receipt_routes_and_snapshot_withhold_unverifiable_catalog(monkeypatch, change):
    case = _paused()
    operation = _approve(case)
    path = f"/ai/chats/{case.chat.id}"
    marker = case.gateway.catalog.fingerprint
    with _client(case) as client:

        def read():
            single = client.get(f"{path}/operations/{operation.id}").json()
            (listed,) = client.get(f"{path}/operations").json()["operations"]
            snapshot = client.get(f"{path}/activity?view=snapshot").json()
            assert single == listed
            assert single["id"] == operation.id and single["status"] == "succeeded"
            assert snapshot["operations"][0]["id"] == operation.id
            return single, snapshot

        assert all(marker in json.dumps(item) for item in read())
        if change == "legacy":
            owner, proposal, action = case.repo._proposals[case.proposal.id]
            case.repo._proposals[proposal.id] = (
                owner,
                proposal.model_copy(update={"digest": "0" * 64}),
                action,
            )
        elif change == "missing":
            del case.repo._proposals[case.proposal.id]
        elif change == "permission":
            case.repo.update_chat_policy(
                *_key(case), case.chat.revision, AiCapabilities()
            )
        else:
            _change(case, change, monkeypatch)
        single, snapshot = read()
        assert marker not in json.dumps([single, snapshot])
        assert case.target.id not in json.dumps(snapshot)
        assert case.profile.id not in json.dumps(snapshot)
    assert case.repo.get_operation(*_key(case), operation.id) == operation
    assert len(case.gateway.resolved_owners) == 1


@pytest.mark.parametrize("change", ["grant", "revision"])
@pytest.mark.parametrize("batch", [False, True])
def test_approval_rechecks_catalog_after_continuation_wait(monkeypatch, change, batch):
    case = _paused()
    ready = case.service.ready_continuation

    def wait(*args):
        _change(case, change, monkeypatch)
        return ready(*args)

    monkeypatch.setattr(case.service, "ready_continuation", wait)
    path = f"/ai/chats/{case.chat.id}"
    body = approve(case.chat, case.proposal).model_dump(by_alias=True)
    with _client(case) as client:
        if batch:
            response = client.post(
                f"{path}/proposal-batch/executions",
                json={"items": [dict(body, proposalId=case.proposal.id)]},
            )
            (result,) = response.json()["operations"]
        else:
            response = client.post(
                f"{path}/proposals/{case.proposal.id}/executions", json=body
            )
            result = response.json()
    assert response.is_success and result["status"] == "succeeded"
    assert case.gateway.catalog.fingerprint not in response.text
    assert len(case.gateway.resolved_owners) == 1


@pytest.mark.parametrize("change", ["grant", "revision", "generation"])
@pytest.mark.parametrize("action", ["get_catalog", "get_connection", "get_workspace"])
def test_secondary_answers_are_temporary_and_not_in_next_prompt(
    monkeypatch, action, change
):
    case = _request(action, "automatic")
    marker = (
        case.gateway.catalog.fingerprint
        if action == "get_catalog"
        else case.profile.name
    )
    args = (
        {"connectionId": case.profile.id}
        if action == "get_connection"
        else {"workspaceId": case.target.id}
    )
    reply = tool_reply("schemii_app_action", {"operation": action, "args": args})
    key = _key(case)
    case.service.runtime.run.side_effect = [
        reply,
        PiReply(marker, ()),
        PiReply("Fresh", ()),
    ]
    case.service.run_turn(*key, case.turn.id)
    assert marker in json.dumps(case.service.runtime.run.call_args.kwargs["messages"])
    assert marker not in case.repo.list_messages(*key, 100)[-1].text
    assert case.service.transient_responses(*key)[0].text == marker
    assert _progress(case).responses[0].text == marker
    _change(case, change, monkeypatch)
    assert not case.service.transient_responses(*key)
    assert marker not in _progress(case).model_dump_json()
    again, _ = case.repo.create_turn(*key, "Continue", None, 4, 2, 100)
    case.service.run_turn(*key, again.id)
    last = case.service.runtime.run.call_args
    assert last.args[1] == again.id
    assert marker not in json.dumps([last.args[4:6], last.kwargs["messages"]])


def test_legacy_saved_catalog_answer_is_withheld_from_history_and_provider():
    case = _paused()
    _approve(case)
    key = _key(case)
    marker = case.gateway.catalog.fingerprint
    assert case.repo.resume_turn(*key, case.turn.id)
    case.repo.finish_turn(*key, case.turn.id, marker)
    with _client(case) as client:
        response = client.get(f"/ai/chats/{case.chat.id}/messages")
        assert response.is_success and marker not in response.text
    assert marker not in _progress(case).messages[-1].text
    again, _ = case.repo.create_turn(*key, "Continue", None, 4, 2, 100)
    case.service.run_turn(*key, again.id)
    assert marker not in case.service.runtime.run.call_args.args[4]


@pytest.mark.parametrize("changed", ["first", "last"])
def test_each_source_remains_required_after_two_actions(monkeypatch, changed):
    case = _request("get_connection", "automatic")
    other = _extra_profile(case)
    profiles = [case.profile, other] if changed == "first" else [other, case.profile]
    replies = [
        tool_reply(
            "schemii_app_action",
            {"operation": "get_connection", "args": {"connectionId": item.id}},
        )
        for item in profiles
    ]
    key = _key(case)
    case.service.runtime.run.side_effect = [*replies, PiReply("Both profiles", ())]
    case.service.run_turn(*key, case.turn.id)
    request = json.dumps(case.service.runtime.run.call_args.kwargs["messages"])
    assert all(item.id in request for item in profiles)
    assert case.service.transient_responses(*key)[0].text == "Both profiles"
    _change(case, "grant", monkeypatch)
    assert not case.service.transient_responses(*key)
    page = _progress(case)
    assert case.profile.id not in page.model_dump_json()
    assert other.id in page.model_dump_json()
    assert not page.responses


@pytest.mark.parametrize("change", ["grant", "revision"])
def test_publication_wait_cannot_expose_finished_catalog(monkeypatch, change):
    case = _paused()
    original = case.repo.finish_operation

    def finish(*args, **kwargs):
        item = original(*args, **kwargs)
        _change(case, change, monkeypatch)
        return item

    monkeypatch.setattr(case.repo, "finish_operation", finish)
    receipt = _approve(case)
    assert receipt.status == "succeeded" and receipt.result_summary is None
    assert (
        case.gateway.catalog.fingerprint
        in case.repo.get_operation(*_key(case), receipt.id).model_dump_json()
    )
    assert len(case.gateway.resolved_owners) == 1


def test_local_workspace_answer_remains_in_durable_history():
    case = _request("get_workspace", "automatic")
    key = _key(case)
    case.service.runtime.run.side_effect = [case.reply, PiReply("Local workspace", ())]
    case.service.run_turn(*key, case.turn.id)
    assert not case.service.transient_responses(*key)
    assert _progress(case).messages[-1].text == "Local workspace"
    with _client(case) as client:
        page = client.get(f"/ai/chats/{case.chat.id}/messages").json()
    assert page["messages"][-1]["text"] == "Local workspace"


def test_single_receipt_reads_only_its_own_review(monkeypatch):
    case = _paused()
    receipt = _approve(case)

    def unrelated(*args, **kwargs):
        raise AssertionError("A single receipt must not enumerate unrelated proposals")

    monkeypatch.setattr(case.repo, "list_proposals", unrelated)
    with _client(case) as client:
        response = client.get(f"/ai/chats/{case.chat.id}/operations/{receipt.id}")
    assert response.is_success and case.gateway.catalog.fingerprint in response.text


@pytest.mark.parametrize("batch", [False, True])
def test_current_approval_delivers_catalog_and_bound_answer_once(batch):
    case = _paused()
    path = f"/ai/chats/{case.chat.id}"
    marker = case.gateway.catalog.fingerprint
    case.service.runtime.run.return_value = PiReply(marker, ())
    body = approve(case.chat, case.proposal).model_dump(by_alias=True)
    with _client(case) as client:
        if batch:
            response = client.post(
                f"{path}/proposal-batch/executions",
                json={"items": [dict(body, proposalId=case.proposal.id)]},
            )
        else:
            response = client.post(
                f"{path}/proposals/{case.proposal.id}/executions", json=body
            )
        assert response.is_success and marker in response.text
        assert marker in client.get(f"{path}/transient-responses").text
        assert marker not in client.get(f"{path}/messages").text
    case.service.runtime.run.assert_called_once()
    assert marker in json.dumps(case.service.runtime.run.call_args.kwargs["messages"])
    assert len(case.gateway.resolved_owners) == 1


@pytest.mark.parametrize("change", ["grant", "revision"])
def test_final_answer_rechecks_source_after_response_preparation(monkeypatch, change):
    case = _request("get_catalog", "automatic")
    marker = case.gateway.catalog.fingerprint
    bounded = case.service._bounded_response

    def prepare(text):
        _change(case, change, monkeypatch)
        return bounded(text)

    monkeypatch.setattr(case.service, "_bounded_response", prepare)
    case.service.runtime.run.side_effect = [case.reply, PiReply(marker, ())]
    case.service.run_turn(*_key(case), case.turn.id)
    assert (
        case.repo.get_turn(*_key(case), case.turn.id).error_code == "permission_changed"
    )
    assert not case.service.transient_responses(*_key(case))
    assert marker not in _progress(case).model_dump_json()


@pytest.mark.parametrize("change", ["grant", "revision"])
def test_picker_wait_cannot_leave_an_earlier_profile_answer_visible(
    monkeypatch, change
):
    case = _request("get_connection", "automatic")
    key = _key(case)
    case.service.runtime.run.side_effect = [
        tool_reply(
            "schemii_app_action",
            {"operation": "get_connection", "args": {"connectionId": case.profile.id}},
        ),
        PiReply("Profile answer", ()),
        tool_reply("schemii_app_action", {"operation": "list_connections", "args": {}}),
        PiReply("Inventory answer", ()),
    ]
    case.service.run_turn(*key, case.turn.id)
    again, _ = case.repo.create_turn(*key, "List", None, 4, 2, 100)
    case.service.run_turn(*key, again.id)
    assert [r.text for r in case.service.transient_responses(*key)] == [
        "Profile answer",
        "Inventory answer",
    ]
    waited = _during_picker(case, monkeypatch, change)
    assert not case.service.transient_responses(*key)
    assert waited


def test_dismissal_does_not_return_a_revoked_destination():
    case = _paused()
    _revoke(case.auth)
    with _client(case) as client:
        result = client.delete(f"/ai/chats/{case.chat.id}/proposals/{case.proposal.id}")
    assert result.is_success and result.json()["status"] == "dismissed"
    assert case.target.id not in result.text
    assert not case.gateway.resolved_owners


def test_both_inventory_kinds_share_one_picker_at_delivery(monkeypatch):
    case = _request("list_connections", "automatic")
    key = _key(case)
    case.chat = case.repo.update_chat_policy(
        *key,
        case.chat.revision,
        AiCapabilities(
            action_modes={
                "connection.inspect": "automatic",
                "workspace.list": "automatic",
            }
        ),
    )
    case.service.runtime.run.side_effect = [
        case.reply,
        PiReply("Connections", ()),
        tool_reply("schemii_app_action", {"operation": "list_workspaces", "args": {}}),
        PiReply("Workspaces", ()),
    ]
    # Use a fresh turn under the combined policy for each answer.
    case.service.cancel_turn(*key, case.turn.id)
    for prompt in ("Connections", "Workspaces"):
        turn, _ = case.repo.create_turn(*key, prompt, None, 4, 2, 100)
        case.service.run_turn(*key, turn.id)
    repository = case.service.services.connections._repository
    picker = repository.list_for_picker
    reads = []

    def read(*args):
        reads.append(True)
        return picker(*args)

    monkeypatch.setattr(repository, "list_for_picker", read)
    assert [r.text for r in case.service.transient_responses(*key)] == [
        "Connections",
        "Workspaces",
    ]
    assert len(reads) == 1


@pytest.mark.parametrize(
    "kind, required",
    [
        ("migration_review", TargetOperation.MIGRATION_REVIEW),
        ("sql_write", TargetOperation.AI_WRITE),
    ],
)
def test_bound_receipts_require_specific_operation_through_delivery(
    monkeypatch, kind, required
):
    case = _paused(kind)
    key = _key(case)
    # Exercise historical delivery without dispatching a migration or SQL.
    receipt = case.repo.create_operation(*key, case.proposal.id, kind)
    case.repo.finish_operation(
        *key,
        receipt.id,
        status="succeeded",
        resource_id="private_resource",
        result_summary={"detail": "private_outcome"},
    )
    assert case.repo.resume_turn(*key, case.turn.id)
    case.service.runtime.run.return_value = PiReply("private_answer", ())
    case.service.run_turn(*key, case.turn.id)
    page = _progress(case)
    assert page.responses[0].text == "private_answer"
    assert page.operations[0].result_summary["detail"] == "private_outcome"
    disable(monkeypatch, required)
    page = _progress(case)
    assert not page.responses and "private_" not in page.model_dump_json()
    assert page.operations[0].status == "succeeded"
    assert not case.gateway.resolved_owners


def test_retained_proposal_lookup_does_not_persist_expiry():
    connection = MagicMock()
    connection.__enter__.return_value = connection
    cursor = connection.cursor.return_value.__enter__.return_value
    repo = PostgresAiRepository(lambda: connection)
    assert repo.list_proposals(OWNER, "chat", persist_expiry=False) == []
    cursor.execute.assert_called_once()
    sql, params = cursor.execute.call_args.args
    assert sql.lstrip().startswith("SELECT") and params == (OWNER, "chat")
