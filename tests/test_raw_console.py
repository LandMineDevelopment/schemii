"""Raw SQL protocol, transaction policies and owner transaction review regressions."""
from collections import OrderedDict
from contextlib import closing
from types import SimpleNamespace
import threading

import pytest
from psycopg import pq

from schemii.common.api.errors import ApiProblem
from schemii.common.backends import TargetIdentity, TargetResource
from schemii.common.connections.operations import TargetBinding, TargetOperation
from schemii.common.postgres.console.raw import RawSession
from schemii.common.postgres.errors import PostgresConsoleCancelledError
from schemii.schemii.console.raw_session import RawSessionService, SqlCreate


class PgResult:
    def __init__(self, status, rows=(), command=b"SELECT 1", error=None):
        self.status, self.rows, self.command_status = status, rows, command
        self.nfields = 1 if rows or status == pq.ExecStatus.TUPLES_OK else 0
        self.ntuples = len(rows)
        self.command_tuples = 1
        self.error_message = b"error"
        self.error = error
    def fname(self, index): return b"value"
    def ftype(self, index): return 25
    def get_value(self, row, col): return self.rows[row][col]
    def error_field(self, key):
        return self.error[0] if key == pq.DiagnosticField.MESSAGE_PRIMARY else self.error[1]


def wire_session(monkeypatch, responses, row_limit=2, byte_limit=256):
    from schemii.common.postgres.console import raw as module
    monkeypatch.setattr(module.generators, "send", lambda pg: "send")
    monkeypatch.setattr(module.generators, "fetch", lambda pg: "fetch")
    pending = iter(responses + [None])
    sent = []
    connection = SimpleNamespace(
        info=SimpleNamespace(encoding="utf-8", transaction_status=SimpleNamespace(name="IDLE")),
        pgconn=SimpleNamespace(send_query=sent.append, set_single_row_mode=lambda: None),
        wait=lambda action: next(pending) if action == "fetch" else None,
    )
    session = RawSession.__new__(RawSession)
    session.connection, session.row_limit, session.byte_limit = connection, row_limit, byte_limit
    session._dispatch_lock = threading.RLock()
    session._cancelled = threading.Event()
    return session, sent


def test_raw_wire_preserves_sql_and_consumes_all_returning_rows(monkeypatch):
    responses = [PgResult(pq.ExecStatus.SINGLE_TUPLE, [(str(i).encode(),)]) for i in range(5)]
    responses += [PgResult(pq.ExecStatus.TUPLES_OK)]
    session, sent = wire_session(monkeypatch, responses)
    sql = "/* untouched */ UPDATE things SET x=x+1 RETURNING x;"
    result = session.execute(sql, lambda _: None)
    assert sent == [sql.encode()]
    assert result["errorMessage"] is None
    assert result["results"][0]["rows"] == [["0"], ["1"]]
    assert result["results"][0]["rowCount"] == 5
    assert result["results"][0]["truncated"] is True


def test_raw_wire_keeps_server_error_and_prior_command_receipts(monkeypatch):
    session, _ = wire_session(monkeypatch, [PgResult(pq.ExecStatus.COMMAND_OK, command=b"CREATE TABLE"),
        PgResult(pq.ExecStatus.FATAL_ERROR, error=(b"permission denied", b"42501"))])
    result = session.execute("CREATE TABLE x(a int); DROP TABLE private", lambda _: None)
    assert result["sqlstate"] == "42501"
    assert result["errorMessage"] == "permission denied"
    assert result["results"][0]["command"] == "CREATE TABLE"


def test_protocol_copy_does_not_execute_any_part_without_transfer_endpoint(monkeypatch):
    session, sent = wire_session(monkeypatch, [])
    result = session.execute("CREATE TABLE x(a int); COPY x TO STDOUT", lambda _: None)
    assert sent == []
    assert "no commands" in result["errorMessage"]


class PolicyRaw:
    def __init__(self):
        self.transaction_status = "idle"
        self.sent = []
        self.closed = False
        self.byte_limit = 4096
        self.connection = SimpleNamespace(add_notice_handler=lambda fn: None, remove_notice_handler=lambda fn: None)
    def begin_operation(self):
        pass
    def close(self):
        self.closed = True
    def rollback(self):
        self.execute("ROLLBACK", lambda _: None)
    def execute(self, sql, publish):
        self.sent.append(sql)
        command = sql.split()[0].upper()
        if command == "BEGIN": self.transaction_status = "intrans"
        if command in {"COMMIT", "ROLLBACK"}: self.transaction_status = "idle"
        failure = "fail" in sql
        if failure and self.transaction_status == "intrans": self.transaction_status = "inerror"
        return {"results": [] if failure else [{"command": command, "rows": [], "columns": []}],
                "errorMessage": "deliberate failure" if failure else None,
                "sqlstate": "XX000" if failure else None, "transactionStatus": self.transaction_status}


