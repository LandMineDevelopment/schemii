"""Assistant approvals must survive dispatch to the actual workspace operations."""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from pydantic import ValidationError

from schemii.common.api.errors import ApiProblem
from schemii.common.backends import BackendRegistry
from schemii.common.connections.models import PostgresConnectionUpdate
from schemii.common.connections.operations import TargetOperation
from schemii.common.connections.service import ProductConnectionAccess
from schemii.common.metadata.models import LOCAL_PROTOTYPE_USER_ID as OWNER
from schemii.schemii.ai.app_actions import OPERATIONS, AppAction
from schemii.schemii.ai.models import AiCapabilities
from schemii.schemii.ai.repository import AiConflictError
from schemii.schemii.ai.service import AiServiceError
from schemii.schemii.ai.tools import normalize_tool_call
from schemii.schemii.migrations.errors import MigrationServiceError
from schemii.schemii.workspaces.models import WorkspaceCreateRecord
from test_ai_app_lifecycle import approve
from test_assistant_target_operations import disable
from tests.test_api import client, create_connection, create_workspace
from tests.test_workspace_operations import VersionedAdapter


OPERATIONS_UNDER_REVIEW = (
    "open_postgres_workspace",
    "get_catalog",
    "update_browser_layout",
    "migration_review",
)


def _proposal(operation):
    api, gateway = client()
    ai = api.app.state.ai_service
    services = ai.services
    services.connections.backends = BackendRegistry({"postgresql": VersionedAdapter})
    profile = create_connection(api)
    key = profile["id"]
    if operation == "migration_review":
        chat_workspace = create_workspace(api, key)["id"]
        tool = "schemii_review_migration"
        arguments = {"options": {}}
        permission = "migration.review"
    else:
        # The approved destination can differ from the conversation's workspace.
        chat_workspace = services.workspaces.create(OWNER, WorkspaceCreateRecord()).id
        tool = "schemii_app_action"
        permission = OPERATIONS[operation].permission
        if operation == "open_postgres_workspace":
            args = {"body": {"connectionId": key, "namespace": "public"}}
        else:
            workspace = create_workspace(api, key)
            args = {"workspaceId": workspace["id"]}
            if operation == "update_browser_layout":
                args["body"] = {
                    "expectedRevision": workspace["revision"],
                    "expectedConnectionRevision": profile["revision"],
                    "tables": [{"name": "customers", "x": 10, "y": 20}],
                }
        arguments = {"operation": operation, "args": args}
    chat = ai.repository.create_chat(
        OWNER,
        chat_workspace,
        "Workspace",
        "provider",
        "model",
        AiCapabilities(action_modes={permission: "ask"}),
    )
    turn, _ = ai.repository.create_turn(OWNER, chat.id, "Review", None, 4, 2, 100)
    proposal = ai._save_tool_proposal(OWNER, chat, turn.id, tool, arguments)
    gateway.connections.clear()
    return SimpleNamespace(
        services=services,
        gateway=gateway,
        key=key,
        workspaces=services.workspaces.list(OWNER),
        receipts=lambda: ai.repository.list_operations(OWNER, chat.id),
        execute=lambda: ai.execute(
            OWNER, chat.id, proposal.id, approve(chat, proposal)
        ),
    )


