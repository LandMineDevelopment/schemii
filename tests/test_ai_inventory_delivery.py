"""Provider and API delivery of assistant connection and workspace inventories."""

import json
from dataclasses import replace
from datetime import timedelta
from unittest.mock import Mock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from schemii.common.ai.pi import PiReply
from schemii.common.api.errors import ApiProblem
from schemii.common.connections.models import (
    PostgresConnectionCreate,
    PostgresConnectionUpdate,
)
from schemii.common.connections.operations import TargetOperation
from schemii.common.metadata.models import Principal, get_current_principal
from schemii.schemii.ai import routes
from schemii.schemii.ai.app_actions import action_target
from schemii.schemii.ai.service import AiServiceError
from schemii.schemii.workspaces.models import WorkspaceCreateRecord
from test_ai_action_continuation import OWNER, _approve, _paused, _request, _resume
from test_ai_app_lifecycle import approve
from test_ai_read_workflow import tool_reply
from test_assistant_target_operations import change_generation, disable
from test_schemii_managed_background_connections import _revoke


INVENTORIES = ["list_connections", "list_workspaces"]


def _client(case):
    app = FastAPI()
    app.include_router(routes.router)
    app.state.ai_service = case.service
    app.dependency_overrides[get_current_principal] = lambda: Principal(
        user_id=OWNER, authentication_source="local_prototype"
    )
    return TestClient(app)


def _extra_profile(case):
    return case.service.services.connections.create(
        OWNER,
        PostgresConnectionCreate(
            name=case.profile.name,
            host="personal",
            database="reports",
            username="reader",
        ),
    )


def _change(case, change, monkeypatch):
    connections = case.service.services.connections
    profile = case.profile
    if change == "grant":
        _revoke(case.auth)
    elif change == "revision":
        connections.update_schemii_owned(
            profile.id,
            PostgresConnectionUpdate(
                expected_revision=profile.revision, name=profile.name
            ),
        )
    elif change == "generation":
        change_generation(monkeypatch)
    elif change == "unsupported":
        disable(monkeypatch, TargetOperation.AI_READ)
    elif change == "membership":
        with case.auth.store.transaction(write=True) as state:
            state["roles"]["readers"]["user_ids"] = []
    elif change == "workspace":
        case.service.services.workspaces.create(
            OWNER, WorkspaceCreateRecord(name="Another design")
        )
    elif change == "added":
        _extra_profile(case)
    else:
        # Reproduce a dropped or replaced profile under the original key.
        records = connections._repository._records[profile.owner_id]
        record = records.pop(profile.id)
        if change == "recreated":
            created = profile.created_at + timedelta(seconds=1)
            replacement = profile.model_copy(
                update={"created_at": created, "updated_at": created}
            )
            record.profile = replacement
            records[profile.id] = record
        elif change == "shadowed":
            private = _extra_profile(case)
            personal = connections._repository._records[OWNER].pop(private.id)
            personal.profile = private.model_copy(update={"id": profile.id})
            connections._repository._records[OWNER][profile.id] = personal
        else:
            assert change == "absent"


@pytest.mark.parametrize("name", INVENTORIES)
@pytest.mark.parametrize(
    "change",
    [
        "grant",
        "revision",
        "generation",
        "membership",
        "unsupported",
        "absent",
        "recreated",
        "shadowed",
    ],
)
def test_automatic_result_cannot_cross_a_changed_selection(monkeypatch, name, change):
    case = _request(name, "automatic")
    _extra_profile(case)
    execute = case.service.execute
    observed = []

    def change_after_return(*args, **kwargs):
        operation = execute(*args, **kwargs)
        observed.append(operation.result_summary)
        _change(case, change, monkeypatch)
        return operation

    monkeypatch.setattr(case.service, "execute", change_after_return)
    case.service.runtime.run.side_effect = [case.reply, PiReply("done", ())]
    key = OWNER, case.chat.id, case.turn.id
    case.service.run_turn(*key)
    assert case.profile.id in json.dumps(observed)
    assert len(observed[0][name.removeprefix("list_")]) == 2
    case.service.runtime.run.assert_called_once()
    assert case.repo.get_turn(*key).error_code == "permission_changed"
    assert not case.gateway.resolved_owners


@pytest.mark.parametrize(
    "name,change",
    [
        ("list_connections", "added"),
        ("list_workspaces", "workspace"),
        ("list_workspaces", "revision"),
        ("list_connections", "grant"),
    ],
)
def test_approval_cannot_substitute_a_new_selection(monkeypatch, name, change):
    case = _paused(name)
    _change(case, change, monkeypatch)
    with pytest.raises((ApiProblem, AiServiceError)) as error:
        _approve(case)
    assert error.value.code == "target_changed"
    assert not case.repo.list_operations(OWNER, case.chat.id)


