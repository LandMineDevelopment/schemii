"""Assistant authorization against real metadata and scripted target boundaries."""

from dataclasses import replace
from types import SimpleNamespace as NS
from unittest.mock import Mock

import pytest
from pydantic import ValidationError

import test_schemer_ai
from schemii.common.admin_config import AdminConfig
from schemii.common.ai import routes as grants
from schemii.common.ai.conversation_store import ConversationStore
from schemii.common.ai.conversations import Conversations
from schemii.common.api.errors import ApiProblem
from schemii.common.backends import BackendRegistry
from schemii.common.connections.models import (
    PostgresConnectionCreate,
    PostgresConnectionUpdate,
)
from schemii.common.connections.operations import TargetOperation as Op
from schemii.common.connections.service import ConnectionService
from schemii.common.connections.store import InMemoryConnectionRepository
from schemii.common.postgres.adapter import PostgresAdapter
from schemii.schemer import ai_tools as reports
from schemii.schemii.ai.app_actions import AppAction, execute_action
from schemii.schemii.ai.models import AiCapabilities
from schemii.schemii.ai.service import AiServiceError
from schemii.schemoo import ai_tools as models
from schemii.schemoo.catalog import ModelCatalogs
from schemii.schemoo.models import ModelCreate
from schemii.schemoo.store import InMemoryModelRepository

report = test_schemer_ai.report


def database_services(owner, revision=1, **services):
    connections = ConnectionService(InMemoryConnectionRepository(), ())
    profile = connections.create(
        owner,
        PostgresConnectionCreate(
            name="Assistant", host="private-target", database="sales", username="reader"
        ),
    )
    workspace = NS(
        connection_id=profile.id,
        connection_owner_id=owner,
        database=profile.database,
        namespace="public",
        revision=revision,
    )
    return NS(
        admin_config=AdminConfig(),
        connections=connections,
        workspaces=NS(get=lambda *_: workspace),
        **services,
    )


def disable(monkeypatch, operation):
    monkeypatch.setattr(
        PostgresAdapter, "operations", PostgresAdapter.operations - {operation}
    )


def change_generation(monkeypatch, generation=2):
    original = PostgresAdapter.identity_for

    def changed(profile):
        identity = original(profile)
        return replace(
            identity, resource=replace(identity.resource, generation=generation)
        )

    monkeypatch.setattr(PostgresAdapter, "identity_for", staticmethod(changed))


@pytest.mark.parametrize("unavailable", [False, True])
def test_grants_and_picker_reject_unavailable_assistant_targets(
    monkeypatch, unavailable
):
    from test_schemii_managed_background_connections import _application

    app, auth, profile, _, gateway = _application()
    request = NS(app=app)
    services = app.state.services
    scope = dict(
        product="schemii", connectionId=profile.id, connectionOwnerId=profile.owner_id
    )
    user = grants.ZenGrant(userId="reader", **scope)
    role = grants.RoleGrant(roleId="readers", **scope)
    grants._validate_instance_grant(user, request)
    grants._validate_role_grant(role, request)
    snapshot = dict(
        authority=auth.read_snapshot(),
        metadata=services.connections.metadata_snapshot(("reader", profile.owner_id)),
    )
    assert grants._visible_connections(request, "reader", "schemii", **snapshot)
    if unavailable:
        monkeypatch.setattr(services.connections, "backends", BackendRegistry({}))
    else:
        disable(monkeypatch, Op.AI_READ)
    assert not grants._visible_connections(request, "reader", "schemii", **snapshot)
    with pytest.raises(ApiProblem) as failed:
        grants._validate_instance_grant(user, request)
    assert failed.value.code == "ai_grant_database_invalid"
    with pytest.raises(ApiProblem) as failed:
        grants._validate_role_grant(role, request, **snapshot)
    assert failed.value.code == "ai_role_scope_invalid"
    assert not gateway.resolved_owners