def policy_fixture():
    target = SimpleNamespace(connection_id="pg_test", connection_owner_id="me",
                             connection_revision=1, database="test", namespace="public")
    console = SimpleNamespace(_repository=SimpleNamespace(record_history=lambda *args: None),
                              _query_history_limit=20, _workspace=lambda *args: target)
    profile = SimpleNamespace(owner_id="me", revision=1, database="test")

    def check(owner, identifier, operation, *, expected=None):
        assert operation in {TargetOperation.RAW_SESSION, TargetOperation.EXPLAIN,
                             TargetOperation.BULK_IMPORT, TargetOperation.CSV_EXPORT}
        binding = TargetBinding(owner, "schemii", TargetIdentity(
            TargetResource("postgresql", ("test",)), profile.owner_id, identifier, profile.revision, "reader"))
        if expected is not None:
            expected.require_current(binding)
        return binding

    service = RawSessionService(console, SimpleNamespace(get=lambda *args: profile, check_operation=check), None)
    session = dict(id="raw_test", owner="me", workspaceId="ws_test", raw=PolicyRaw(), target=target,
                   binding=check("me", target.connection_id, TargetOperation.RAW_SESSION),
                   status="open", revision=1, operation=threading.Lock(), signalLock=threading.RLock(),
                   executions=OrderedDict(), tickets=OrderedDict(), currentExecutionId=None,
                   pendingStatements=[], pendingStatementsTruncated=False, transactionStartedAt=None)
    return service, session


@pytest.fixture
def managed_raw():
    from tests.test_schemii_managed_background_connections import _application

    app, auth, profile, workspace, _ = _application()
    manager = app.state.raw_console
    _, session = policy_fixture()
    _, target = manager.console._workspace_target("reader", workspace.id, workspace.revision)
    binding = manager.connections.check_operation("reader", profile.id, TargetOperation.RAW_SESSION)
    session.update(owner="reader", workspaceId=workspace.id, target=target, used=manager._clock(),
                   binding=binding)
    manager.sessions[session["id"]] = session
    return app, auth, profile, manager, session


def revoke_grant(auth):
    with auth.store.transaction(write=True) as state:
        state["roles"]["readers"]["connections"] = []


@pytest.mark.parametrize(("action", "sql", "operation"), [
    ("plan", "EXPLAIN SELECT 1", TargetOperation.EXPLAIN),
    ("upload", "COPY items FROM STDIN", TargetOperation.BULK_IMPORT),
    ("download", "COPY items TO STDOUT", TargetOperation.CSV_EXPORT),
])
def test_raw_secondary_operations_are_not_granted_by_session_access(managed_raw, monkeypatch, action, sql, operation):
    from schemii.common.postgres.adapter import PostgresAdapter

    _, _, _, manager, session = managed_raw
    session["raw"].transaction_status = "intrans"
    monkeypatch.setattr(PostgresAdapter, "operations", PostgresAdapter.operations - {operation})
    with pytest.raises(ApiProblem) as denied:
        if action == "plan":
            manager.reserve(session, SqlCreate(sql=sql))
        else:
            manager.ticket(session, SqlCreate(sql=sql), action)
    assert denied.value.code == "target_operation_unsupported"
    assert not session["tickets"] and not session["executions"]
    assert not session["operation"].locked() and not session["raw"].sent
    assert not session["raw"].closed and session["raw"].transaction_status == "intrans"


