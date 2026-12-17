"""A resumed turn may include approved actions on a different database."""

import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from schemii.common.ai.pi import PiReply
from schemii.common.connections.models import (
    PostgresConnectionCreate,
    PostgresConnectionUpdate,
)
from schemii.common.connections.operations import TargetOperation
from schemii.common.postgres.models import compute_catalog_fingerprint
from schemii.schemii.ai.app_actions import OPERATIONS
from schemii.schemii.ai.models import AiCapabilities
from schemii.schemii.ai.repository import AiNotFoundError
from schemii.schemii.workspaces.models import WorkspaceCreateRecord
from test_ai_app_lifecycle import approve
from test_ai_read_workflow import tool_reply
from test_assistant_target_operations import change_generation, disable
from test_schemii_managed_background_connections import _application, _revoke


OWNER = "reader"


def _request(operation, mode="ask"):
    app, auth, profile, target, gateway = _application()
    gateway.catalog = gateway.catalog.model_copy(
        update={"fingerprint": compute_catalog_fingerprint(gateway.catalog)}
    )
    service = app.state.ai_service
    repo = service.repository
    service.runtime = Mock()
    service.runtime.status.return_value = {
        "providers": [
            {
                "id": "provider",
                "available": True,
                "models": [{"id": "model", "status": "active"}],
            }
        ]
    }
    if operation == "migration_review":
        workspace, permission = target, "migration.review"
        reply = tool_reply(
            "schemii_review_migration", {"summary": "private_migration", "options": {}}
        )
    elif operation == "sql_write":
        workspace, permission = target, "query.write"
        reply = tool_reply(
            "schemii_execute_write", {"statements": ["DELETE FROM private_table"]}
        )
    else:
        workspace = service.services.workspaces.create(OWNER, WorkspaceCreateRecord())
        permission = OPERATIONS[operation].permission
        args = {"workspaceId": target.id} if operation == "get_catalog" else {}
        reply = tool_reply("schemii_app_action", {"operation": operation, "args": args})
    chat = repo.create_chat(
        OWNER,
        workspace.id,
        "Inspect",
        "provider",
        "model",
        AiCapabilities(action_modes={permission: mode, "console.settings.read": mode}),
    )
    turn, _ = repo.create_turn(OWNER, chat.id, "Inspect", None, 4, 2, 100)
    return SimpleNamespace(
        service=service,
        repo=repo,
        chat=chat,
        turn=turn,
        reply=reply,
        auth=auth,
        profile=profile,
        target=target,
        gateway=gateway,
    )


def _paused(operation="get_catalog"):
    case = _request(operation)
    key = OWNER, case.chat.id, case.turn.id
    case.service.runtime.run.return_value = case.reply
    case.service.run_turn(*key)
    assert case.repo.get_turn(*key).status == "waiting_approval"
    (case.proposal,) = case.repo.list_proposals(OWNER, case.chat.id)
    case.service.runtime.run.reset_mock()
    case.service.runtime.run.return_value = PiReply("Reviewed", ())
    return case


def _approve(case):
    return case.service.execute(
        OWNER, case.chat.id, case.proposal.id, approve(case.chat, case.proposal)
    )


def _resume(case, prior=None):
    key = OWNER, case.chat.id, case.turn.id
    if prior:
        # A subsequent approval round retains earlier operations by ID alone.
        case.repo.save_continuation(
            *key, {"usedOperationIds": [prior.id], "toolRounds": 2}
        )
    assert case.repo.resume_turn(*key)
    case.service.run_turn(*key)
    case.service.runtime.run.assert_called_once()
    call = case.service.runtime.run.call_args
    system, prompt = call.args[4:6]
    messages = call.kwargs["messages"]
    request = json.dumps([system, prompt, messages])
    if prior:
        (receipt,) = json.loads(
            prompt.split("CONTEXT resumed read results (transient): ")[1]
        )
        return request, {}, receipt
    assert messages[-2]["content"][0]["id"] == messages[-1]["toolCallId"] == "call1"
    return (
        request,
        messages[-2]["content"][0]["arguments"],
        json.loads(messages[-1]["content"][0]["text"]),
    )