def test_live_inspection_checks_operation_before_read_and_binding_after(monkeypatch):
    from test_schemii_managed_background_connections import _application

    app, _, _, workspace, gateway = _application()
    service = app.state.ai_service
    chat = service.repository.create_chat(
        "reader",
        workspace.id,
        "Inspect",
        "provider",
        "model",
        AiCapabilities(live_catalog=True),
    )
    system = 'Instructions\nCONTEXT {"workspace": {}, "design": {}}'
    with monkeypatch.context() as patch:
        disable(patch, Op.INSPECT_CATALOG)
        with pytest.raises(ApiProblem) as error:
            service._refresh_tool_context("reader", chat, system)
        assert error.value.code == "target_operation_unsupported"
        assert not gateway.resolved_owners
    introspect = gateway.introspect

    def inspect(*args):
        result = introspect(*args)
        change_generation(monkeypatch)
        return result

    monkeypatch.setattr(gateway, "introspect", inspect)
    with pytest.raises(ApiProblem) as error:
        service._refresh_tool_context("reader", chat, system)
    assert error.value.code == "target_changed"
    assert len(gateway.resolved_owners) == 1


def test_application_actions_restrict_product_and_filter_inventory(monkeypatch):
    services = database_services("actor", postgres=Mock())
    profile = services.connections.list("actor")[0]
    args = {"connectionId": profile.id}
    with pytest.raises(ValidationError):
        AppAction.model_validate(
            {"operation": "list_namespaces", "args": {**args, "product": "schemoo"}}
        )
    disable(monkeypatch, Op.AI_READ)
    assert (
        execute_action(
            services, "actor", "ws", {"operation": "list_connections", "args": {}}
        )["connections"]
        == []
    )
    with pytest.raises(ApiProblem) as denied:
        execute_action(
            services, "actor", "ws", {"operation": "list_namespaces", "args": args}
        )
    assert denied.value.code == "target_operation_unsupported"
    services.postgres.list_namespaces.assert_not_called()


@pytest.fixture
def read_request():
    from test_ai_app_lifecycle import OWNER, WORKSPACE, approve
    from test_ai_read_execution import ReadConsole
    from schemii.schemii.ai.repository import InMemoryAiRepository
    from schemii.schemii.ai.service import AiService

    repo = InMemoryAiRepository()
    chat = repo.create_chat(
        OWNER,
        WORKSPACE,
        "Read",
        "provider",
        "model",
        AiCapabilities(raw_sql_read=True, structured_data_read=True),
    )
    turn, _ = repo.create_turn(OWNER, chat.id, "Read", None, 4, 2, 100)
    repo.claim_turn(OWNER, chat.id, turn.id)
    service = AiService(
        repo,
        None,
        database_services(
            OWNER, console=ReadConsole(), designs=NS(get=lambda *_: NS(revision=1))
        ),
    )
    proposal = service._save_tool_proposal(
        OWNER,
        chat,
        turn.id,
        "schemii_read_query",
        {"summary": "Read", "queries": [{"label": "Count", "sql": "SELECT 1"}]},
    )
    return NS(
        service=service,
        chat=chat,
        turn=turn,
        owner=OWNER,
        console=service.services.console,
        approve=lambda: service.execute(
            OWNER, chat.id, proposal.id, approve(chat, proposal)
        ),
    )


@pytest.mark.parametrize("operation", [Op.AI_READ, Op.CONSOLE_READ, None])
def test_read_approval_rechecks_before_reservation(
    read_request, monkeypatch, operation
):
    if operation is None:
        change_generation(monkeypatch)
    else:
        disable(monkeypatch, operation)
    with pytest.raises((AiServiceError, ApiProblem)) as error:
        read_request.approve()
    assert error.value.code == (
        "target_changed" if operation is None else "target_operation_unsupported"
    )
    assert not read_request.console.requests


def test_read_delivery_rechecks_after_fetch(read_request, monkeypatch):
    case = read_request
    receipt = case.approve()
    fetch = case.console.page

    def page(*args):
        result = fetch(*args)
        disable(monkeypatch, Op.AI_READ)
        return result

    case.console.page = page
    with pytest.raises(ApiProblem) as error:
        case.service.query_result(case.owner, case.chat.id, receipt.id, None)
    assert error.value.code == "target_operation_unsupported"
    assert len(case.console.requests) == 1


def test_released_read_cannot_be_replayed_against_replacement(
    read_request, monkeypatch
):
    case = read_request
    receipt = case.approve()
    run = receipt.result_summary["results"][0]
    case.console.released.add(run["executionId"])
    change_generation(monkeypatch)
    with pytest.raises(AiServiceError) as error:
        case.service._read_tool_result(
            case.owner,
            case.chat.id,
            "schemii_get_read_results",
            {"runIds": [run["runId"]]},
            case.turn.id,
        )
    assert error.value.code == "target_changed"
    assert len(case.console.requests) == 1