@pytest.mark.parametrize("change", ["grant", "revision"])
@pytest.mark.parametrize("running", [False, True])
def test_secondary_check_retires_session_on_target_loss(managed_raw, monkeypatch, running, change):
    from schemii.common.connections.models import PostgresConnectionUpdate

    app, auth, profile, manager, session = managed_raw
    raw = session["raw"]
    raw.transaction_status = "intrans"
    if running:
        identifier = manager.ticket(session, SqlCreate(sql="COPY items TO STDOUT"), "download")["id"]
        ticket = session["tickets"][identifier]
        stream = manager.download(session, ticket)

    check = manager.connections.check_operation

    def lose_target(owner, identifier, operation, **kwargs):
        if operation != TargetOperation.RAW_SESSION:
            if change == "grant":
                revoke_grant(auth)
            else:
                app.state.services.connections.update_schemii_owned(
                    profile.id, PostgresConnectionUpdate(expected_revision=profile.revision, name="Changed"))
        return check(owner, identifier, operation, **kwargs)

    monkeypatch.setattr(manager.connections, "check_operation", lose_target)
    with pytest.raises(ApiProblem) as denied:
        if running:
            next(stream)
        else:
            manager.reserve(session, SqlCreate(sql="EXPLAIN SELECT 1"))
    assert denied.value.code == ("console_connection_revoked" if change == "grant" else "console_connection_changed")
    assert raw.closed and not raw.sent and not manager.sessions
    assert session["status"] == "closed" and not session["operation"].locked()
    if running:
        assert ticket["status"] == "failed"


def test_copy_download_batches_small_blocks_and_splits_large_rows_without_losing_bytes():
    manager, session = policy_fixture()
    blocks = [bytes(range(32))] * 4097 + [bytes(range(256)) * 1025, b"tail"]
    session["raw"].copy_download = lambda sql: (block for block in blocks)
    identifier = manager.ticket(session, SqlCreate(sql="COPY items TO STDOUT"), "download")["id"]
    ticket = session["tickets"][identifier]
    checks = []
    stream = manager.download(session, ticket, check_session=lambda: checks.append(True))
    chunks = list(stream)
    assert b"".join(chunks) == b"".join(blocks)
    assert max(map(len, chunks)) <= 64 * 1024
    assert len(checks) == 2 + 2 * len(chunks)  # BEGIN, dispatch, delivery and resume
    assert len(checks) < 64
    assert ticket["status"] == "succeeded" and not session["operation"].locked()
    assert session["raw"].transaction_status == "intrans"


def test_copy_download_rechecks_after_backpressure_before_reading_another_batch(managed_raw):
    _, auth, _, manager, session = managed_raw
    fetched = []

    def download(sql):
        for i in range(4097):
            fetched.append(i)
            yield b"x"

    session["raw"].copy_download = download
    identifier = manager.ticket(session, SqlCreate(sql="COPY items TO STDOUT"), "download")["id"]
    ticket = session["tickets"][identifier]
    with closing(manager.download(session, ticket)) as stream:
        assert next(stream) == b"x"
        batch = next(stream)
        assert 1 < len(batch) <= 256
        revoke_grant(auth)
        with pytest.raises(ApiProblem) as denied:
            next(stream)
    assert denied.value.code == "console_connection_revoked"
    assert len(fetched) == 1 + len(batch)
    assert ticket["status"] == "failed" and session["raw"].closed
    assert not session["operation"].locked() and not manager.sessions


def test_copy_disconnect_stops_buffering_even_if_a_native_read_returns_late():
    manager, session = policy_fixture()
    events = []

    def download(sql):
        try:
            yield b"first"
            yield b"buffered"
            stream.cancel()
            yield b"late"
            pytest.fail("read after cancellation")
        finally:
            events.append("closed")

    raw = session["raw"]
    raw.copy_download = download
    raw.cancel = lambda: events.append("cancelled")
    identifier = manager.ticket(session, SqlCreate(sql="COPY items TO STDOUT"), "download")["id"]
    ticket = session["tickets"][identifier]
    with closing(manager.download(session, ticket)) as stream:
        assert next(stream) == b"first"
        with pytest.raises(PostgresConsoleCancelledError):
            next(stream)
    assert events == ["cancelled", "closed"]
    assert ticket["status"] == "failed" and session["status"] == "open"
    assert not session["operation"].locked()


def test_copy_download_rechecks_after_fetch_and_retires_revoked_session(managed_raw):
    _, auth, _, manager, session = managed_raw
    raw = session["raw"]
    closed = []

    def download(sql):
        try:
            yield b"first row"
            revoke_grant(auth)
            yield b"withheld row"
        finally:
            closed.append(True)

    raw.copy_download = download
    identifier = manager.ticket(session, SqlCreate(sql="COPY items TO STDOUT"), "download")["id"]
    ticket = session["tickets"][identifier]
    stream = manager.download(session, ticket)
    assert next(stream) == b"first row"
    with pytest.raises(ApiProblem) as denied:
        next(stream)
    assert denied.value.code == "console_connection_revoked"
    assert closed == [True] and raw.closed and ticket["status"] == "failed"
    assert not session["operation"].locked() and not manager.sessions


