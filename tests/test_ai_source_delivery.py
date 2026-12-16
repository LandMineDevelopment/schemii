"""Delivery must check every disclosed source at the same metadata boundary."""

import json

import pytest

from schemii.common.ai.pi import PiReply
from schemii.common.connections.operations import TargetOperation
from schemii.schemii.ai.models import AiCapabilities
from schemii.schemii.ai.source_decision import current_targets
from test_ai_action_continuation import OWNER, _approve, _request
from test_ai_app_lifecycle import approve
from test_ai_inventory_delivery import _change, _client, _extra_profile
from test_ai_read_workflow import tool_reply
from test_ai_secondary_delivery import _key, _progress
from test_assistant_target_operations import disable


def _attached(*, live=True, modes=None):
    case = _request("migration_review")
    case.chat = case.repo.create_chat(
        OWNER,
        case.target.id,
        "Inspect",
        "provider",
        "model",
        AiCapabilities(live_catalog=live, action_modes=modes),
    )
    case.turn, _ = case.repo.create_turn(*_key(case), "Inspect", None, 4, 2, 100)
    return case


def _run(case):
    case.service.run_turn(*_key(case), case.turn.id)


def _connection(profile):
    return tool_reply(
        "schemii_app_action",
        {"operation": "get_connection", "args": {"connectionId": profile.id}},
    )


def _during_other_lookup(case, monkeypatch, other, change):
    repo = case.service.services.connections._repository
    get = repo.get
    waited = []

    def during(owner, key):
        profile = get(owner, key)
        if key == other.id and not waited:
            waited.append(True)
            _change(case, change, monkeypatch)
        return profile

    monkeypatch.setattr(repo, "get", during)
    return waited


@pytest.mark.parametrize("change", ["grant", "revision", "inspection"])
def test_implicit_catalog_stays_out_of_history_and_followup(monkeypatch, change):
    case = _attached()
    key = _key(case)
    marker = case.gateway.catalog.fingerprint
    case.service.runtime.run.return_value = PiReply(marker, ())
    _run(case)
    assert marker in case.service.runtime.run.call_args.args[4]
    assert marker not in case.repo.list_messages(*key, 100)[-1].text
    assert case.service.transient_responses(*key)[0].text == marker
    assert _progress(case).responses[0].text == marker
    if change == "inspection":
        disable(monkeypatch, TargetOperation.INSPECT_CATALOG)
    else:
        _change(case, change, monkeypatch)
    assert not case.service.transient_responses(*key)
    assert marker not in _progress(case).model_dump_json()
    assert marker not in case.service.messages(*key)[-1].text
    if change == "revision":
        case.repo.update_chat_policy(*key, case.chat.revision, AiCapabilities())
        case.turn, _ = case.repo.create_turn(*key, "Again", None, 4, 2, 100)
        case.service.runtime.run.return_value = PiReply("Saved design", ())
        _run(case)
        assert case.service.runtime.run.call_count == 2
        assert marker not in case.service.runtime.run.call_args.args[4]
        assert case.service.messages(*key)[-1].text == "Saved design"


def test_saved_design_on_attached_workspace_remains_durable(monkeypatch):
    case = _attached(live=False)
    case.service.runtime.run.return_value = PiReply("Saved design", ())
    _run(case)
    assert not case.gateway.resolved_owners
    _change(case, "grant", monkeypatch)
    assert _progress(case).messages[-1].text == "Saved design"
    assert not case.service.transient_responses(*_key(case))


@pytest.mark.parametrize("change", ["grant", "revision"])
@pytest.mark.parametrize(
    "path", ["provider", "stream", "progress", "snapshot", "cached", "receipts"]
)
def test_earlier_action_cannot_survive_later_wait(monkeypatch, change, path):
    case = _request("get_connection", "automatic")
    other = _extra_profile(case)
    key = _key(case)
    seen = []
    marker = "Two profiles"

    def run(*args, **kwargs):
        index = case.service.runtime.run.call_count
        if index <= 2:
            return _connection(case.profile if index == 1 else other)
        assert all(
            p.id in json.dumps(kwargs["messages"]) for p in (case.profile, other)
        )
        kwargs["on_text"](marker)
        if path in {"provider", "stream", "progress"}:
            waited = _during_other_lookup(case, monkeypatch, other, change)
            if path == "provider":
                visible = kwargs["is_authorized"]()
            elif path == "stream":
                visible = bool(case.service.stream(*key))
            else:
                visible = bool(_progress(case).stream)
            seen.append((waited, visible))
        return PiReply(marker, ())

    case.service.runtime.run.side_effect = run
    _run(case)
    if path in {"provider", "stream", "progress"}:
        assert seen == [([True], False)]
        return
    assert case.service.transient_responses(*key)[0].text == marker
    waited = _during_other_lookup(case, monkeypatch, other, change)
    if path == "cached":
        assert not case.service.transient_responses(*key)
    else:
        if path == "snapshot":
            document = _progress(case).model_dump_json()
            assert marker not in document
        else:
            operations = case.service.visible_operations(
                *key, case.repo.list_operations(*key)
            )
            document = "".join(op.model_dump_json() for op in operations)
        assert case.profile.id not in document
        assert other.id in document
    assert waited


