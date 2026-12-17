"""HTTP and assistant readers share retained, operation-specific console access."""

import json
from dataclasses import replace
from types import SimpleNamespace as NS
from unittest.mock import Mock

import pytest

from schemii.common.api.errors import ApiProblem
from schemii.common.connections.operations import TargetOperation as Op
from schemii.schemii.ai.models import AiCapabilities
from schemii.schemii.ai.raw_actions import execute
from schemii.schemii.ai.service import AiServiceError
from schemii.schemii.console.raw_session import SqlCreate, get_execution, now
from test_ai_app_lifecycle import approve
from test_assistant_target_operations import change_generation, disable
from test_raw_console import managed_raw as managed_raw, policy_fixture, revoke_grant


@pytest.fixture
def case(managed_raw):
    app, auth, _, manager, session = managed_raw
    owner, workspace = session["owner"], session["workspaceId"]
    ai = app.state.ai_service
    chat = ai.repository.create_chat(
        owner,
        workspace,
        "Console",
        "provider",
        "model",
        AiCapabilities(
            structured_data_read=True,
            action_modes={
                "console.inspect": "ask",
                "console.explain": "ask",
                "query.explain": "ask",
                "console.close": "ask",
                "console.cancel": "ask",
            },
        ),
    )
    turn, _ = ai.repository.create_turn(owner, chat.id, "Review", None, 10, 10, 100)
    del manager.sessions[session["id"]]
    _, peer = policy_fixture()
    for letter, item in (("a", session), ("b", peer)):
        item.update(
            id="raw_" + letter * 32,
            owner=owner,
            workspaceId=workspace,
            consoleId="con_" + letter * 32,
            target=session["target"],
            binding=session["binding"],
            createdAt=now(),
            lastUsedAt=now(),
            used=manager._clock(),
        )
        item["raw"].backend_pid = 1
        manager.sessions[item["id"]] = item
    manager.postgres.console_activity = Mock(return_value={"monitoringAvailable": True})

    def retain(sql, item=session):
        body = SqlCreate(sql=sql)
        receipt = manager.reserve(item, body)
        manager.run(item, receipt, body)
        assert receipt["status"] == "succeeded"
        for result in receipt["results"]:
            result["rows"] = [[result["command"] + " sample"]]
        return receipt

    def sample(receipt):
        return ai._read_tool_result(
            owner,
            chat.id,
            "schemii_raw_results",
            {"sessionId": receipt["sessionId"], "executionId": receipt["id"]},
            turn.id,
        )

    def http(receipt):
        return get_execution(
            workspace,
            receipt["sessionId"],
            receipt["id"],
            NS(app=app),
            NS(user_id=owner),
        )

    def action(operation, **options):
        current = ai.repository.get_chat(owner, chat.id)
        proposal = ai._save_tool_proposal(
            owner,
            current,
            turn.id,
            "schemii_raw_console",
            {
                "operation": operation,
                "sessionId": session["id"],
                "expectedRevision": session["revision"],
                **options,
            },
        )
        return ai.execute(owner, chat.id, proposal.id, approve(current, proposal))

    return NS(
        ai=ai,
        owner=owner,
        chat=chat,
        manager=manager,
        session=session,
        peer=peer,
        auth=auth,
        retain=retain,
        sample=sample,
        http=http,
        action=action,
    )


def test_plan_access_matches_http_without_losing_other_receipts(case, monkeypatch):
    # Reading a retained result is independent of permission to issue new SQL.
    case.ai.repository.update_chat_policy(
        case.owner,
        case.chat.id,
        case.chat.revision,
        AiCapabilities(structured_data_read=True),
    )
    ordinary = case.retain("SELECT 1")
    plan = case.retain("SELECT 2; EXPLAIN ANALYZE SELECT 3")
    peer = case.retain("SELECT 4", case.peer)
    sent = case.session["raw"].sent.copy()
    assert case.http(plan)["results"][-1]["rows"] == [["EXPLAIN sample"]]
    assert case.sample(plan)["results"][-1]["rows"] == [["EXPLAIN sample"]]

    disable(monkeypatch, Op.EXPLAIN)
    for read in (case.http, case.sample):
        with pytest.raises(ApiProblem) as denied:
            read(plan)
        assert denied.value.code == "target_operation_unsupported"
        assert "sample" not in str(denied.value)
        assert read(ordinary)["results"][0]["rows"] == [["SELECT sample"]]
        assert read(peer)["results"][0]["rows"] == [["SELECT sample"]]
    assert case.session["raw"].sent == sent
    assert case.session["raw"].transaction_status == "intrans"
    assert not case.peer["raw"].closed


def test_explain_approval_retains_metadata_without_granting_result_access(case):
    case.ai.repository.update_chat_policy(
        case.owner,
        case.chat.id,
        case.chat.revision,
        AiCapabilities(action_modes=case.chat.capabilities.action_modes),
    )
    summary = case.action("explain", sql="SELECT 1").result_summary
    assert summary["status"] == "succeeded"
    assert summary["sessionId"] == case.session["id"]
    assert not {"results", "notices", "errorMessage"}.intersection(summary)
    assert case.http(summary)["results"][0]["command"] == "EXPLAIN"
    with pytest.raises(AiServiceError) as denied:
        case.sample(summary)
    assert denied.value.code == "ai_permission_required"