@pytest.mark.parametrize("change", ["none", "grant", "disabled", "product", "revision", "owner", "workspace"])
def test_raw_worker_rechecks_reserved_target_before_begin(managed_raw, change, monkeypatch):
    from dataclasses import replace
    from schemii.common.connections.models import PostgresConnectionUpdate

    app, auth, profile, manager, session = managed_raw
    body = SqlCreate(sql="UPDATE items SET id = 1", commit_mode="whole_run")
    receipt = manager.reserve(session, body)
    if change == "grant":
        revoke_grant(auth)
    elif change in {"disabled", "product"}:
        with auth.store.transaction(write=True) as state:
            if change == "disabled":
                state["users"]["reader"]["disabled"] = True
            else:
                state["roles"]["readers"]["capabilities"] = ["schemoo:access"]
    elif change == "revision":
        app.state.services.connections.update_schemii_owned(profile.id,
            PostgresConnectionUpdate(expected_revision=profile.revision, name="Changed"))
    elif change == "owner":
        changed = profile.model_copy(update={"owner_id": "another-owner"})
        monkeypatch.setattr(manager.connections, "get", lambda *args: changed)
    elif change == "workspace":
        changed = replace(session["target"], namespace="elsewhere")
        monkeypatch.setattr(manager.console._workspaces, "get_target", lambda *args: changed)
    manager.run(session, receipt, body)
    if change == "none":
        assert session["raw"].sent == ["BEGIN", body.sql, "COMMIT"]
        assert receipt["status"] == "succeeded"
    else:
        assert session["raw"].sent == []
        assert receipt["status"] == "failed"
        assert "revoked" in receipt["errorMessage"] or "changed" in receipt["errorMessage"]
    assert session["status"] == ("open" if change == "none" else "closed")
    assert session["currentExecutionId"] is None
    assert session["raw"].closed == (change != "none")
    assert not session["operation"].locked()


@pytest.mark.parametrize("mode", ["manual", "each_statement", "whole_run"])
def test_revocation_stops_next_dispatch_and_preserves_completed_work(managed_raw, mode):
    _, auth, _, manager, session = managed_raw
    raw = session["raw"]
    execute = raw.execute
    body = SqlCreate(sql="UPDATE items SET id = 1; SELECT 2", commit_mode=mode)

    def revoke_after_first(statement, publish):
        result = execute(statement, publish)
        if statement.startswith("UPDATE"):
            revoke_grant(auth)
        return result

    raw.execute = revoke_after_first
    receipt = manager.reserve(session, body)
    manager.run(session, receipt, body)
    if mode == "whole_run":
        assert raw.sent == ["BEGIN", body.sql, "ROLLBACK"]
        assert receipt["transactionStatus"] == "idle"
    else:
        first = body.sql.split(";")[0]
        assert raw.sent == (["BEGIN", first] if mode == "manual" else [first])
        if mode == "manual":
            assert [item["sql"] for item in session["pendingStatements"]] == [first]
    assert receipt["status"] == "failed" and "revoked" in receipt["errorMessage"]
    assert receipt["completedStatements"] == 1
    assert receipt["results"][0]["statementIndex"] == 0
    assert not session["operation"].locked() and session["currentExecutionId"] is None
    assert raw.closed and not manager.sessions
    manager.close_session(session)
    assert session["status"] == "closed"


@pytest.mark.parametrize("mode", ["manual", "whole_run"])
def test_raw_rechecks_after_implicit_begin(managed_raw, mode):
    _, auth, _, manager, session = managed_raw
    raw = session["raw"]
    execute = raw.execute

    def revoke_during_begin(statement, publish):
        result = execute(statement, publish)
        if statement == "BEGIN":
            revoke_grant(auth)
        return result

    raw.execute = revoke_during_begin
    body = SqlCreate(sql="SELECT 1", commit_mode=mode)
    receipt = manager.reserve(session, body)
    manager.run(session, receipt, body)
    assert raw.sent == (["BEGIN", "ROLLBACK"] if mode == "whole_run" else ["BEGIN"])
    assert receipt["status"] == "failed" and receipt["completedStatements"] == 0
    assert not session["pendingStatements"] and not session["operation"].locked()