@pytest.mark.parametrize("path", ["pending", "prior"])
@pytest.mark.parametrize(
    "change",
    [
        "revision",
        "grant",
        "generation",
        "inspection",
        "permission",
        "legacy",
        "missing",
        "missing_action",
    ],
)
def test_stale_catalog_is_only_acknowledged(monkeypatch, path, change):
    case = _paused()
    operation = _approve(case)
    assert (
        operation.result_summary["catalog"]["fingerprint"]
        == case.gateway.catalog.fingerprint
    )
    if change == "revision":
        case.service.services.connections.update_schemii_owned(
            case.profile.id,
            PostgresConnectionUpdate(
                expected_revision=case.profile.revision, name="Replacement"
            ),
        )
    elif change == "grant":
        _revoke(case.auth)
    elif change == "generation":
        change_generation(monkeypatch)
    elif change == "inspection":
        disable(monkeypatch, TargetOperation.INSPECT_CATALOG)
    elif change == "permission":
        case.repo.update_chat_policy(
            OWNER,
            case.chat.id,
            case.chat.revision,
            AiCapabilities(action_modes={"console.settings.read": "automatic"}),
        )
    elif change == "missing_action":
        monkeypatch.setattr(
            case.repo, "proposal_action", Mock(side_effect=AiNotFoundError)
        )
    elif change == "legacy":
        owner, proposal, action = case.repo._proposals[case.proposal.id]
        legacy = case.service._proposal_digest(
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
            proposal.model_copy(update={"digest": legacy}),
            action,
        )
    else:
        del case.repo._proposals[case.proposal.id]
    request, arguments, receipt = _resume(case, operation if path == "prior" else None)
    assert case.gateway.catalog.fingerprint not in request
    assert case.profile.id not in request and case.target.id not in request
    assert not arguments
    assert receipt["operationId"] == operation.id and receipt["status"] == "succeeded"
    assert not {"outcome", "resourceId", "error"} & receipt.keys()
    assert len(case.gateway.resolved_owners) == 1
    assert case.repo.list_operations(OWNER, case.chat.id) == [operation]


@pytest.mark.parametrize("path", ["pending", "prior"])
def test_current_catalog_is_available_without_reexecution(path):
    case = _paused()
    operation = _approve(case)
    _, arguments, receipt = _resume(case, operation if path == "prior" else None)
    assert receipt["outcome"] == operation.result_summary
    if path == "pending":
        assert arguments == case.proposal.details
    assert len(case.gateway.resolved_owners) == 1


def test_dismissed_catalog_does_not_reconstruct_arguments():
    case = _paused()
    case.repo.dismiss_proposal(OWNER, case.chat.id, case.proposal.id)
    _revoke(case.auth)
    request, arguments, receipt = _resume(case)
    assert receipt["status"] == "dismissed"
    assert not arguments and case.target.id not in request
    assert not case.gateway.resolved_owners


def test_inventory_without_per_profile_evidence_is_not_replayed():
    case = _paused("list_connections")
    operation = _approve(case)
    assert case.profile.id in json.dumps(operation.result_summary)
    _revoke(case.auth)
    request, _, receipt = _resume(case)
    assert receipt["operationId"] == operation.id
    assert case.profile.id not in request and case.profile.name not in request


@pytest.mark.parametrize("action", ["get_console_settings", "get_workspace"])
def test_local_app_action_remains_available(action):
    case = _paused(action)
    operation = _approve(case)
    _revoke(case.auth)
    _, arguments, receipt = _resume(case)
    assert arguments == case.proposal.details
    assert receipt["outcome"] == operation.result_summary


@pytest.mark.parametrize("path", ["pending", "prior"])
@pytest.mark.parametrize(
    "kind,authority",
    [
        ("migration_review", TargetOperation.MIGRATION_REVIEW),
        ("sql_write", TargetOperation.AI_WRITE),
    ],
)
def test_resume_checks_specific_authority_for_adjacent_receipts(
    monkeypatch, path, kind, authority
):
    case = _paused(kind)
    # Seed a durable operation without issuing SQL or dispatching a migration.
    operation = case.repo.create_operation(OWNER, case.chat.id, case.proposal.id, kind)
    operation = case.repo.finish_operation(
        OWNER,
        case.chat.id,
        operation.id,
        status="succeeded",
        resource_id="private_resource",
        result_summary={"detail": "private_result"},
    )
    disable(monkeypatch, authority)
    request, arguments, receipt = _resume(case, operation if path == "prior" else None)
    assert receipt["operationId"] == operation.id and receipt["status"] == "succeeded"
    assert not arguments
    assert "private_" not in request


def test_delivery_authorization_handles_grant_loss_after_reconstruction():
    case = _paused()
    _approve(case)
    checks = []

    def deliver(*args, **kwargs):
        check = kwargs["is_authorized"]
        checks.append(check())
        _revoke(case.auth)
        checks.append(check())
        return PiReply("Reviewed", ())

    case.service.runtime.run.side_effect = deliver
    _resume(case)
    assert checks == [True, False]
    assert (
        case.repo.get_turn(OWNER, case.chat.id, case.turn.id).error_code
        == "permission_changed"
    )