@pytest.mark.parametrize("operation", OPERATIONS_UNDER_REVIEW)
def test_changed_target_at_dispatch_stops_before_use(monkeypatch, operation):
    case = _proposal(operation)
    connections = case.services.connections
    resolve = Mock(wraps=connections._repository.resolve)
    monkeypatch.setattr(connections._repository, "resolve", resolve)
    use = ProductConnectionAccess.use_operation

    def change_then_use(*args, **kwargs):
        if operation == "open_postgres_workspace":
            connections.update(
                OWNER,
                case.key,
                PostgresConnectionUpdate(expected_revision=1, host="replacement"),
            )
        else:
            # Same profile revision, database name, schema and table names.
            monkeypatch.setattr(VersionedAdapter, "generation", 2)
        return use(*args, **kwargs)

    monkeypatch.setattr(ProductConnectionAccess, "use_operation", change_then_use)
    if operation == "migration_review":
        with pytest.raises(MigrationServiceError) as error:
            case.execute()
        assert (error.value.status, error.value.code) == (409, "connection_changed")
    else:
        with pytest.raises(ApiProblem) as error:
            case.execute()
        assert (error.value.status_code, error.value.code) == (409, "target_changed")
    assert not case.gateway.connections
    resolve.assert_not_called()
    assert case.services.workspaces.list(OWNER) == case.workspaces
    if operation == "open_postgres_workspace":
        assert not case.services.migrations._repository._baselines
    assert not case.services.migrations._repository._plans
    (receipt,) = case.receipts()
    assert receipt.status == "failed" and receipt.error_code == error.value.code
    assert receipt.result_summary is None and receipt.resource_id is None
    assert case.key not in receipt.error_message
    assert "replacement" not in receipt.error_message
    with pytest.raises(AiServiceError) as stale:
        case.execute()
    assert stale.value.code == "target_changed"
    assert case.receipts() == [receipt]
    assert not case.gateway.connections


def test_stale_migration_approval_never_claims_the_proposal(monkeypatch):
    case = _proposal("migration_review")
    monkeypatch.setattr(VersionedAdapter, "generation", 2)
    with pytest.raises(AiServiceError) as stale:
        case.execute()
    assert stale.value.code == "target_changed"
    assert not case.gateway.connections
    assert not case.receipts()
    assert not case.services.migrations._repository._plans


@pytest.mark.parametrize("operation", OPERATIONS_UNDER_REVIEW)
def test_unchanged_approval_runs_exactly_once(operation):
    case = _proposal(operation)
    receipt = case.execute()
    assert receipt.status == "succeeded"
    assert case.gateway.connections[0].id == case.key
    if operation == "open_postgres_workspace":
        assert receipt.result_summary["created"]
    elif operation == "get_catalog":
        assert receipt.result_summary["catalog"]["tables"][0]["name"] == "customers"
    elif operation == "update_browser_layout":
        assert receipt.result_summary["revision"] == 2
    else:
        assert receipt.resource_kind == "migrationPlan"
        assert len(case.services.migrations._repository._plans) == 1
    with pytest.raises(AiConflictError):
        case.execute()
    assert len(case.gateway.connections) == 1
    assert case.receipts() == [receipt]


@pytest.mark.parametrize("operation", OPERATIONS_UNDER_REVIEW)
@pytest.mark.parametrize("when", ["resolution", "inspection"])
def test_assistant_permission_lost_during_wait_or_inspection(
    monkeypatch, operation, when
):
    case = _proposal(operation)
    repository = case.services.connections._repository
    receiver, method = (
        (repository, "resolve")
        if when == "resolution"
        else (case.gateway, "introspect")
    )
    original = getattr(receiver, method)

    def revoke(*args, **kwargs):
        result = original(*args, **kwargs)
        disable(monkeypatch, TargetOperation.AI_READ)
        return result

    monkeypatch.setattr(receiver, method, revoke)
    error = MigrationServiceError if operation == "migration_review" else ApiProblem
    with pytest.raises(error) as denied:
        case.execute()
    assert denied.value.code == "target_operation_unsupported"
    assert len(case.gateway.connections) == (0 if when == "resolution" else 1)
    assert case.services.workspaces.list(OWNER) == case.workspaces
    assert not case.services.migrations._repository._plans
    assert case.receipts()[0].result_summary is None


def test_model_cannot_supply_a_target_binding():
    body = {"connectionId": "pg_" + "a" * 32, "namespace": "public"}
    for args in (
        {"body": body, "expected": {}},
        {"body": body, "principal": {"target": {}}},
        {"body": {**body, "target": {}}},
    ):
        with pytest.raises(ValidationError, match="extra_forbidden"):
            AppAction.model_validate(
                {"operation": "open_postgres_workspace", "args": args}
            )
    with pytest.raises(ValidationError, match="extra_forbidden"):
        normalize_tool_call("schemii_review_migration", {"options": {"expected": {}}})