@pytest.mark.parametrize("kind", ["sql", "explain"])
def test_human_worker_rechecks_the_submitting_login(managed_raw, kind):
    import asyncio
    from fastapi import BackgroundTasks
    from schemii.schemii.console.raw_session import ExplainCreate, create_execution, explain_execution

    app, auth, _, manager, session = managed_raw
    principal = SimpleNamespace(user_id="reader")
    request = SimpleNamespace(app=app, cookies={"schemii_session": "submitted"})
    auth.resolve = lambda token: {"id": "reader"} if token == "submitted" else None
    tasks = BackgroundTasks()
    route, model = (create_execution, SqlCreate) if kind == "sql" else (explain_execution, ExplainCreate)
    reserved = route(session["workspaceId"], session["id"], model(sql="SELECT 1"), request, tasks, principal)
    assert reserved["status"] == "reserved"
    auth.resolve = lambda token: None
    asyncio.run(tasks())
    receipt = session["executions"][reserved["id"]]
    assert receipt["status"] == "failed" and "sign-in" in receipt["errorMessage"]
    assert session["raw"].sent == [] and not session["operation"].locked()


def test_ai_approval_cannot_replace_current_database_authority(managed_raw):
    _, auth, _, manager, session = managed_raw
    body = SqlCreate(sql="COMMIT")
    session["raw"].transaction_status = "intrans"
    receipt = manager.reserve(session, body)
    revoke_grant(auth)
    manager.run(session, receipt, body, is_authorized=lambda: True)
    assert session["raw"].sent == []
    assert receipt["status"] == "failed" and "revoked" in receipt["errorMessage"]
    assert receipt["transactionStatus"] == "intrans" and not session["operation"].locked()


@pytest.mark.parametrize("check", ["login", "approval"])
def test_raw_cancel_during_final_authorization_rolls_back_whole_script(check):
    manager, session = policy_fixture()
    raw = session["raw"]
    raw.cancel = lambda: None  # The backend is idle during authorization.
    body = SqlCreate(sql="UPDATE items SET id = 1; SELECT 2", commit_mode="whole_run")

    def authorize():
        if raw.sent == ["BEGIN", body.sql]:
            manager.cancel(session)
        return True

    receipt = manager.reserve(session, body)
    if check == "login":
        manager.run(session, receipt, body, check_session=authorize)
    else:
        manager.run(session, receipt, body, is_authorized=authorize)
    assert raw.sent == ["BEGIN", body.sql, "ROLLBACK"]
    assert receipt["status"] == "cancelled" and receipt["sqlstate"] == "57014"
    assert receipt["transactionStatus"] == "idle" and not session["operation"].locked()


@pytest.mark.parametrize(("mode", "sql", "expected", "state"), [
    ("manual", "SELECT 1", ["BEGIN", "SELECT 1"], "intrans"),
    ("manual", "BEGIN", ["BEGIN"], "intrans"),
    ("each_statement", "VACUUM; SELECT 1", ["VACUUM", "SELECT 1"], "idle"),
    ("whole_run", "SELECT 1; SELECT 2", ["BEGIN", "SELECT 1; SELECT 2", "COMMIT"], "idle"),
    ("whole_run", "SELECT fail", ["BEGIN", "SELECT fail", "ROLLBACK"], "idle"),
])
def test_explicit_commit_policies(mode, sql, expected, state):
    service, session = policy_fixture()
    body = SqlCreate(sql=sql, commit_mode=mode)
    receipt = service.reserve(session, body)
    service.run(session, receipt, body)
    assert session["raw"].sent == expected
    assert receipt["transactionStatus"] == state
    assert not session["operation"].locked()


def test_manual_commit_clears_pending_history_and_new_run_opens_transaction():
    service, session = policy_fixture()
    for sql in ("SELECT 1", "COMMIT", "SELECT 2"):
        body = SqlCreate(sql=sql)
        receipt = service.reserve(session, body)
        service.run(session, receipt, body)
    assert [entry["sql"] for entry in session["pendingStatements"]] == ["SELECT 2"]
    assert session["raw"].sent == ["BEGIN", "SELECT 1", "COMMIT", "BEGIN", "SELECT 2"]


def test_automatic_policy_never_commits_preexisting_transaction():
    service, session = policy_fixture()
    session["raw"].transaction_status = "intrans"
    with pytest.raises(ApiProblem):
        service.reserve(session, SqlCreate(sql="SELECT 1", commit_mode="whole_run"))
    assert session["raw"].sent == []


def test_reviewed_transaction_revision_fences_unseen_changes():
    service, session = policy_fixture()
    body = SqlCreate(sql="SELECT 1")
    receipt = service.reserve(session, body)
    service.run(session, receipt, body)
    with pytest.raises(ApiProblem):
        service.reserve(session, SqlCreate(sql="COMMIT", expected_revision=1))
    assert "COMMIT" not in session["raw"].sent