@pytest.mark.parametrize("name", INVENTORIES)
@pytest.mark.parametrize("prior", [True, False])
@pytest.mark.parametrize("change", [None, "grant", "generation", "revision"])
def test_resume_discloses_only_the_original_reviewed_selection(
    monkeypatch, name, prior, change
):
    case = _paused(name)
    operation = _approve(case)
    assert case.profile.id in json.dumps(operation.result_summary)
    stored = case.repo.get_operation(OWNER, case.chat.id, operation.id)
    assert case.profile.id not in stored.model_dump_json()
    assert case.profile.id not in case.proposal.model_dump_json()
    if change:
        _change(case, change, monkeypatch)
    request, arguments, receipt = _resume(case, operation if prior else None)
    assert receipt["operationId"] == operation.id
    if change:
        assert case.profile.id not in request and case.profile.name not in request
        assert not arguments and "outcome" not in receipt
    else:
        assert receipt["outcome"] == operation.result_summary
        if not prior:
            assert arguments == case.proposal.details
    assert case.repo.list_operations(OWNER, case.chat.id) == [stored]


@pytest.mark.parametrize("name", INVENTORIES)
@pytest.mark.parametrize("legacy", [False, True])
def test_inventory_receipts_are_safe_in_single_list_and_progress(name, legacy):
    case = _paused(name)
    operation = _approve(case)
    if legacy:
        case.repo.finish_operation(
            OWNER,
            case.chat.id,
            operation.id,
            status="succeeded",
            result_summary=operation.result_summary,
        )
    _revoke(case.auth)
    path = f"/ai/chats/{case.chat.id}"
    with _client(case) as client:
        single = client.get(f"{path}/operations/{operation.id}").json()
        (listed,) = client.get(f"{path}/operations").json()["operations"]
        page = client.get(f"{path}/activity?view=snapshot").json()
    assert single == listed
    assert single["id"] == operation.id and single["status"] == "succeeded"
    assert page["operations"][0]["id"] == operation.id
    assert case.profile.id not in json.dumps([single, page])


@pytest.mark.parametrize("name", INVENTORIES)
def test_repeated_provider_round_rechecks_after_an_unrelated_tool(monkeypatch, name):
    case = _request(name, "automatic")
    settings = case.service.services.console.settings

    def revoke(owner):
        _revoke(case.auth)
        return settings(owner)

    monkeypatch.setattr(case.service.services.console, "settings", revoke)
    case.service.runtime.run.side_effect = [
        case.reply,
        tool_reply(
            "schemii_app_action", {"operation": "get_console_settings", "args": {}}
        ),
        PiReply("stale", ()),
    ]
    case.service.run_turn(OWNER, case.chat.id, case.turn.id)
    calls = case.service.runtime.run.call_args_list
    assert len(calls) == 2
    assert case.profile.id in json.dumps(calls[1].kwargs["messages"])
    assert len(case.repo.list_operations(OWNER, case.chat.id)) == 2


@pytest.mark.parametrize("name", INVENTORIES)
def test_authorized_inventory_reply_is_transient_and_bound(name):
    case = _request(name, "automatic")
    private = _extra_profile(case)
    case.service.runtime.run.side_effect = [case.reply, PiReply(case.profile.name, ())]
    case.service.run_turn(OWNER, case.chat.id, case.turn.id)
    call = case.service.runtime.run.call_args
    messages = json.dumps(call.kwargs["messages"])
    assert case.profile.id in messages
    assert (private.id in messages) == (name == "list_connections")
    assert all(
        case.profile.name not in message.text
        for message in case.repo.list_messages(OWNER, case.chat.id, 100)
    )
    (response,) = case.service.transient_responses(OWNER, case.chat.id)
    assert response.text == case.profile.name
    _revoke(case.auth)
    assert not case.service.transient_responses(OWNER, case.chat.id)


def test_workspace_inventory_filters_hidden_targets_without_a_lookup_per_workspace(
    monkeypatch,
):
    case = _request("list_workspaces", "automatic")
    _revoke(case.auth)
    repository = case.service.services.connections._repository
    get = Mock(wraps=repository.get)
    monkeypatch.setattr(repository, "get", get)
    case.service.runtime.run.side_effect = [case.reply, PiReply("done", ())]
    case.service.run_turn(OWNER, case.chat.id, case.turn.id)
    request = json.dumps(case.service.runtime.run.call_args.kwargs["messages"])
    assert case.target.id not in request and case.profile.id not in request
    assert case.chat.workspace_id in request
    get.assert_not_called()


