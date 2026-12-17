"""An assistant's retained results outlive the turn, never its source authority."""

import json
from dataclasses import replace
from types import SimpleNamespace as NS
from unittest.mock import Mock

import pytest
from tests.test_ai_app_lifecycle import approve
from tests.test_ai_migration_sources import add_peer
from tests.test_ai_read_workflow import tool_reply
from tests.test_console import ConsolePostgresGateway, FakeConsoleTransaction
from tests.test_raw_console import managed_raw as managed_raw

from schemii.common.ai.pi import PiReply
from schemii.common.api.errors import ApiProblem
from schemii.common.connections.models import PostgresConnectionUpdate
from schemii.common.connections.operations import TargetOperation
from schemii.common.postgres.console.execution import ConsoleQueryResult
from schemii.common.postgres.console.models import (
    ConsoleExecutionCreate,
    ConsoleResultColumn,
)
from schemii.common.query_executions import routes
from schemii.common.query_executions.errors import ConsoleServiceError
from schemii.schemii.ai.action_policy import ActionReference
from schemii.schemii.ai.app_actions import inventory
from schemii.schemii.ai.models import AiCapabilities
from schemii.schemii.ai.service import AiServiceError
from schemii.schemii.console.raw_session import SqlCreate, get_execution, now


def chat_for(ai, actor, workspace, *, inspect_mode="ask"):
    chat = ai.repository.create_chat(
        actor,
        workspace.id,
        "Results",
        "provider",
        "model",
        AiCapabilities(
            structured_data_read=True,
            raw_sql_read=True,
            monitor_queries=True,
            sql_write_execute=True,
            action_modes={
                "connection.inspect": "ask",
                "console.execute": "ask",
                "console.inspect": inspect_mode,
                "query.read": "ask",
                "query.write": "ask",
            },
        ),
    )
    turn, _ = ai.repository.create_turn(actor, chat.id, "Review", None, 5, 3, 100)
    return chat, turn


def save(case, chat, turn, name, args, sources=()):
    return case.ai._save_tool_proposal(
        case.owner, chat, turn.id, name, args, sources=sources
    )


def execute(case, chat, proposal):
    return case.ai.execute(case.owner, chat.id, proposal.id, approve(chat, proposal))


def setup_case(ai, actor, workspace, secondary, session):
    manager = ai.raw_console
    console = ai.services.console
    _, target = console._workspace_target(actor, workspace.id, workspace.revision)
    binding = ai.connection_access.check_operation(
        actor, target.connection_id, TargetOperation.RAW_SESSION
    )
    manager.sessions.pop(session["id"], None)
    session.update(
        id="raw_" + "d" * 32,
        owner=actor,
        workspaceId=workspace.id,
        consoleId="con_" + "b" * 32,
        target=target,
        binding=binding,
        createdAt=now(),
        lastUsedAt=now(),
        used=manager._clock(),
    )
    session["raw"].backend_pid = 123
    manager.sessions[session["id"]] = session
    request = NS(app=NS(state=NS(services=ai.services, raw_console=manager)))
    return NS(
        ai=ai,
        owner=actor,
        workspace=workspace,
        secondary=secondary,
        session=session,
        manager=manager,
        console=console,
        request=request,
        principal=NS(user_id=actor),
        binding=binding,
    )


@pytest.fixture
def case(managed_raw):
    app, auth, _, manager, session = managed_raw
    ai = app.state.ai_service
    services = ai.services
    workspace = services.workspaces.get(session["owner"], session["workspaceId"])
    secondary = add_peer(services.migrations, auth)
    gateway = ConsolePostgresGateway()
    services.postgres.execute_console = (
        lambda target, namespace, statements, **options: gateway.execute_console(
            target, "public", statements, **options
        )
    )
    manager.postgres.console_activity = Mock(return_value={"monitoringAvailable": True})
    result = setup_case(ai, session["owner"], workspace, secondary, session)
    result.auth = auth
    result.gateway = gateway
    return result