def test_manual_script_reopens_after_explicit_commit_and_leaves_next_statement_pending():
    service, session = policy_fixture()
    body = SqlCreate(sql="INSERT INTO items VALUES (1); COMMIT; INSERT INTO items VALUES (2)")
    receipt = service.reserve(session, body)
    service.run(session, receipt, body)
    assert session["raw"].sent == ["BEGIN", "INSERT INTO items VALUES (1)", "COMMIT", "BEGIN", "INSERT INTO items VALUES (2)"]
    assert receipt["transactionStatus"] == "intrans"
    assert [item["sql"] for item in session["pendingStatements"]] == ["INSERT INTO items VALUES (2)"]


def test_manual_explicit_transaction_controls_are_sent_without_rewriting():
    service, session = policy_fixture()
    body = SqlCreate(sql="BEGIN; SAVEPOINT mark; SELECT 1; ROLLBACK TO mark; COMMIT AND CHAIN; SELECT 2")
    receipt = service.reserve(session, body)
    service.run(session, receipt, body)
    # Fake connection only models plain transaction commands; verify exact typed controls.
    sent = session["raw"].sent
    assert sent[0:4] == ["BEGIN", "SAVEPOINT mark", "SELECT 1", "ROLLBACK TO mark"]
    assert "COMMIT AND CHAIN" in sent
    assert receipt["status"] == "succeeded"


def test_session_idle_deadline_is_disclosed_and_running_work_has_no_idle_deadline():
    service, session = policy_fixture()
    session.update(consoleId="con_test", createdAt="2026-09-12T12:00:00+00:00",
                   lastUsedAt="2026-09-12T12:01:00+00:00")
    session["raw"].backend_pid = 123
    view = service.view(session)
    assert view["idleTimeoutSeconds"] == 1800
    assert view["expiresAt"] == "2026-09-12T12:31:00+00:00"
    session["status"] = "running"
    assert service.view(session)["expiresAt"] is None


def test_explicit_begin_publishes_open_transaction_before_next_statement_finishes():
    service, session = policy_fixture()
    execute = session["raw"].execute
    def observe(sql, publish):
        if sql == "SELECT 1":
            assert session["status"] == "running"
            assert session["transactionStartedAt"] is not None
        return execute(sql, publish)
    session["raw"].execute = observe
    body = SqlCreate(sql="BEGIN; SELECT 1")
    receipt = service.reserve(session, body)
    service.run(session, receipt, body)
    assert receipt["status"] == "succeeded"


def test_idle_reaper_uses_disclosed_timeout_and_never_expires_running_work(monkeypatch):
    service, idle = policy_fixture()
    _, running = policy_fixture()
    monkeypatch.setattr(service, "_clock", lambda: 10000)
    closed = []
    idle.update(id="raw_idle", used=8199)
    idle["raw"].close = lambda: closed.append("idle")
    running.update(id="raw_running", status="running", used=1)
    running["raw"].close = lambda: closed.append("running")
    service.sessions.update({idle["id"]: idle, running["id"]: running})
    assert service.get("me", "ws_test", running["id"]) is running
    assert not closed
    with pytest.raises(ApiProblem, match="expired"):
        service.get("me", "ws_test", idle["id"])
    service.reap()
    assert closed == ["idle"]
    assert list(service.sessions) == ["raw_running"]


def test_idle_reaper_rechecks_deadline_after_a_concurrent_touch(monkeypatch):
    from concurrent.futures import ThreadPoolExecutor

    service, session = policy_fixture()
    session.update(used=0)
    closed = []
    session["raw"].close = lambda: closed.append(True)
    service.sessions[session["id"]] = session
    monkeypatch.setattr(service, "_clock", lambda: 2000)
    selected = threading.Event()

    class Registry(OrderedDict):
        def values(self):
            selected.set()
            return super().values()

    service.sessions = Registry(service.sessions)
    with ThreadPoolExecutor(max_workers=1) as pool:
        with session["signalLock"]:
            future = pool.submit(service.reap)
            assert selected.wait(1)
            service.claim(session)
            service.release(session)
        future.result(timeout=1)
    assert closed == []
    assert session["status"] == "open"