def test_write_revoked_between_execution_and_commit_rolls_back(monkeypatch):
    from test_ai_authorized_execution import write, write_fixture

    services = write_fixture()
    services.console.run_transaction.side_effect = lambda *_: disable(
        monkeypatch, Op.AI_WRITE
    )
    with pytest.raises(ApiProblem) as error:
        write(services)
    assert error.value.code == "target_operation_unsupported"
    services.console.commit_transaction.assert_not_called()
    services.console.rollback_transaction.assert_called_once()


@pytest.mark.parametrize(
    ("direction", "operation"),
    [
        ("download", Op.CSV_EXPORT),
        ("download", Op.RAW_SESSION),
        ("download", None),
        ("upload", Op.AI_WRITE),
        ("upload", Op.BULK_IMPORT),
        ("upload", Op.AI_READ),
    ],
)
def test_copy_handoff_rechecks_at_use(monkeypatch, direction, operation):
    from test_ai_app_lifecycle import OWNER, approve, fixture
    from test_raw_console import policy_fixture

    service, chat, turn, _ = fixture({"console.copy_" + direction: "ask"})
    manager, session = policy_fixture()
    session["id"] = "raw_" + "a" * 32
    manager.get = lambda *args, **kwargs: session
    service.raw_console = manager
    proposal = service._save_tool_proposal(
        OWNER,
        chat,
        turn.id,
        "schemii_raw_console",
        {
            "operation": "copy_" + direction,
            "sessionId": session["id"],
            "expectedRevision": 1,
            "sql": "COPY things FROM STDIN"
            if direction == "upload"
            else "COPY things TO STDOUT",
        },
    )
    receipt = service.execute(OWNER, chat.id, proposal.id, approve(chat, proposal))
    ticket = session["tickets"][receipt.result_summary["ticketId"]]
    manager.authorize_ticket(ticket)
    if operation is None:
        change_generation(monkeypatch)
    else:
        disable(monkeypatch, operation)
    with pytest.raises(ApiProblem) as error:
        manager.authorize_ticket(ticket)
    assert error.value.code == "ai_permission_changed"


@pytest.fixture
def model_chat():
    from test_schemoo_ai_conversations import FakeRuntime, call

    services = database_services(
        "alice", models=InMemoryModelRepository(), metadata=NS(limit_events=Mock())
    )
    source = services.connections.list("alice")[0]
    model = services.models.create(
        "alice",
        ModelCreate(
            name="Sales",
            connection_id=source.id,
            database=source.database,
            namespace="public",
        ),
    )
    runtime = FakeRuntime(
        [
            call(
                {
                    "operation": "update_explore",
                    "args": {"expectedRevision": 1, "explore": {"limit": 23}},
                }
            )
        ]
    )
    store = ConversationStore(None, services.admin_config.ai, "schemoo")
    service = Conversations(store, runtime, services, models)
    chat = service.create(
        "alice",
        {
            "modelId": model.id,
            "providerId": "openai",
            "aiModelId": "test-model",
            "modes": {"update_explore": "ask"},
        },
    )
    queued = service.send(
        "alice", chat["id"], {"text": "Update", "expectedRevision": chat["revision"]}
    )
    return NS(
        service=service,
        chat=chat,
        model=model,
        services=services,
        runtime=runtime,
        run=lambda: service.run("alice", chat["id"], queued["turnId"]),
    )


def test_model_turn_cannot_rebind_while_queued(model_chat, monkeypatch):
    change_generation(monkeypatch)
    model_chat.run()
    assert not model_chat.runtime.requests
    assert not model_chat.service.active


def test_model_approval_survives_restart_without_losing_original_target(
    model_chat, monkeypatch
):
    case = model_chat
    case.run()
    previous = case.service.store.get("alice", case.chat["id"])
    assert previous["status"] == "waiting_approval"
    assert "private-target" not in str(previous["pending"])
    restarted = Conversations(case.service.store, case.runtime, case.services, models)
    change_generation(monkeypatch)
    with pytest.raises(ApiProblem) as error:
        restarted.approval(
            "alice",
            case.chat["id"],
            {
                "expectedRevision": previous["revision"],
                "pendingId": previous["pending"]["id"],
                "approved": True,
            },
        )
    assert error.value.code == "target_changed"
    assert restarted.store.get("alice", case.chat["id"]) == previous
    assert case.services.models.get("alice", case.model.id).explore_revision == 1