def test_automatic_batch_checks_catalog_after_a_later_local_action(monkeypatch):
    case = _request("get_catalog", "automatic")
    settings = {"operation": "get_console_settings", "args": {}}
    message = case.reply.assistant_message
    message["content"].append(
        {
            "type": "toolCall",
            "id": "call2",
            "name": "schemii_app_action",
            "arguments": settings,
        }
    )
    case.service.runtime.run.return_value = PiReply(
        "",
        (*case.reply.tool_calls, ("schemii_app_action", settings)),
        message,
        ("call1", "call2"),
    )
    read_settings = case.service.services.console.settings

    def revoke_when_reading_settings(owner):
        _revoke(case.auth)
        return read_settings(owner)

    monkeypatch.setattr(
        case.service.services.console, "settings", revoke_when_reading_settings
    )
    case.service.run_turn(OWNER, case.chat.id, case.turn.id)
    case.service.runtime.run.assert_called_once()
    catalog, local = case.repo.list_operations(OWNER, case.chat.id)
    assert catalog.status == local.status == "succeeded"
    assert (
        catalog.result_summary["catalog"]["fingerprint"]
        == case.gateway.catalog.fingerprint
    )
    assert len(case.gateway.resolved_owners) == 1
    assert (
        case.repo.get_turn(OWNER, case.chat.id, case.turn.id).error_code
        == "permission_changed"
    )


@pytest.mark.parametrize("revoke_after", [1, 2, None])
def test_automatic_catalog_remains_guarded_across_provider_rounds(
    monkeypatch, revoke_after
):
    case = _request("get_catalog", "automatic")
    execute = case.service.execute
    completed = []
    delivered = []

    def execute_then_check(*args, **kwargs):
        operation = execute(*args, **kwargs)
        completed.append(operation)
        if len(completed) == revoke_after:
            _revoke(case.auth)
        return operation

    def deliver(*args, **kwargs):
        assert kwargs["is_authorized"]()
        delivered.append(json.dumps(kwargs["messages"]))
        if len(delivered) == 1:
            return case.reply
        if len(delivered) == 2:
            return tool_reply(
                "schemii_app_action", {"operation": "get_console_settings", "args": {}}
            )
        return PiReply("Reviewed", ())

    monkeypatch.setattr(case.service, "execute", execute_then_check)
    case.service.runtime.run.side_effect = deliver
    case.service.run_turn(OWNER, case.chat.id, case.turn.id)
    turn = case.repo.get_turn(OWNER, case.chat.id, case.turn.id)
    assert len(case.gateway.resolved_owners) == 1
    assert len(completed) == (revoke_after or 2)
    assert all(operation.status == "succeeded" for operation in completed)
    assert len(delivered) == (revoke_after or 3)
    assert all(case.gateway.catalog.fingerprint in request for request in delivered[1:])
    if revoke_after:
        assert turn.error_code == "permission_changed"
    else:
        assert turn.status == "succeeded"


@pytest.mark.parametrize("name", ["update_connection", "delete_connection"])
def test_automatic_profile_mutation_acknowledges_its_own_binding_change(name):
    case = _request(name, "automatic")
    profile = case.service.services.connections.create(
        OWNER,
        PostgresConnectionCreate(
            name="Private",
            host="private-host",
            database="private-db",
            username="reader",
        ),
    )
    args = {"connectionId": profile.id}
    if name == "update_connection":
        args["body"] = {"expectedRevision": profile.revision, "name": "private_rename"}
    else:
        args["expectedRevision"] = profile.revision
    case.service.runtime.run.side_effect = [
        tool_reply("schemii_app_action", {"operation": name, "args": args}),
        PiReply("Reviewed", ()),
    ]
    case.service.run_turn(OWNER, case.chat.id, case.turn.id)
    (operation,) = case.repo.list_operations(OWNER, case.chat.id)
    assert operation.status == "succeeded"
    assert case.repo.get_turn(OWNER, case.chat.id, case.turn.id).status == "succeeded"
    messages = case.service.runtime.run.call_args.kwargs["messages"]
    receipt = json.loads(messages[-1]["content"][0]["text"])
    assert receipt["operationId"] == operation.id and receipt["status"] == "succeeded"
    assert "outcome" not in receipt and not messages[-2]["content"][0]["arguments"]
    assert profile.id not in json.dumps(
        messages
    ) and "private_rename" not in json.dumps(messages)