@pytest.mark.parametrize("name", INVENTORIES)
def test_final_request_and_stream_recheck_grant_while_provider_is_running(name):
    case = _request(name, "automatic")
    case.service.policy = replace(case.service.policy, maximum_tool_rounds=1)
    seen = []

    def deliver(*args, **kwargs):
        if args[6]:
            return case.reply
        assert case.profile.id in json.dumps(kwargs["messages"])
        kwargs["on_text"](case.profile.name)
        for revoke in (False, True):
            if revoke:
                _revoke(case.auth)
            key = OWNER, case.chat.id
            delta = case.service.stream(*key)
            page = case.service.progress(*key, 0, case.chat.revision, True, None, 0)
            seen.append(
                (
                    kwargs["is_authorized"](),
                    delta.get("text"),
                    page.stream and page.stream.text,
                )
            )
        return PiReply(case.profile.name, ())

    case.service.runtime.run.side_effect = deliver
    case.service.run_turn(OWNER, case.chat.id, case.turn.id)
    assert seen == [(True, case.profile.name, case.profile.name), (False, None, None)]
    assert (
        case.repo.get_turn(OWNER, case.chat.id, case.turn.id).error_code
        == "permission_changed"
    )
    assert not case.service.transient_responses(OWNER, case.chat.id)


@pytest.mark.parametrize("name", INVENTORIES)
def test_legacy_unbound_selection_is_not_upgraded_on_resume(name):
    case = _paused(name)
    operation = _approve(case)
    owner, proposal, action = case.repo._proposals[case.proposal.id]
    digest = case.service._proposal_digest(
        case.chat,
        proposal.expected_workspace_revision,
        proposal.expected_design_revision,
        proposal.capability,
        proposal.action_type,
        action,
        None,
    )
    case.repo._proposals[proposal.id] = (
        owner,
        proposal.model_copy(update={"digest": digest}),
        action,
    )
    case.repo.finish_operation(
        OWNER,
        case.chat.id,
        operation.id,
        status="succeeded",
        result_summary=operation.result_summary,
    )
    request, arguments, receipt = _resume(case)
    assert not arguments and "outcome" not in receipt
    assert case.profile.id not in request


@pytest.mark.parametrize("name", INVENTORIES)
@pytest.mark.parametrize("revoke", [False, True])
def test_approval_route_resumes_only_the_reviewed_inventory(monkeypatch, name, revoke):
    case = _paused(name)
    ready = case.service.ready_continuation

    def wait(*args):
        if revoke:
            _revoke(case.auth)
        return ready(*args)

    monkeypatch.setattr(case.service, "ready_continuation", wait)
    with _client(case) as client:
        response = client.post(
            f"/ai/chats/{case.chat.id}/proposals/{case.proposal.id}/executions",
            json=approve(case.chat, case.proposal).model_dump(by_alias=True),
        )
    assert response.status_code == 201 and response.json()["status"] == "succeeded"
    case.service.runtime.run.assert_called_once()
    request = json.dumps(case.service.runtime.run.call_args.kwargs["messages"])
    assert (case.profile.id in request) == (not revoke)
    assert (case.profile.id in response.text) == (not revoke)


def test_empty_selection_remains_actor_bound():
    case = _request("list_connections")
    _revoke(case.auth)
    with case.auth.store.transaction(write=True) as state:
        state["roles"]["readers"]["user_ids"].append("stranger")
    action = case.reply.tool_calls[0][1]
    services = case.service.services
    first = action_target(services, OWNER, case.chat.workspace_id, action)
    with pytest.raises(ApiProblem) as denied:
        action_target(
            services, "stranger", case.chat.workspace_id, action, expected=first
        )
    assert denied.value.code == "target_changed"


@pytest.mark.parametrize("name", INVENTORIES)
def test_loss_while_publishing_receipt_discards_temporary_selection(monkeypatch, name):
    case = _paused(name)
    finish = case.repo.finish_operation

    def publish(*args, **kwargs):
        receipt = finish(*args, **kwargs)
        _revoke(case.auth)
        return receipt

    monkeypatch.setattr(case.repo, "finish_operation", publish)
    operation = _approve(case)
    assert operation.status == "succeeded" and operation.result_summary is None
    request, _, receipt = _resume(case)
    assert receipt["operationId"] == operation.id and "outcome" not in receipt
    assert case.profile.id not in request


@pytest.mark.parametrize("name", INVENTORIES)
def test_repeated_selection_has_one_bulk_recheck_per_provider_callback(
    monkeypatch, name
):
    case = _request(name, "automatic")
    _extra_profile(case)
    repository = case.service.services.connections._repository
    picker = Mock(wraps=repository.list_for_picker)
    monkeypatch.setattr(repository, "list_for_picker", picker)
    checks = []

    def deliver(*args, **kwargs):
        if case.service.runtime.run.call_count <= 2:
            return case.reply
        before = picker.call_count
        checks.append((kwargs["is_authorized"](), picker.call_count - before))
        return PiReply("Reviewed", ())

    case.service.runtime.run.side_effect = deliver
    case.service.run_turn(OWNER, case.chat.id, case.turn.id)
    assert checks == [(True, 1)]
    assert len(case.repo.list_operations(OWNER, case.chat.id)) == 2


def test_unrelated_connection_does_not_replace_or_invalidate_workspace_selection():
    case = _paused("list_workspaces")
    operation = _approve(case)
    unrelated = _extra_profile(case)
    request, _, receipt = _resume(case)
    assert receipt["outcome"] == operation.result_summary
    assert unrelated.id not in request