@pytest.mark.parametrize("operation", [Op.CSV_EXPORT, Op.MODEL_READ, Op.AI_READ])
def test_model_result_requires_its_own_product_and_live_access(monkeypatch, operation):
    services = database_services("alice", console=Mock())
    access = services.connections.for_product("schemoo")
    binding = access.check_operation("alice", access.list("alice")[0].id, Op.MODEL_READ)
    read = services.console.read_owned.return_value
    read.binding = replace(binding, product="schemii")
    args = {"executionId": "cex_" + "a" * 32, "resultId": "res_" + "b" * 32}
    action = {"operation": "export_result", "args": args}
    with pytest.raises(ApiProblem) as error:
        models.execute_action(services, "alice", None, action)
    assert error.value.code == "ai_source_mismatch"
    read.binding = binding
    if operation == Op.AI_READ:

        def fetch(*args, **kwargs):
            disable(monkeypatch, operation)
            return {"rows": [["private"]]}

        read.page.side_effect = fetch
        action["operation"] = "get_result_page"
    else:
        disable(monkeypatch, operation)
    with pytest.raises(ApiProblem) as error:
        models.execute_action(services, "alice", None, action)
    assert error.value.code == "target_operation_unsupported"
    services.console.get_owned.assert_not_called()


@pytest.fixture
def model_source():
    services = database_services(
        "alice",
        models=InMemoryModelRepository(),
        model_catalogs=ModelCatalogs(),
        postgres=Mock(),
    )
    services.workspaces.list = lambda owner: []
    services.postgres.introspect.return_value = NS(
        tables=[], relationships=[], fingerprint="native-hash"
    )
    profile = services.connections.list("alice")[0]
    return services, {"connectionId": profile.id, "namespace": "public"}


def test_model_creation_preserves_inspected_generation(model_source, monkeypatch):
    services, source = model_source
    change_generation(monkeypatch, 1)
    catalog = models.execute_action(
        services, "alice", None, {"operation": "catalog", "args": source}
    )
    args = {
        **source,
        "name": "Sales",
        "sourceToken": catalog["sourceToken"],
        "catalogFingerprint": catalog["fingerprint"],
    }
    action = models.validate_action({"operation": "create_model", "args": args})
    saved = models.execute_action(services, "alice", None, action)
    assert saved["catalogFingerprint"] == "native-hash"
    assert "sourceToken" not in saved
    change_generation(monkeypatch, 2)
    with pytest.raises(ApiProblem) as changed:
        models.execute_action(services, "alice", None, action)
    assert changed.value.code == "model_source_changed"
    assert services.postgres.introspect.call_count == 2
    assert len(services.models.list("alice")) == 1


@pytest.mark.parametrize("operation", ["catalog", "create_model"])
def test_model_action_does_not_follow_changed_profile_at_dispatch(
    model_source, monkeypatch, operation
):
    services, args = model_source
    if operation == "create_model":
        args["name"] = "Sales"
    dispatch = models._execute

    def change_then_dispatch(*args, **kwargs):
        profile = services.connections.list("alice")[0]
        services.connections.update(
            "alice",
            profile.id,
            PostgresConnectionUpdate(
                expected_revision=profile.revision, name="Changed"
            ),
        )
        return dispatch(*args, **kwargs)

    monkeypatch.setattr(models, "_execute", change_then_dispatch)
    with pytest.raises(ApiProblem) as changed:
        models.execute_action(
            services, "alice", None, {"operation": operation, "args": args}
        )
    assert changed.value.code == "model_source_changed"
    services.postgres.introspect.assert_not_called()
    assert not services.models.list("alice")


def test_model_creation_rechecks_assistant_before_save(model_source, monkeypatch):
    services, source = model_source

    def inspect(*args):
        disable(monkeypatch, Op.AI_READ)
        return services.postgres.introspect.return_value

    services.postgres.introspect.side_effect = inspect
    action = {"operation": "create_model", "args": {**source, "name": "Sales"}}
    with pytest.raises(ApiProblem) as denied:
        models.execute_action(services, "alice", None, action)
    assert denied.value.code == "target_operation_unsupported"
    services.postgres.introspect.assert_called_once()
    assert not services.models.list("alice")