@pytest.mark.parametrize("primary", ["attached", "implicit", "inventory", "direct"])
@pytest.mark.parametrize("change", ["grant", "revision"])
def test_mixed_sources_share_the_final_decision(monkeypatch, primary, change):
    case = _attached(
        live=primary == "implicit",
        modes={"connection.inspect": "automatic", "query.browse": "automatic"},
    )
    other = _extra_profile(case)
    seen = []
    replies = [_connection(other)]
    if primary == "inventory":
        replies.insert(
            0,
            tool_reply(
                "schemii_app_action", {"operation": "list_connections", "args": {}}
            ),
        )
    if primary == "direct":
        replies.insert(0, tool_reply("schemii_list_relations", {"pageSize": 10}))

    def run(*args, **kwargs):
        if replies:
            return replies.pop(0)
        seen.append(json.dumps([args[4], kwargs["messages"]]))
        waited = _during_other_lookup(case, monkeypatch, other, change)
        seen.append((waited, kwargs["is_authorized"]()))
        return PiReply("Mixed", ())

    case.service.runtime.run.side_effect = run
    _run(case)
    assert other.id in seen[0]
    assert {
        "attached": "connectionAttached",
        "implicit": case.gateway.catalog.fingerprint,
        "inventory": case.profile.id,
        "direct": "items",
    }[primary] in seen[0]
    assert seen[1:] == [([True], False)]


def test_approval_resume_tracks_live_context(monkeypatch):
    case = _attached(modes={"console.settings.read": "ask"})
    key = _key(case)
    marker = case.gateway.catalog.fingerprint
    case.service.runtime.run.side_effect = [
        tool_reply(
            "schemii_app_action", {"operation": "get_console_settings", "args": {}}
        ),
        PiReply(marker, ()),
    ]
    _run(case)
    (case.proposal,) = case.repo.list_proposals(*key)
    assert _approve(case).status == "succeeded"
    assert case.repo.resume_turn(*key, case.turn.id)
    _run(case)
    assert case.service.runtime.run.call_count == 2
    assert marker not in case.repo.list_messages(*key, 100)[-1].text
    assert case.service.transient_responses(*key)[0].text == marker
    _change(case, "grant", monkeypatch)
    assert not case.service.transient_responses(*key)


@pytest.mark.parametrize("change", ["grant", "revision", "generation"])
def test_live_context_cannot_rebind_across_approval(monkeypatch, change):
    case = _attached(modes={"console.settings.read": "ask"})
    key = _key(case)
    case.service.runtime.run.side_effect = [
        tool_reply(
            "schemii_app_action", {"operation": "get_console_settings", "args": {}}
        ),
        PiReply("Unexpected continuation", ()),
    ]
    _run(case)
    (case.proposal,) = case.repo.list_proposals(*key)
    receipt = _approve(case)
    assert receipt.status == "succeeded"
    assert case.repo.resume_turn(*key, case.turn.id)
    _change(case, change, monkeypatch)
    _run(case)
    assert case.service.runtime.run.call_count == 1
    assert len(case.gateway.resolved_owners) == 1
    assert not case.service.transient_responses(*key)
    assert case.repo.get_operation(*key, receipt.id) == receipt


@pytest.mark.parametrize("change", ["grant", "revision", "inspection"])
def test_direct_tool_alone_requires_live_access_through_delivery(monkeypatch, change):
    case = _attached(live=False, modes={"query.browse": "automatic"})
    key = _key(case)
    case.service.runtime.run.side_effect = [
        tool_reply("schemii_list_relations", {"pageSize": 10}),
        PiReply("Relation items", ()),
    ]
    _run(case)
    assert "items" in json.dumps(case.service.runtime.run.call_args.kwargs["messages"])
    assert "Relation items" not in case.repo.list_messages(*key, 100)[-1].text
    assert _progress(case).responses[0].text == "Relation items"
    if change == "inspection":
        disable(monkeypatch, TargetOperation.INSPECT_CATALOG)
    else:
        _change(case, change, monkeypatch)
    assert not case.service.transient_responses(*key)
    assert not _progress(case).responses