def change_source(case, change):
    if change == "grant":
        with case.auth.store.transaction(write=True) as state:
            role = state["roles"]["readers"]
            role["connections"] = [
                g
                for g in role["connections"]
                if g["connection_id"] != case.secondary.id
            ]
    elif change == "revision":
        case.ai.services.connections.update_schemii_owned(
            case.secondary.id,
            PostgresConnectionUpdate(
                expected_revision=case.secondary.revision, name="New revision"
            ),
        )
    else:
        assert change == "stable"


def produce(case, *, raw=False, direct=False, sql="SELECT 7"):
    chat, turn = chat_for(case.ai, case.owner, case.workspace)
    if direct:
        source = save(
            case,
            chat,
            turn,
            "schemii_app_action",
            {
                "operation": "get_connection",
                "args": {"connectionId": case.secondary.id},
            },
        )
        assert execute(case, chat, source).status == "succeeded"
        origin = ActionReference(source.id, source.digest)
    else:
        origin, visible = inventory(case.ai.services, case.owner, "list_connections")
        assert case.secondary.id in str(visible)
    if raw:
        name = "schemii_raw_console"
        arguments = {
            "operation": "execute",
            "sessionId": case.session["id"],
            "expectedRevision": case.session["revision"],
            "sql": sql,
        }
    else:
        name = "schemii_read_query"
        arguments = {"queries": [{"label": "From inventory", "sql": sql}]}
    proposal = save(case, chat, turn, name, arguments, {origin})
    receipt = execute(case, chat, proposal)
    assert receipt.status == "succeeded"
    case.ai.repository.delete_chat(case.owner, chat.id)
    if raw:
        key = receipt.result_summary["id"]
        case.session["executions"][key]["results"][0]["rows"] = [["retained sample"]]
        return {"sessionId": case.session["id"], "executionId": key}
    return receipt.result_summary["results"][0]


def human_read(case):
    execution = case.console.reserve(
        case.owner,
        case.workspace.id,
        ConsoleExecutionCreate(
            console_id="con_" + "a" * 32,
            expected_workspace_revision=case.workspace.revision,
            expected_settings_revision=case.console.settings(case.owner).revision,
            mode="managed_read",
            statements=["SELECT 8"],
        ),
    )
    case.console.run(case.owner, execution.id)
    result = case.console.get(case.owner, case.workspace.id, execution.id).results[0]
    return {"executionId": execution.id, "resultId": result.id}


def page(case, result, cursor=None):
    return routes.get_result_page(
        result["executionId"],
        result["resultId"],
        case.request,
        cursor=cursor,
        principal=case.principal,
    )


def sample(case, chat, turn, args, sources):
    return case.ai._read_tool_result(
        case.owner, chat.id, "schemii_raw_results", args, turn.id, sources=sources
    )


def raw_http(case, args):
    return get_execution(
        case.workspace.id,
        args["sessionId"],
        args["executionId"],
        case.request,
        case.principal,
    )


@pytest.mark.parametrize("path", ["page", "csv", "receipt"])
@pytest.mark.parametrize("change", ["grant", "revision", "stable"])
def test_common_disclosure_retains_approved_inventory(case, path, change):
    result = produce(case)
    human = human_read(case)
    first = page(case, result)
    assert len(first.rows) == 100 and first.next_cursor
    execution = result["executionId"]
    if path == "csv":
        export = case.console.export_csv(
            case.owner, case.workspace.id, execution, result["resultId"]
        )
        assert next(export).startswith(b"value")

    def disclose():
        if path == "csv":
            return next(export)
        if path == "receipt":
            return routes.get_execution(execution, case.request, case.principal)
        return page(case, result, first.next_cursor).rows

    change_source(case, change)
    if change == "stable":
        assert disclose()
    else:
        with pytest.raises((ApiProblem, ConsoleServiceError)) as denied:
            disclose()
        assert denied.value.code == "console_target_changed"
        assert case.secondary.id not in str(denied.value)
        assert result["resultId"] not in case.console._transient_results
    if path == "csv":
        export.close()
    assert len(page(case, human).rows) == 100
    assert len(case.gateway.executed) == 2