@pytest.mark.parametrize(
    ("change", "code"),
    [
        ("explain", "target_operation_unsupported"),
        ("ai", "target_operation_unsupported"),
        ("generation", "console_connection_changed"),
        ("grant", "console_connection_revoked"),
        ("structured", "ai_permission_changed"),
        ("close", "console_execution_not_found"),
        ("evict", "console_execution_not_found"),
    ],
)
def test_delivery_rechecks_after_sampling(case, monkeypatch, change, code):
    receipt = case.retain("SELECT 1; EXPLAIN SELECT 2")
    sampled = []

    class Row(list):
        def __iter__(self):
            if not sampled:
                sampled.append(True)
                if change == "explain":
                    disable(monkeypatch, Op.EXPLAIN)
                elif change == "ai":
                    disable(monkeypatch, Op.AI_READ)
                elif change == "generation":
                    change_generation(monkeypatch)
                elif change == "grant":
                    revoke_grant(case.auth)
                elif change == "structured":
                    case.ai.repository.update_chat_policy(
                        case.owner, case.chat.id, case.chat.revision, AiCapabilities()
                    )
                elif change == "close":
                    case.manager.close_session(case.session)
                else:
                    for _ in range(20):
                        case.retain("SELECT 3")
            return super().__iter__()

    receipt["results"][-1]["rows"] = [Row(["sensitive plan"])]
    sent = case.session["raw"].sent.copy()
    with pytest.raises(ApiProblem) as denied:
        case.sample(receipt)
    assert sampled
    assert denied.value.code == code
    assert "sample" not in str(denied.value) and "sensitive" not in str(denied.value)
    if change == "evict":
        assert receipt["id"] not in case.session["plans"]
        assert case.session["raw"].sent == sent + ["SELECT 3"] * 20
    else:
        assert case.session["raw"].sent == sent
    assert case.session["raw"].closed == (change in {"generation", "grant", "close"})
    assert not case.session["operation"].locked()
    assert not case.peer["raw"].closed


def test_reviewed_binding_must_match_the_session_before_dispatch(case):
    session = case.session
    binding = session["binding"]
    previous = replace(binding, identity=replace(binding.identity, revision=2))
    action = {
        "operation": "explain",
        "sessionId": session["id"],
        "expectedRevision": session["revision"],
        "sql": "SELECT 1",
    }
    with pytest.raises(ApiProblem) as denied:
        execute(case.ai, case.owner, case.chat, action, lambda: True, expected=previous)
    assert denied.value.code == "console_connection_changed"
    assert not session["raw"].sent and not session["executions"]
    assert not session["raw"].closed and not session["operation"].locked()


@pytest.mark.parametrize("operation", ["inspect", "explain"])
def test_raw_receipt_is_checked_after_wait_before_saving(case, monkeypatch, operation):
    if operation == "inspect":
        plan = case.retain("EXPLAIN SELECT 1")
        options = {"executionId": plan["id"]}
        wait = "activity"
    else:
        options = {"sql": "SELECT 1"}
        wait = "run"
    original = getattr(case.manager, wait)

    def revoke_after_wait(*args, **kwargs):
        result = original(*args, **kwargs)
        disable(monkeypatch, Op.EXPLAIN)
        return result

    monkeypatch.setattr(case.manager, wait, revoke_after_wait)
    with pytest.raises((ApiProblem, AiServiceError)) as denied:
        case.action(operation, **options)
    assert denied.value.code == (
        "target_operation_unsupported"
        if operation == "inspect"
        else "ai_request_cancelled"
    )
    (saved,) = case.ai.repository.list_operations(case.owner, case.chat.id)
    assert saved.status == "failed" and saved.result_summary is None
    assert len(case.session["executions"]) == 1
    assert not case.session["operation"].locked() and not case.session["raw"].closed
    assert not case.peer["raw"].closed


def test_inspect_is_metadata_only_and_cleanup_does_not_need_plan_access(
    case, monkeypatch
):
    plan = case.retain("EXPLAIN SELECT 1")
    plan.update(notices=[{"message": "private notice"}], errorMessage="private error")
    inspected = case.action("inspect", executionId=plan["id"]).result_summary
    assert inspected["execution"]["status"] == "succeeded"
    assert "sample" not in json.dumps(inspected)
    assert "private" not in json.dumps(inspected)
    disable(monkeypatch, Op.EXPLAIN)
    with pytest.raises(ApiProblem) as denied:
        case.action("inspect", executionId=plan["id"])
    assert denied.value.code == "target_operation_unsupported"
    assert case.action("cancel").result_summary["cancelRequested"]
    assert case.action("close").result_summary["closed"]
    assert case.session["raw"].closed and not case.peer["raw"].closed
