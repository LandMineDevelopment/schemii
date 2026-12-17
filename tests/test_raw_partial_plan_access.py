"""A later syntax error must not change the authority of earlier raw commands."""

import pytest

from schemii.common.api.errors import ApiProblem
from schemii.common.connections.operations import TargetOperation as Op
from schemii.schemii.console.raw_session import SqlCreate
from test_ai_raw_plan_access import case as case
from test_assistant_target_operations import disable
from test_raw_console import managed_raw as managed_raw, policy_fixture


SPLIT_MODES = ("manual", "each_statement")
INVALID = "SELECT fail FROM"


@pytest.mark.parametrize("mode", SPLIT_MODES)
@pytest.mark.parametrize(
    "prefix", ["EXPLAIN SELECT 1", "SELECT 1; /* plan */ EXPLAIN ANALYZE SELECT 2"]
)
def test_partial_script_requires_plan_access_before_claim(
    managed_raw, monkeypatch, mode, prefix
):
    _, _, _, manager, session = managed_raw
    disable(monkeypatch, Op.EXPLAIN)
    body = SqlCreate(sql=f"{prefix}; {INVALID}", commit_mode=mode)
    with pytest.raises(ApiProblem) as denied:
        manager.reserve(session, body)
    assert denied.value.code == "target_operation_unsupported"
    assert not session["raw"].sent and not session["executions"]
    assert not session["operation"].locked() and session["revision"] == 1


@pytest.mark.parametrize("mode", SPLIT_MODES)
@pytest.mark.parametrize("reader", ["http", "sample"])
def test_partial_plan_fences_all_rows_and_diagnostics_until_eviction(
    case, monkeypatch, mode, reader
):
    session = case.session
    raw = session["raw"]
    execute = raw.execute

    def with_rows(statement, publish):
        result = execute(statement, publish)
        if statement == INVALID:
            result.update(sqlstate="42601", errorMessage="private syntax diagnostic")
        elif statement != "BEGIN":
            result["results"][0]["rows"] = [[statement.split()[0] + " sample"]]
        return result

    raw.execute = with_rows
    body = SqlCreate(
        sql=f"SELECT 1; EXPLAIN ANALYZE SELECT 2; {INVALID}; SELECT 3", commit_mode=mode
    )
    receipt = case.manager.reserve(session, body)
    case.manager.run(session, receipt, body)
    assert raw.sent == (["BEGIN"] if mode == "manual" else []) + [
        "SELECT 1",
        "EXPLAIN ANALYZE SELECT 2",
        INVALID,
    ]
    assert receipt["sqlstate"] == "42601" and receipt["completedStatements"] == 2
    assert receipt["transactionStatus"] == ("inerror" if mode == "manual" else "idle")
    read = getattr(case, reader)
    result = read(receipt)
    assert result["status"] == "failed"
    assert result["errorMessage"] == "private syntax diagnostic"
    assert [item["rows"] for item in result["results"]] == [
        [["SELECT sample"]],
        [["EXPLAIN sample"]],
    ]
    sent = raw.sent.copy()
    disable(monkeypatch, Op.EXPLAIN)
    with pytest.raises(ApiProblem) as denied:
        read(receipt)
    assert denied.value.code == "target_operation_unsupported"
    assert raw.sent == sent and not raw.closed
    assert not case.peer["raw"].sent and not case.peer["raw"].closed
    assert receipt["id"] in session["plans"]
    for _ in range(20):
        case.retain("ROLLBACK" if raw.transaction_status == "inerror" else "SELECT 4")
    assert len(session["executions"]) == 20 and not session["plans"]
    with pytest.raises(ApiProblem) as gone:
        read(receipt)
    assert gone.value.code == "console_execution_not_found"