def test_memory_decision_locks_profiles_before_auth_and_releases_before_policy(
    monkeypatch,
):
    case = _request("get_connection")
    connections = case.service.services.connections
    binding = case.service.connection_access.check_operation(
        OWNER, case.profile.id, TargetOperation.AI_READ
    )
    held = []
    order = []

    class ObservedLock:
        def __init__(self, lock, name):
            self.lock = lock
            self.name = name

        def __enter__(self):
            self.lock.acquire()
            order.append(self.name)
            held.append(self.name)

        def __exit__(self, *args):
            self.lock.release()
            assert held.pop() == self.name

    repo = connections._repository
    store = case.auth.store
    monkeypatch.setattr(repo, "_lock", ObservedLock(repo._lock, "profile"))
    monkeypatch.setattr(store, "lock", ObservedLock(store.lock, "auth"))
    check = connections.check_profile_operation

    def policy(*args):
        assert not held
        return check(*args)

    monkeypatch.setattr(connections, "check_profile_operation", policy)
    assert current_targets(connections, OWNER, [binding]) == {
        binding: case.profile.created_at
    }
    assert order[:2] == ["profile", "auth"]
    assert not held


@pytest.mark.parametrize("change", ["grant", "revision"])
@pytest.mark.parametrize("name", ["list_workspaces", "list_connections"])
def test_snapshot_checks_earlier_inventory_and_later_action_together(
    monkeypatch, change, name
):
    case = _request("get_connection", "automatic")
    other = _extra_profile(case)
    key = _key(case)
    case.service.cancel_turn(*key, case.turn.id)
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
        tool_reply("schemii_app_action", {"operation": name, "args": {}}),
        PiReply("Inventory", ()),
        _connection(other),
        PiReply("Personal", ()),
    ]
    for prompt in ("List", "Private"):
        case.turn, _ = case.repo.create_turn(*key, prompt, None, 4, 2, 100)
        _run(case)
    assert [r.text for r in _progress(case).responses] == ["Inventory", "Personal"]
    waited = _during_other_lookup(case, monkeypatch, other, change)
    page = _progress(case)
    assert waited
    assert [r.text for r in page.responses] == ["Personal"]
    assert case.profile.id not in page.model_dump_json()
    assert other.id in page.model_dump_json()


@pytest.mark.parametrize("change", ["grant", "revision"])
def test_resumed_provider_rechecks_prior_and_new_approvals(monkeypatch, change):
    case = _request("get_connection", "ask")
    key = _key(case)
    other = _extra_profile(case)
    case.service.runtime.run.return_value = _connection(case.profile)
    _run(case)
    (case.proposal,) = case.repo.list_proposals(*key)
    receipt = _approve(case)
    assert case.repo.resume_turn(*key, case.turn.id)
    case.service.runtime.run.return_value = _connection(other)
    _run(case)
    case.proposal = case.repo.list_proposals(*key)[-1]
    second = _approve(case)
    assert case.repo.resume_turn(*key, case.turn.id)
    seen = []

    def deliver(*args, **kwargs):
        seen.append(json.dumps([args[5], kwargs["messages"]]))
        waited = _during_other_lookup(case, monkeypatch, other, change)
        seen.append((waited, kwargs["is_authorized"]()))
        return PiReply("Do not use", ())

    case.service.runtime.run.side_effect = deliver
    _run(case)
    assert case.profile.id in seen[0] and other.id in seen[0]
    assert seen[1:] == [([True], False)]
    assert case.repo.get_operation(*key, receipt.id) == receipt
    assert case.repo.get_operation(*key, second.id) == second
    assert not case.service.transient_responses(*key)


@pytest.mark.parametrize("change", ["grant", "revision"])
def test_single_approval_rechecks_after_final_profile_wait(monkeypatch, change):
    case = _request("get_connection")
    case.service.runtime.run.return_value = _connection(case.profile)
    _run(case)
    key = _key(case)
    (proposal,) = case.repo.list_proposals(*key)
    ready = case.service.ready_continuation
    waited = []

    def resume(*args):
        turn = ready(*args)
        waited.append(_during_other_lookup(case, monkeypatch, case.profile, change))
        return turn

    monkeypatch.setattr(case.service, "ready_continuation", resume)
    case.service.runtime.run.return_value = PiReply("Done", ())
    with _client(case) as client:
        response = client.post(
            f"/ai/chats/{case.chat.id}/proposals/{proposal.id}/executions",
            json=approve(case.chat, proposal).model_dump(by_alias=True),
        )
    assert waited == [[True]]
    assert response.is_success and response.json()["status"] == "succeeded"
    assert case.profile.id not in response.text
    (receipt,) = case.repo.list_operations(*key)
    assert case.profile.id in receipt.model_dump_json()
