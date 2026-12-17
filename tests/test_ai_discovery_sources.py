"""Discovery must retain the sources disclosed before approving the probe."""

from types import SimpleNamespace as NS
from unittest.mock import Mock

import pytest
import test_ai_inventory_conversations as inventory_cases
import test_ai_read_workflow as workflow
from tests.test_ai_migration_sources import add_peer
from tests.test_ai_workspace_sources import workspace_action
from tests.test_discovery_admission import ProbeDriver, waiting_for_permit
from tests.test_metadata_target_checks import ACTOR, _service, import_workspace

from schemii.common.admin_config import AdminConfig
from schemii.common.ai.pi import PiReply
from schemii.common.api.errors import ApiProblem
from schemii.common.connections.operations import TargetOperation
from schemii.common.postgres.adapter import PostgresAdapter
from schemii.schemii.ai.app_actions import OPERATIONS, InventoryBinding, inventory
from schemii.schemii.ai.models import AiCapabilities, SchemiiProposalExecutionCreate
from schemii.schemii.ai.repository import InMemoryAiRepository
from schemii.schemii.ai.service import AiService
from schemii.schemoo import ai_tools
from schemii.schemoo.catalog import ModelCatalogs

model_chat = inventory_cases.model_chat
library = inventory_cases.library


def test_design_refresh_forwards_live_catalog_sources():
    service, chat, turn = workflow.setup(
        replies=[
            workflow.tool_reply("schemii_design_change", {"action": {}}),
            PiReply("Done.", ()),
        ]
    )
    chat.capabilities.live_catalog = True
    chat.capabilities.action_modes["tables.update"] = "automatic"
    service.repository.proposal_action.return_value = {
        "requiredActions": ["tables.update"]
    }
    service._save_tool_proposal.return_value.action_type = "design_change"
    service.execute.return_value = workflow.design_operation()
    service._delivery_allowed = Mock(return_value=True)
    source = InventoryBinding("list_connections", "a" * 64)
    workflow.run_read_workflow(
        service,
        "owner",
        chat,
        turn,
        "system",
        "Edit",
        Mock(),
        lambda: True,
        Mock(),
        sources={source},
    )
    service._refresh_tool_context.assert_called_once_with(
        "owner", chat, "system", sources={source}
    )


def proposal(service, actor, profile, secondary, operation, driver):
    workspace = import_workspace(service, actor, profile)
    services = NS(
        admin_config=AdminConfig(),
        connections=service._connections._connections,
        postgres=driver.gateway,
        workspaces=service._workspaces,
        designs=service._designs,
    )
    repo = InMemoryAiRepository()
    ai = AiService(repo, None, services)
    chat = repo.create_chat(
        actor,
        workspace.id,
        "Probe",
        "provider",
        "model",
        AiCapabilities(
            live_catalog=True,
            action_modes={
                "connection.inspect": "automatic",
                OPERATIONS[
                    "get_catalog" if operation == "refresh" else operation
                ].permission: "ask",
            },
        ),
    )
    turn, _ = repo.create_turn(actor, chat.id, "Discover", None, 4, 2, 100)
    source, selection = inventory(services, actor, "list_connections")
    assert secondary.id in {item["id"] for item in selection["connections"]}
    if operation == "refresh":
        system = 'Instructions\nCONTEXT {"workspace": {}, "design": {}}'
        return lambda: ai._refresh_tool_context(actor, chat, system, sources={source})
    args = (
        {"workspaceId": workspace.id}
        if operation == "get_catalog"
        else {"connectionId": profile.id}
    )
    saved = ai._save_tool_proposal(
        actor,
        chat,
        turn.id,
        "schemii_app_action",
        {"operation": operation, "args": args},
        sources={source},
    )
    approval = SchemiiProposalExecutionCreate(
        expected_chat_revision=chat.revision,
        expected_proposal_revision=saved.revision,
        proposal_digest=saved.digest,
        confirmed=True,
    )
    return lambda: ai.execute(actor, chat.id, saved.id, approval)