@pytest.mark.parametrize("mode", SPLIT_MODES)
@pytest.mark.parametrize("stop_after", ["SELECT 1", "EXPLAIN SELECT 2"])
def test_partial_plan_rechecks_before_each_dispatch(
    case, monkeypatch, mode, stop_after
):
    raw = case.session["raw"]
    execute = raw.execute
    statements = ["SELECT 1", "EXPLAIN SELECT 2", INVALID]
    body = SqlCreate(sql="; ".join(statements), commit_mode=mode)
    receipt = case.manager.reserve(case.session, body)
    running_denials = []

    def revoke(statement, publish):
        result = execute(statement, publish)
        if statement == stop_after:
            disable(monkeypatch, Op.EXPLAIN)
            for read in (case.http, case.sample):
                with pytest.raises(ApiProblem) as denied:
                    read(receipt)
                running_denials.append(denied.value.code)
        return result

    raw.execute = revoke
    case.manager.run(case.session, receipt, body)
    count = statements.index(stop_after) + 1
    assert running_denials == ["target_operation_unsupported"] * 2
    assert raw.sent == (["BEGIN"] if mode == "manual" else []) + statements[:count]
    assert receipt["status"] == "failed" and receipt["completedStatements"] == count
    assert not case.session["operation"].locked() and not raw.closed
    for read in (case.http, case.sample):
        with pytest.raises(ApiProblem) as denied:
            read(receipt)
        assert denied.value.code == "target_operation_unsupported"


@pytest.mark.parametrize("mode", SPLIT_MODES)
def test_quoted_plan_text_keeps_ordinary_syntax_diagnostics(case, monkeypatch, mode):
    disable(monkeypatch, Op.EXPLAIN)
    first = "SELECT $$text; EXPLAIN SELECT 1$$"
    body = SqlCreate(sql=f"{first}; {INVALID}", commit_mode=mode)
    receipt = case.manager.reserve(case.session, body)
    case.manager.run(case.session, receipt, body)
    assert case.session["raw"].sent == (["BEGIN"] if mode == "manual" else []) + [
        first,
        INVALID,
    ]
    for read in (case.http, case.sample):
        result = read(receipt)
        assert result["status"] == "failed" and len(result["results"]) == 1
        assert result["errorMessage"] == "deliberate failure"


@pytest.mark.parametrize("mode", SPLIT_MODES)
def test_scanner_failure_is_a_failed_receipt_without_dispatch(mode):
    manager, session = policy_fixture()
    body = SqlCreate(sql="SELECT 1; /* unterminated", commit_mode=mode)
    receipt = manager.reserve(session, body)
    manager.run(session, receipt, body)
    assert receipt["status"] == "failed" and "unterminated" in receipt["errorMessage"]
    assert not session["raw"].sent and not session["operation"].locked()


def test_whole_run_keeps_a_single_failing_batch_and_rolls_back(case, monkeypatch):
    disable(monkeypatch, Op.EXPLAIN)
    body = SqlCreate(sql=f"EXPLAIN SELECT 1; {INVALID}", commit_mode="whole_run")
    receipt = case.manager.reserve(case.session, body)
    case.manager.run(case.session, receipt, body)
    assert case.session["raw"].sent == ["BEGIN", body.sql, "ROLLBACK"]
    assert receipt["status"] == "failed" and not receipt["results"]
    with pytest.raises(ApiProblem) as denied:
        case.manager.reserve(
            case.session,
            SqlCreate(sql="SELECT 1; EXPLAIN SELECT 2", commit_mode="whole_run"),
        )
    assert denied.value.code == "target_operation_unsupported"


def test_automatic_commit_policy_checks_transaction_units_in_partial_script():
    manager, session = policy_fixture()
    body = SqlCreate(sql=f"BEGIN; {INVALID}", commit_mode="each_statement")
    with pytest.raises(ApiProblem) as denied:
        manager.reserve(session, body)
    assert denied.value.code == "console_commit_policy_conflict"
    assert not session["executions"] and not session["operation"].locked()