@pytest.mark.parametrize("change", ["grant", "revision", "stable"])
@pytest.mark.parametrize("direct", [False, True])
def test_raw_reuse_in_another_chat_after_origin_is_gone(case, direct, change):
    args = produce(case, raw=True, direct=direct)
    chat, turn = chat_for(case.ai, case.owner, case.workspace)
    sources = set()
    answer = sample(case, chat, turn, args, sources)
    assert answer["results"][0]["rows"] == [["retained sample"]]
    assert case.secondary.id not in json.dumps(answer)
    assert case.secondary.id not in json.dumps(raw_http(case, args))
    assert case.ai._delivery_allowed(case.owner, chat.id, sources, case.binding)
    case.ai._store_transient_response(
        case.owner,
        chat.id,
        turn.id,
        "Derived answer",
        binding=case.binding,
        sources=sources,
    )
    saved = save(
        case,
        chat,
        turn,
        "schemii_read_query",
        {"queries": [{"label": "Next", "sql": "SELECT 9"}]},
        sources,
    )
    assert case.secondary.id not in saved.model_dump_json()
    sent = list(case.session["raw"].sent)
    change_source(case, change)
    current = case.ai._delivery_allowed(case.owner, chat.id, sources, case.binding)
    assert current == (change == "stable")
    assert bool(case.ai.transient_responses(case.owner, chat.id)) == current
    if current:
        assert execute(case, chat, saved).status == "succeeded"
        assert sample(case, chat, turn, args, set())["results"]
    else:
        with pytest.raises(AiServiceError):
            execute(case, chat, saved)
        assert not case.gateway.executed
        with pytest.raises(ApiProblem):
            sample(case, chat, turn, args, set())
        with pytest.raises(ApiProblem):
            raw_http(case, args)
    assert case.session["raw"].sent == sent
    assert not case.session["raw"].closed


@pytest.mark.parametrize("change", ["grant", "revision"])
def test_raw_after_sampling_rechecks_before_return(case, change, monkeypatch):
    from schemii.schemii.ai import raw_actions

    args = produce(case, raw=True)
    chat, turn = chat_for(case.ai, case.owner, case.workspace)
    sample_results = raw_actions._sample_results

    def after_wait(*args):
        result = sample_results(*args)
        change_source(case, change)
        return result

    monkeypatch.setattr(raw_actions, "_sample_results", after_wait)
    with pytest.raises(ApiProblem):
        sample(case, chat, turn, args, set())


def test_provider_denied_after_second_chat_receives_rows(case):
    args = produce(case, raw=True, direct=True)
    ai = case.ai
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
    chat, turn = chat_for(ai, case.owner, case.workspace)
    seen = []

    def run(*positional, **options):
        if ai.runtime.run.call_count == 1:
            return tool_reply("schemii_raw_results", args)
        assert "retained sample" in json.dumps(options["messages"])
        change_source(case, "grant")
        seen.append(options["is_authorized"]())
        return PiReply("Derived answer", ())

    ai.runtime.run.side_effect = run
    ai.run_turn(case.owner, chat.id, turn.id)
    assert seen == [False]
    assert not ai.transient_responses(case.owner, chat.id)
    assert "Derived answer" not in str(
        ai.repository.list_messages(case.owner, chat.id, 20)
    )