@pytest.mark.parametrize(
    "operation", ["list_namespaces", "test_connection", "get_catalog", "refresh"]
)
@pytest.mark.parametrize(
    "when", ["resolve", "permit", "connected", "ai_read", "unchanged"]
)
def test_approval_rechecks_inventory_during_discovery(monkeypatch, operation, when):
    service, profile = _service(managed=True)
    connections = service._connections._connections
    auth = connections._auth
    secondary = add_peer(service, auth, role="author")
    driver = ProbeDriver(profile.database)
    approve = proposal(service, ACTOR, profile, secondary, operation, driver)

    def revoke_secondary():
        with auth.store.transaction(write=True) as state:
            state["roles"]["author"]["connections"] = [
                grant
                for grant in state["roles"]["author"]["connections"]
                if grant["connection_id"] != secondary.id
            ]

    if when == "unchanged":
        receipt = approve()
        if operation == "refresh":
            assert "liveCatalog" in receipt and secondary.id not in receipt
        else:
            assert (
                receipt.status == "succeeded"
                and secondary.id not in receipt.model_dump_json()
            )
        assert len(driver.opened) == 1 and driver.opened[0].executed
        return

    if when == "resolve":
        resolve = connections._repository.resolve

        def resolve_then_revoke(owner, identifier):
            value = resolve(owner, identifier)
            assert identifier == profile.id
            revoke_secondary()
            return value

        monkeypatch.setattr(connections._repository, "resolve", resolve_then_revoke)
        dispatch = getattr(
            driver.gateway,
            "introspect" if operation in {"get_catalog", "refresh"} else operation,
        )
        hits = []

        def record(*args):
            hits.append(True)
            return dispatch(*args)

        monkeypatch.setattr(driver.gateway, dispatch.__name__, record)
    elif when == "permit":
        with waiting_for_permit(monkeypatch, driver.gateway, approve) as future:
            revoke_secondary()
        approve = future.result
    elif when == "ai_read":
        driver.on_open = lambda: monkeypatch.setattr(
            PostgresAdapter,
            "operations",
            PostgresAdapter.operations - {TargetOperation.AI_READ},
        )
    else:
        driver.on_open = revoke_secondary

    with pytest.raises(ApiProblem) as denied:
        approve()
    if when == "resolve":
        assert not hits
    driver.assert_released([] if when in {"resolve", "permit"} else [0])
    assert denied.value.status_code in {403, 409}
    assert secondary.id not in str(denied.value)


@pytest.mark.parametrize("stage", ["import", "layout"])
def test_workspace_catalog_probe_retains_contributors_during_connect(stage):
    service, profile = _service(managed=True)
    auth = service._connections._connections._auth
    secondary = add_peer(service, auth, role="author")
    driver = ProbeDriver(profile.database)
    service._postgres = driver.gateway
    workspace, approve = workspace_action(service, ACTOR, profile, secondary, stage)

    def after_connect():
        with auth.store.transaction(write=True) as state:
            state["roles"]["author"]["connections"].pop()

    driver.on_open = after_connect
    with pytest.raises(ApiProblem) as denied:
        approve()
    assert denied.value.status_code == 409
    driver.assert_released([0])
    assert service._workspaces.list(ACTOR) == [workspace]


@pytest.mark.parametrize("operation", ["catalog", "list_namespaces"])
@pytest.mark.parametrize("change", ["grant", "model", "none"])
def test_schemoo_probe_rechecks_original_model_sources(
    library, monkeypatch, operation, change
):
    case = library
    services = case.services
    driver = ProbeDriver(case.model.database)
    services.postgres = driver.gateway
    services.model_catalogs = ModelCatalogs()
    services.workspaces = NS(list=lambda owner: [])
    sources = ai_tools.inventory_evidence(
        services, "alice", None, [case.model.id, case.other.id]
    )
    assert set(sources) == {case.model.id, case.other.id}
    args = {"connectionId": case.model.connection_id}
    if operation == "catalog":
        args["namespace"] = "public"

    def execute():
        return ai_tools.execute_action(
            services,
            "alice",
            case.model.id,
            {"operation": operation, "args": args},
            sources=sources,
        )

    with waiting_for_permit(monkeypatch, driver.gateway, execute) as future:
        case.change(change)
    if change == "none":
        assert future.result()["connectionId"] == case.model.connection_id
    else:
        with pytest.raises(ApiProblem) as denied:
            future.result()
        assert denied.value.status_code == 409
        driver.assert_released([])