def test_report_open_translates_denial_before_assistant_scope(monkeypatch, report):
    disable(monkeypatch, Op.REPORT_READ)
    with pytest.raises(ApiProblem) as denied:
        reports.authorize(
            report.services, "viewer", report.dashboard.id, report.request
        )
    assert denied.value.code == "target_operation_unsupported"
    assert not report.calls


@pytest.fixture
def report_tile(monkeypatch, report):
    scope = reports.authorize(
        report.services, "viewer", report.dashboard.id, report.request
    )
    monkeypatch.setattr(
        reports,
        "tile_plan",
        lambda *a, **kw: (
            NS(
                connection_id=scope.binding.identity.profile_id,
                database="sales",
                namespace="public",
            ),
            {"sql": "SELECT 7"},
        ),
    )
    return scope


def test_report_revoked_after_reservation_cancels_before_run(
    monkeypatch, report, report_tile
):
    reserve = report.services.console.reserve_read_target

    def reserve_then_revoke(*args, **kwargs):
        receipt = reserve(*args, **kwargs)
        disable(monkeypatch, Op.REPORT_READ)
        return receipt

    monkeypatch.setattr(
        report.services.console, "reserve_read_target", reserve_then_revoke
    )
    with pytest.raises(ApiProblem) as error:
        reports.execute_action(
            report_tile,
            "viewer",
            report.dashboard.id,
            {"operation": "execute_tile", "args": {"tileId": "tile-1"}},
        )
    assert error.value.code == "target_operation_unsupported"
    assert [call[0] for call in report.calls] == ["reserve", "cancel"]


@pytest.mark.parametrize("operation", [Op.AI_READ, Op.REPORT_READ])
def test_report_delivery_rechecks_viewer_and_closes_result(
    monkeypatch, report, report_tile, operation
):
    scope = report_tile
    page = report.services.console.page

    def fetch(*args, **kwargs):
        result = page(*args, **kwargs)
        disable(monkeypatch, operation)
        return result

    monkeypatch.setattr(report.services.console, "page", fetch)
    with pytest.raises(ApiProblem) as error:
        reports.execute_action(
            scope,
            "viewer",
            report.dashboard.id,
            {"operation": "execute_tile", "args": {"tileId": "tile-1"}},
        )
    assert error.value.code == "target_operation_unsupported"
    assert [call[0] for call in report.calls] == ["reserve", "run", "page", "close"]
    assert report.calls[0][2]["expected"] == scope.binding
    assert report.calls[0][2]["operation"] == Op.REPORT_READ