def test_expired_object_cannot_be_claimed_and_close_is_idempotent(monkeypatch):
    service, session = policy_fixture()
    session.update(used=0)
    closed = []
    session["raw"].close = lambda: closed.append(True)
    service.sessions[session["id"]] = session
    monkeypatch.setattr(service, "_clock", lambda: 1800)
    service.reap()
    with pytest.raises(ApiProblem) as caught:
        service.claim(session)
    assert caught.value.status_code == 404
    service.close_session(session)
    service.close()
    service.close()
    assert closed == [True]
    assert service.sessions == {}


def test_shutdown_cancels_then_waits_for_active_operation_before_close():
    from concurrent.futures import ThreadPoolExecutor
    service, session = policy_fixture()
    service.sessions[session["id"]] = session
    cancelled = threading.Event()
    closed = []
    session["raw"].cancel = cancelled.set
    session["raw"].close = lambda: closed.append(True)
    service.claim(session)
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(service.close)
        assert cancelled.wait(1)
        assert closed == []
        service.release(session)
        future.result(timeout=1)
    service.close()
    assert closed == [True]
    assert session["status"] == "closed"


def test_shutdown_retires_unstarted_execution_and_late_dispatch_cannot_reopen():
    service, session = policy_fixture()
    service.sessions[session["id"]] = session
    closed = []
    session["raw"].close = lambda: closed.append(True)
    session["raw"].cancel = lambda: None
    body = SqlCreate(sql="INSERT INTO marker VALUES (1)")
    execution = service.reserve(session, body)
    service.close()
    service.run(session, execution, body)
    service.release(session)
    assert closed == [True]
    assert session["raw"].sent == []
    assert session["status"] == "closed"
    assert not session["operation"].locked()
    assert execution["status"] == "cancelled"


def test_cancelled_unstarted_copy_releases_lease_once_without_dispatch():
    service, session = policy_fixture()
    session["raw"].cancel = lambda: None
    ticket = dict(status="ready", sql="COPY marker TO STDOUT", commitMode="manual")
    download = service.download(session, ticket)
    service.cancel(session)
    with pytest.raises(ApiProblem):
        next(download)
    download.close()
    assert session["raw"].sent == []
    assert session["status"] == "open"
    assert not session["operation"].locked()
    assert ticket["status"] == "failed"


@pytest.mark.parametrize("mode", ["whole_run", "each_statement"])
def test_transport_loss_after_dispatch_stays_uncertain_during_stop(mode):
    from psycopg import OperationalError
    service, session = policy_fixture()
    raw = session["raw"]
    raw.cancel = lambda: None
    execute = raw.execute
    def lose_ack(statement, publish):
        result = execute(statement, publish)
        if (mode == "whole_run" and statement == "COMMIT") or (mode == "each_statement" and statement.startswith("UPDATE")):
            service.cancel(session)
            raw.transaction_status = "unknown"
            raise OperationalError("Connection lost after dispatch")
        return result
    raw.execute = lose_ack
    body = SqlCreate(sql="UPDATE marker SET visits = visits + 1", commit_mode=mode)
    execution = service.reserve(session, body)
    service.run(session, execution, body)
    assert execution["status"] == "uncertain"
    assert execution["sqlstate"] is None
    assert raw.sent.count(body.sql) == 1
    assert raw.sent.count("COMMIT") == (1 if mode == "whole_run" else 0)
    assert "ROLLBACK" not in raw.sent
    assert not session["operation"].locked()


@pytest.mark.parametrize("change", ["grant", "revision", "login", "unchanged"])
def test_raw_admission_rechecks_before_setup_and_releases_denied_connection(monkeypatch, change):
    from schemii.common.connections.models import PostgresConnectionUpdate
    from schemii.schemii.console import raw_session
    from tests.test_schemii_managed_background_connections import _application

    app, auth, profile, workspace, postgres = _application()
    manager = app.state.raw_console
    closed, initialized = [], []
    connection = SimpleNamespace(close=lambda: closed.append(True), transaction_status="idle",
                                 backend_pid=42, begin_operation=lambda: None)
    auth.resolve = lambda token: {"id": "reader"}

    def connect(target, *, retained):
        assert retained
        if change == "grant":
            revoke_grant(auth)
        elif change == "revision":
            app.state.services.connections.update_schemii_owned(profile.id,
                PostgresConnectionUpdate(expected_revision=profile.revision, name="Changed"))
        elif change == "login":
            auth.resolve = lambda token: None
        return connection

    def setup(native, *args, **kwargs):
        initialized.append(native)
        return native

    postgres._connect = connect
    monkeypatch.setattr(raw_session, "RawSession", setup)
    request = SimpleNamespace(app=app, cookies={"schemii_session": "submitted"})
    body = raw_session.SessionCreate(console_id="con_" + "1" * 32,
        expected_workspace_revision=workspace.revision, expected_settings_revision=1)
    args = (workspace.id, body, request, SimpleNamespace(user_id="reader"))
    if change == "unchanged":
        opened = raw_session.create_session(*args)
        assert initialized == [connection] and not closed
        manager.close_session(manager.sessions[opened["id"]])
    else:
        with pytest.raises(ApiProblem) as denied:
            raw_session.create_session(*args)
        assert denied.value.code == {"grant": "console_connection_revoked",
                                     "revision": "console_connection_changed",
                                     "login": "console_session_revoked"}[change]
        assert not initialized
    assert closed == [True] and not manager.opening and not manager.sessions