@pytest.mark.parametrize("path", ["managed", "raw", "pending"])
def test_assistant_sql_cannot_escape_to_plain_history(case, path):
    sql = "SELECT 'contributing_source_sql'"
    args = produce(case, raw=path != "managed", sql=sql)
    chat, turn = chat_for(case.ai, case.owner, case.workspace)
    if path != "managed":
        assert sample(case, chat, turn, args, set())["results"]
    human_read(case)
    body = SqlCreate(sql="SELECT 88")
    receipt = case.manager.reserve(case.session, body)
    case.manager.run(case.session, receipt, body)
    change_source(case, "grant")
    if path == "pending":
        pending = case.manager.view(case.session)["pendingStatements"]
        assert "SELECT 88" in str(pending)
        assert "contributing_source_sql" not in str(pending)
    else:
        history = case.console.history(case.owner, case.workspace.id, None)
        assert {entry.sql for entry in history} >= {"SELECT 88", "SELECT 8"}
        assert "contributing_source_sql" not in str(history)
    assert (
        raw_http(case, {"executionId": receipt["id"], "sessionId": case.session["id"]})[
            "status"
        ]
        == "succeeded"
    )
    case.manager.close_session(case.session)
    assert case.session["raw"].closed


@pytest.mark.parametrize("path", ["managed", "write", "raw"])
def test_later_approved_query_inherits_sampled_sources(case, path):
    args = produce(case, raw=True, direct=True)
    chat, turn = chat_for(case.ai, case.owner, case.workspace)
    sources = set()
    sample(case, chat, turn, args, sources)
    if path == "write":
        native = FakeConsoleTransaction()
        native.execute = Mock(
            return_value=(
                ConsoleQueryResult(
                    statement_index=0,
                    command="UPDATE",
                    columns=(ConsoleResultColumn(name="id", data_type="integer"),),
                    rows=((7,),),
                    truncated=False,
                ),
            )
        )
        case.ai.services.postgres.open_console_transaction = lambda *_: native
        proposal = save(
            case,
            chat,
            turn,
            "schemii_execute_write",
            {"statements": ["UPDATE items SET id=7 RETURNING id"]},
            sources,
        )
    elif path == "raw":
        proposal = save(
            case,
            chat,
            turn,
            "schemii_raw_console",
            {
                "operation": "execute",
                "sessionId": args["sessionId"],
                "expectedRevision": case.session["revision"],
                "sql": "SELECT 9",
            },
            sources,
        )
    else:
        proposal = save(
            case,
            chat,
            turn,
            "schemii_read_query",
            {"queries": [{"label": "Derived", "sql": "SELECT 9"}]},
            sources,
        )
    operation = execute(case, chat, proposal)
    assert operation.status == "succeeded"
    if path == "raw":
        derived = dict(args, executionId=operation.result_summary["id"])
        assert raw_http(case, derived)["results"]
    else:
        if path == "write":
            assert native.committed
            key = operation.result_summary["executionId"]
            receipt = case.console.get(case.owner, case.workspace.id, key)
            derived = {"executionId": key, "resultId": receipt.results[0].id}
        else:
            derived = operation.result_summary["results"][0]
        assert page(case, derived).rows
    change_source(case, "grant")
    visible, _ = case.ai.visible_history(case.owner, chat.id, [proposal], [operation])
    assert visible[0].details == {}
    with pytest.raises(ApiProblem):
        if path == "raw":
            raw_http(case, derived)
        else:
            page(case, derived)


def test_query_activity_propagates_sources_and_cancel_stays_owner_only(case):
    key = produce(case)["executionId"]
    chat, turn = chat_for(case.ai, case.owner, case.workspace)
    with pytest.raises(ConsoleServiceError):
        case.console.get("somebody-else", case.workspace.id, key)
    sources = set()
    case.ai._read_tool_result(
        case.owner,
        chat.id,
        "schemii_query_activity",
        {"executionId": key},
        turn.id,
        sources=sources,
    )
    assert case.ai._delivery_allowed(case.owner, chat.id, sources, case.binding)
    change_source(case, "revision")
    assert not case.ai._delivery_allowed(case.owner, chat.id, sources, case.binding)
    with pytest.raises(ConsoleServiceError):
        case.console.cancel_owned("somebody-else", key)
    acknowledgement = case.console.cancel(case.owner, case.workspace.id, key)
    assert acknowledgement.model_dump() == {"id": key, "status": "succeeded"}