@pytest.mark.parametrize(
    ("operation", "outage"),
    [
        ("execute_tile", "revoked"),
        ("drill_tile", "receipt"),
        ("parameter_values", "receipt_and_cancel"),
    ],
)
def test_assistant_report_retires_only_its_unidentified_result(
    monkeypatch, report, operation, outage
):
    from test_console import RetainedReadGateway
    from schemii.common.query_executions.errors import ConsoleServiceError
    from schemii.schemii.console.repository import (
        ConsoleStorageUnavailableError,
        InMemoryConsoleRepository,
    )
    from schemii.schemii.console.service import ConsoleService

    owner = "author" if operation == "drill_tile" else "viewer"
    report.state["actor"] = owner
    gateway = RetainedReadGateway()
    repository = InMemoryConsoleRepository()
    console = report.services.console = ConsoleService(
        repository=repository,
        connection_access=report.services.connections.for_product("schemii"),
        postgres=gateway,
        workspaces=None,
    )
    scope = reports.authorize(
        report.services, owner, report.dashboard.id, report.request
    )
    model = scope.services.models.get(owner, report.dashboard.model_id)
    monkeypatch.setattr(
        reports, "tile_plan", lambda *a, **kw: (model, {"sql": "SELECT 7"})
    )
    args = {"tileId": "tile-1"}
    if operation == "drill_tile":
        args["selection"] = {"dimensions": [], "measureIndex": 0}
    elif operation == "parameter_values":
        args = {
            "scopeId": "region",
            "alternativeId": "region_one",
            "parameterId": "region_value",
        }

    peer = scope.services.console.reserve_read_target(
        owner,
        connection_id=model.connection_id,
        database=model.database,
        namespace=model.namespace,
        console_id="con_" + "a" * 32,
        statements=["SELECT 1"],
        protect_result=True,
    )
    scope.services.console.run(owner, peer.id)
    (peer_result,) = console.get_owned(owner, peer.id).results
    run = console.run
    get_receipt = repository.get_receipt
    failure = ConsoleStorageUnavailableError("controlled receipt outage")

    def unavailable(*args):
        if outage == "receipt":
            monkeypatch.setattr(repository, "get_receipt", get_receipt)
        raise failure

    def run_then_interrupt(actor, execution_id, **kwargs):
        run(actor, execution_id, **kwargs)
        assert execution_id in console._active_read_sessions
        if outage == "revoked":
            report.state["grant"] = False
        else:
            monkeypatch.setattr(repository, "get_receipt", unavailable)

    monkeypatch.setattr(console, "run", run_then_interrupt)
    try:
        expected = ConsoleServiceError if outage == "receipt" else ApiProblem
        with pytest.raises(expected) as caught:
            reports.execute_action(
                scope,
                owner,
                report.dashboard.id,
                {"operation": operation, "args": args},
            )
        if outage == "revoked":
            assert caught.value.code == "report_access_revoked"
        elif outage == "receipt":
            assert caught.value.__cause__ is failure
        else:
            assert caught.value.code == "report_parameter_lookup_failed"
            assert caught.value.status_code == 503
        assert [s.cancelled.is_set() for s in gateway.sessions] == [False, True]
        assert [s.closed for s in gateway.sessions] == [False, True]
        assert list(console._active_read_sessions) == [peer.id]
        assert list(console._transient_results) == [peer_result.id]
        assert console._protected_results == {peer.id: owner}
        assert not console._result_cursors
    finally:
        console.close()


def test_workspace_changed_in_queue_never_reaches_provider(monkeypatch):
    from test_schemii_managed_background_connections import _application

    app, _, _, workspace, gateway = _application()
    service = app.state.ai_service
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
    chat = service.repository.create_chat(
        "reader",
        workspace.id,
        "Inspect",
        "provider",
        "model",
        AiCapabilities(live_catalog=True),
    )
    turn, _ = service.send(
        "reader",
        chat.id,
        NS(
            expected_chat_revision=chat.revision,
            expected_design_revision=service.services.designs.get(
                "reader", workspace.id
            ).revision,
            text="Inspect",
            result_context_operation_id=None,
        ),
    )
    change_generation(monkeypatch)
    service.run_turn("reader", chat.id, turn.id)
    assert (
        service.repository.get_turn("reader", chat.id, turn.id).error_code
        == "target_changed"
    )
    assert not gateway.resolved_owners
    service.runtime.run.assert_not_called()
    assert not service._streams


def test_transient_rows_require_the_original_grant(read_request, monkeypatch):
    case = read_request
    service = case.service
    workspace = service.services.workspaces.get()
    binding = service.connection_access.check_operation(
        case.owner, workspace.connection_id, Op.AI_READ
    )
    service._store_transient_response(
        case.owner, case.chat.id, case.turn.id, "temporary", binding=binding
    )
    assert service.transient_responses(case.owner, case.chat.id)[0].text == "temporary"
    disable(monkeypatch, Op.AI_READ)
    with pytest.raises(ApiProblem) as error:
        service.transient_responses(case.owner, case.chat.id)
    assert error.value.code == "target_operation_unsupported"


@pytest.mark.parametrize(
    "sql",
    ["COPY (SELECT 1) TO STDOUT", "COPY (DELETE FROM things RETURNING id) TO STDOUT"],
)
def test_unrestricted_copy_queries_need_write_authority(monkeypatch, sql):
    from test_ai_app_lifecycle import OWNER, fixture

    service, chat, turn, _ = fixture({"console.copy_download": "ask"})
    disable(monkeypatch, Op.AI_WRITE)
    with pytest.raises(ApiProblem) as error:
        service._save_tool_proposal(
            OWNER,
            chat,
            turn.id,
            "schemii_raw_console",
            {
                "operation": "copy_download",
                "sessionId": "raw_" + "a" * 32,
                "expectedRevision": 1,
                "sql": sql,
            },
        )
    assert error.value.code == "target_operation_unsupported"
    assert not service.repository.list_proposals(OWNER, chat.id)