def test_shutdown_waits_for_opening_and_late_connection_is_closed(monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from contextlib import nullcontext
    from schemii.schemii.console import raw_session as module

    service, _ = policy_fixture()
    target = SimpleNamespace(connection_id="pg_test", connection_owner_id="me",
                             connection_revision=1, database="test", namespace="public")
    service.console._workspace_target = lambda *args: (None, target)
    service.console._validate_settings_revision = lambda *args: None
    service.console._maximum_live_read_sessions = 2
    service.console._maximum_live_read_sessions_per_identity = 2
    service.console.settings = lambda _: SimpleNamespace(row_page_size=100)
    service.console._page_memory_bytes = 4096
    resolved = SimpleNamespace(owner_id="me", revision=1, database="test")
    service.connections.use_operation = lambda *args, **kwargs: nullcontext(SimpleNamespace(connection=resolved))
    connecting = threading.Event()
    finish_connect = threading.Event()
    closed = []
    connection = SimpleNamespace(close=lambda: closed.append(True))
    def connect(*args, **kwargs):
        connecting.set()
        assert finish_connect.wait(2)
        return connection
    service.postgres = SimpleNamespace(_connect=connect)
    monkeypatch.setattr(module, "RawSession", lambda *args, **kwargs: connection)
    body = SimpleNamespace(console_id="con_test", expected_workspace_revision=1,
                           expected_settings_revision=1)
    closing = threading.Event()
    wait_for = service.opening_finished.wait_for
    def wait_for_opening(predicate):
        closing.set()
        return wait_for(predicate)
    monkeypatch.setattr(service.opening_finished, "wait_for", wait_for_opening)
    with ThreadPoolExecutor(max_workers=2) as pool:
        opening = pool.submit(service.create, "me", "ws_test", body)
        assert connecting.wait(1)
        shutdown = pool.submit(service.close)
        assert closing.wait(1)
        with service.lock:
            assert service.closed
        assert not shutdown.done()
        finish_connect.set()
        with pytest.raises(ApiProblem) as caught:
            opening.result(timeout=1)
        assert caught.value.status_code == 503
        shutdown.result(timeout=1)
    assert closed == [True]
    assert service.opening == set()
    assert service.sessions == {}


@pytest.mark.parametrize("listing", [False, True])
def test_view_fences_a_session_selected_before_expiry(monkeypatch, listing):
    from datetime import datetime, timezone
    from psycopg import pq
    service, session = policy_fixture()
    class NativeInfo:
        def __init__(self):
            self.pg = pq.PGconn.connect_start(b"host=/nonexistent/schemii-test dbname=unused connect_timeout=1")
        @property
        def backend_pid(self): return self.pg.backend_pid
        @property
        def transaction_status(self): return self.pg.transaction_status.name.lower()
        def close(self): self.pg.finish()
    session.update(raw=NativeInfo(), used=0, consoleId="con_test",
                   createdAt=datetime.now(timezone.utc).isoformat(),
                   lastUsedAt=datetime.now(timezone.utc).isoformat())
    service.sessions[session["id"]] = session
    service.console._require_workspace = lambda *args: None
    service._clock = lambda: 1
    obtained = service.get("me", "ws_test", "raw_test", validate_target=False)
    view = service.view
    def expire_then_view(selected):
        assert not service.lock._is_owned(), "registry lock must be released before signal lock"
        service._clock = lambda: 1800
        service.reap()
        return view(selected)
    monkeypatch.setattr(service, "view", expire_then_view)
    if listing:
        assert service.list_sessions("me", "ws_test") == {"sessions": []}
    else:
        with pytest.raises(ApiProblem) as caught:
            service.view(obtained)
        assert caught.value.status_code == 404
    assert obtained["status"] == "closed"
    assert service.sessions == {}