def test_inspection_of_another_chats_receipt_needs_its_sources(case):
    args = produce(case, raw=True)
    chat, turn = chat_for(case.ai, case.owner, case.workspace)
    proposed = save(
        case, chat, turn, "schemii_raw_console", dict(args, operation="inspect")
    )
    assert proposed.details["executionId"] == args["executionId"]
    change_source(case, "grant")
    visible, _ = case.ai.visible_history(case.owner, chat.id, [proposed], [])
    assert visible[0].details == {}
    with pytest.raises(AiServiceError):
        execute(case, chat, proposed)
    assert not case.manager.postgres.console_activity.called


def test_automatic_inspection_carries_receipt_sources_into_the_next_approval(case):
    args = produce(case, raw=True)
    ai = case.ai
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
    chat, turn = chat_for(ai, case.owner, case.workspace, inspect_mode="automatic")
    ai.runtime.run.side_effect = [
        tool_reply("schemii_raw_console", dict(args, operation="inspect")),
        tool_reply(
            "schemii_read_query", {"queries": [{"label": "Derived", "sql": "SELECT 9"}]}
        ),
    ]
    ai.run_turn(case.owner, chat.id, turn.id)
    inspected, derived = ai.repository.list_proposals(case.owner, chat.id)
    assert inspected.status == "succeeded" and derived.status == "pending"
    assert set(inspected.source_evidence) <= set(derived.source_evidence)
    assert case.secondary.id not in derived.model_dump_json()
    change_source(case, "grant")
    with pytest.raises(AiServiceError):
        execute(case, chat, derived)
    assert not case.gateway.executed


@pytest.mark.parametrize(
    "damage", ["missing", "empty", "no_primary", "digest", "operation"]
)
def test_incomplete_raw_evidence_denies_disclosure(case, damage):
    args = produce(case, raw=True)
    retained = case.session["executionSources"]
    key = args["executionId"]
    previous = retained.pop(key)
    assert {item.profile_id for item in previous} == {
        case.secondary.id,
        case.binding.identity.profile_id,
    }
    if damage == "empty":
        retained[key] = ()
    elif damage == "no_primary":
        retained[key] = tuple(
            item for item in previous if item.profile_id == case.secondary.id
        )
    elif damage == "digest":
        retained[key] = (replace(previous[0], digest="wrong"), *previous[1:])
    elif damage == "operation":
        retained[key] = (replace(previous[0], operations=("invalid",)), *previous[1:])
    with pytest.raises(ApiProblem) as denied:
        raw_http(case, args)
    assert denied.value.code == (
        "console_execution_not_found"
        if damage == "missing"
        else "console_connection_changed"
    )
    assert not case.session["raw"].closed


def test_missing_raw_evidence_does_not_dispatch_or_strand_a_session(case):
    body = SqlCreate(sql="SELECT 8")
    receipt = case.manager.reserve(case.session, body)
    case.session["executionSources"].pop(receipt["id"])
    case.manager.run(case.session, receipt, body)
    assert receipt["status"] == "failed"
    assert not case.session["operation"].locked()
    assert not case.session["raw"].sent
    assert not case.console.history(case.owner, case.workspace.id, None)


def test_raw_evidence_expires_with_its_receipt(case):
    args = produce(case, raw=True)
    for _ in range(20):
        body = SqlCreate(sql="SELECT 8")
        receipt = case.manager.reserve(case.session, body)
        case.manager.run(case.session, receipt, body)
    retained = case.session["executionSources"]
    assert len(retained) == 20
    assert retained.keys() == case.session["executions"].keys()
    assert args["executionId"] not in retained
    assert not any(retained.values())
