"""Console operations bind to the exact authorized source until final delivery."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Event
from types import SimpleNamespace

import pytest

from schemii.common.backends import BackendRegistry
from schemii.common.connections.operations import TargetOperation
from schemii.common.metadata.models import LOCAL_PROTOTYPE_USER_ID as OWNER
from schemii.common.postgres.adapter import PostgresAdapter
from schemii.common.postgres.console.models import (
    ConsoleExecutionCreate,
    ConsoleTransactionCommand,
    ConsoleTransactionCreate,
)
from schemii.common.postgres.errors import PostgresConsoleCancelledError
from schemii.common.query_executions.errors import ConsoleServiceError
from tests.test_console import (
    RetainedReadGateway,
    console_client,
    execution_body,
    retained_export,
    target_workspace,
)
from tests.test_schemii_managed_background_connections import _application
from tests.test_shared_query_executions import setup_target


def replace_resource(api, *, generation=2, role=None):
    class Replacement(PostgresAdapter):
        @staticmethod
        def identity_for(profile):
            original = PostgresAdapter.identity_for(profile)
            return replace(
                original,
                role=role or original.role,
                resource=replace(original.resource, generation=generation),
            )

    api.app.state.services.connections.backends = BackendRegistry(
        {"postgresql": Replacement}
    )


@pytest.mark.parametrize(
    ("operation", "sql"),
    [
        (TargetOperation.CONSOLE_READ, "SELECT 1"),
        (TargetOperation.EXPLAIN, "EXPLAIN ANALYZE SELECT 1"),
        (TargetOperation.EXPLAIN, "SELECT 1; EXPLAIN SELECT 2"),
    ],
)
def test_console_operations_are_checked_before_reservation(monkeypatch, operation, sql):
    api, postgres = console_client()
    workspace = target_workspace(api)
    monkeypatch.setattr(
        PostgresAdapter, "operations", PostgresAdapter.operations - {operation}
    )
    path = f"/api/v1/schemii/workspaces/{workspace['id']}/console/executions"
    response = api.post(path, json=execution_body(workspace, sql))
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "target_operation_unsupported"
    assert not postgres.executed


@pytest.mark.parametrize("change", ["generation", "role", "unavailable", "product"])
def test_worker_wont_run_on_a_substituted_target_or_product(change):
    api, postgres, console, args = setup_target()
    connections = api.app.state.services.connections
    access = connections.for_product("schemoo")
    binding = access.check_operation(
        OWNER, args["connection_id"], TargetOperation.INSPECT_READABLE
    )
    receipt = console.reserve_read_target(
        OWNER,
        **args,
        expected=binding,
        connection_access=access,
        operation=TargetOperation.MODEL_READ,
        protect_result=True,
    )
    if change == "unavailable":
        connections.backends = BackendRegistry({})
    elif change == "product":
        access = connections.for_product("schemii")
    elif change == "role":
        replace_resource(api, generation=None, role="other")
    else:
        replace_resource(api)
    console.run(OWNER, receipt.id, connection_access=access)
    final = console.get_owned(OWNER, receipt.id)
    assert final.status == "failed"
    assert final.error_code == {
        "unavailable": "target_backend_unavailable",
        "product": "target_operation_forbidden",
    }.get(change, "console_target_changed")
    assert not postgres.executed
    assert not console._active_targets and not console._protected_results


def test_reviewed_binding_cannot_be_rebased_during_reservation():
    api, postgres, console, args = setup_target()
    access = api.app.state.services.connections.for_product("schemoo")
    binding = access.check_operation(
        OWNER, args["connection_id"], TargetOperation.INSPECT_READABLE
    )
    replace_resource(api)
    with pytest.raises(ConsoleServiceError) as denied:
        console.reserve_read_target(
            OWNER, **args, expected=binding, connection_access=access
        )
    assert denied.value.code == "console_target_changed"
    assert not postgres.executed and not console._execution_scopes


@pytest.mark.parametrize(
    "operation", [TargetOperation.MODEL_READ, TargetOperation.EXPLAIN]
)
def test_generated_read_keeps_its_operation_and_binding_through_delivery(
    monkeypatch, operation
):
    api, _, console, args = setup_target()
    access = api.app.state.services.connections.for_product("schemoo")
    if operation is TargetOperation.EXPLAIN:
        args["statements"] = ["EXPLAIN SELECT 1"]
    binding = access.check_operation(
        OWNER, args["connection_id"], TargetOperation.INSPECT_READABLE
    )
    receipt = console.reserve_read_target(
        OWNER,
        **args,
        expected=binding,
        connection_access=access,
        operation=operation,
    )
    console.run(OWNER, receipt.id, connection_access=access)
    read = console.read_owned(OWNER, receipt.id, access)
    assert read.binding == binding
    result_id = read.execution.results[0].id
    monkeypatch.setattr(
        PostgresAdapter, "operations", PostgresAdapter.operations - {operation}
    )
    with pytest.raises(ConsoleServiceError) as denied:
        read.page(result_id, None, page_size=None)
    assert denied.value.code == "target_operation_unsupported"
    assert result_id not in console._transient_results


@pytest.mark.parametrize(
    "operation", [TargetOperation.REPORT_READ, TargetOperation.REPORT_EXPORT]
)
def test_report_scope_cannot_be_replaced_with_an_author_grant(operation):
    api, postgres, console, args = setup_target()
    author = api.app.state.services.connections.for_product("schemer")
    report = SimpleNamespace(
        get=author.get,
        check_operation=author.check_operation,
        use_operation=author.use_operation,
        resource_id="original-report",
    )
    receipt = console.reserve_read_target(
        OWNER, **args, connection_access=report, operation=operation
    )
    console.run(OWNER, receipt.id, connection_access=author)
    assert console.get_owned(OWNER, receipt.id).error_code == "report_result_private"
    assert not postgres.executed
    with pytest.raises(ConsoleServiceError, match="authorized report"):
        console.read_owned(OWNER, receipt.id, author)


@pytest.mark.parametrize(
    ("change", "denial"),
    [
        ("unchanged", None),
        ("grant", "console_connection_revoked"),
        ("generation", "console_target_changed"),
        ("explain", "target_operation_unsupported"),
        ("shutdown", "console_result_replay_required"),
        ("during_monitor", "console_connection_revoked"),
    ],
)
def test_active_monitor_checks_after_control_wait_and_before_delivery(
    monkeypatch, change, denial
):
    app, auth, profile, _, _ = _application()
    console = app.state.services.console
    gateway = RetainedReadGateway()
    console._postgres = gateway

    def reserve(letter, statements):
        return console.reserve_read_target(
            "reader",
            connection_id=profile.id,
            database="reports",
            namespace="qa",
            console_id="con_" + letter * 32,
            statements=statements,
            protect_result=True,
        )

    peer = reserve("a", ["SELECT 1"])
    console.run("reader", peer.id)
    (peer_session,) = gateway.sessions
    receipt = reserve("b", ["SELECT 1", "EXPLAIN SELECT 2"])
    started, waiting, cancelled = Event(), Event(), Event()
    monitored = []

    def execute(*args, on_started, **kwargs):
        assert on_started(1234)
        started.set()
        assert cancelled.wait(5)
        raise PostgresConsoleCancelledError()

    def cancel(target, pid):
        assert target.id == profile.id and pid == 1234
        cancelled.set()

    def revoke():
        with auth.store.transaction(write=True) as state:
            state["roles"]["readers"]["connections"] = []

    def monitor(target, pid, *, started_before):
        monitored.append((target.id, pid))
        if change == "during_monitor":
            revoke()
        return {"monitoringAvailable": True, "databaseState": "active"}

    gateway.open_console_read_session = execute
    gateway.cancel_console = cancel
    gateway.console_activity = monitor
    with ThreadPoolExecutor(max_workers=2) as pool:
        worker = pool.submit(console.run, "reader", receipt.id)
        assert started.wait(2)
        active = console._active_targets[receipt.id]
        lock = active.control_lock

        class ObservedLock:
            def __enter__(self):
                if not lock.acquire(blocking=False):
                    waiting.set()
                    assert lock.acquire(timeout=2)

            def __exit__(self, *args):
                lock.release()

        active.control_lock = ObservedLock()
        try:
            with lock:
                poll = pool.submit(console.activity, "reader", receipt.id)
                assert waiting.wait(2)
                if change == "grant":
                    revoke()
                elif change == "generation":
                    replace_resource(SimpleNamespace(app=app))
                elif change == "explain":
                    monkeypatch.setattr(
                        PostgresAdapter,
                        "operations",
                        PostgresAdapter.operations - {TargetOperation.EXPLAIN},
                    )
                elif change == "shutdown":
                    console.close()
            if denial:
                with pytest.raises(ConsoleServiceError) as denied:
                    poll.result(timeout=2)
                assert denied.value.code == denial
                assert receipt.id not in console._execution_scopes
            else:
                assert poll.result(timeout=2)["databaseState"] == "active"
            expected = (
                [(profile.id, 1234)]
                if change in {"unchanged", "during_monitor"}
                else []
            )
            assert monitored == expected
        finally:
            # Revocation must not prevent the owner from stopping the active query.
            console.cancel("reader", None, receipt.id)
            worker.result(timeout=2)
    assert cancelled.is_set() and active.target is None
    assert console.get_owned("reader", receipt.id).status == "cancelled"
    if change != "shutdown":
        assert peer.id in console._protected_results
        assert not peer_session.closed and not peer_session.cancelled.is_set()
    console.close()
    assert peer_session.closed and not console._active_targets


@pytest.mark.parametrize("export", [False, True])
@pytest.mark.parametrize("stage", ["waiting", "fetching"])
def test_cursor_checks_after_lock_wait_and_after_fetch(stage, export):
    api, gateway, console, owner, workspace, receipt, result_id = retained_export()
    active = console._active_read_sessions[receipt.id]
    assert not hasattr(active, "target")
    fetched = []

    class Wait:
        def acquire(self, **kwargs):
            if stage == "waiting":
                replace_resource(api)
            return True

        def release(self):
            pass

        def __enter__(self):
            return self.acquire()

        def __exit__(self, *args):
            self.release()

    def fetch(*args):
        fetched.append(True)
        replace_resource(api)
        return ((42,),)

    active.fetch_lock = Wait()
    active.postgres.page = active.postgres.export_page = fetch
    args = (owner, workspace["id"], receipt.id, result_id)
    if export:
        stream = console.export_csv(*args)
        assert next(stream) == b"value\r\n"
    with pytest.raises(ConsoleServiceError) as denied:
        if export:
            next(stream)
        else:
            console.page(*args, None)
    assert denied.value.code == "console_target_changed"
    assert fetched == ([True] if stage == "fetching" else [])
    assert gateway.sessions[0].closed
    assert not console._active_read_sessions and not console._transient_results
    assert not console._result_cursors


def test_csv_gate_is_checked_before_first_streamed_byte(monkeypatch):
    api, gateway, console, owner, workspace, receipt, result_id = retained_export()
    stream = console.export_csv(owner, workspace["id"], receipt.id, result_id)
    monkeypatch.setattr(
        PostgresAdapter,
        "operations",
        PostgresAdapter.operations - {TargetOperation.CSV_EXPORT},
    )
    with pytest.raises(ConsoleServiceError) as denied:
        next(stream)
    assert denied.value.code == "target_operation_unsupported"
    assert gateway.sessions[0].closed and not console._active_read_sessions


def test_transaction_requires_reviewed_binding_and_rechecks_before_commit():
    api, postgres = console_client()
    workspace = target_workspace(api)
    console = api.app.state.services.console
    target = console._workspace(OWNER, workspace["id"])
    binding = console._connections.check_operation(
        OWNER, target.connection_id, TargetOperation.AI_WRITE
    )
    request = ConsoleTransactionCreate(
        console_id="con_" + "c" * 32,
        expected_workspace_revision=target.revision,
        expected_settings_revision=1,
    )
    with pytest.raises(ConsoleServiceError, match="target changed"):
        console.create_transaction(
            OWNER, workspace["id"], request, expected=replace(binding, actor_id="other")
        )
    assert not postgres.transactions
    opened = console.create_transaction(
        OWNER, workspace["id"], request, expected=binding
    )
    session = console._active_transactions[opened.id]
    assert session.binding == binding and not hasattr(session, "target")
    replace_resource(api)
    with pytest.raises(ConsoleServiceError, match="target changed"):
        console.commit_transaction(
            OWNER,
            workspace["id"],
            opened.id,
            ConsoleTransactionCommand(expected_revision=1),
        )
    assert (
        postgres.transactions[0].rolled_back and not postgres.transactions[0].committed
    )
    assert not console._active_transactions


def test_workspace_rebinding_after_queueing_stops_execution(monkeypatch):
    api, postgres = console_client()
    workspace = target_workspace(api)
    console = api.app.state.services.console
    request = ConsoleExecutionCreate.model_validate(
        execution_body(workspace, "SELECT 1")
    )
    receipt = console.reserve(OWNER, workspace["id"], request)
    target = console._workspace(OWNER, workspace["id"])
    monkeypatch.setattr(
        console._workspaces,
        "get_target",
        lambda *args: replace(target, namespace="other"),
    )
    console.run(OWNER, receipt.id)
    assert console.get_owned(OWNER, receipt.id).error_code == "console_target_changed"
    assert not postgres.executed


@pytest.mark.parametrize("stage", ["poll", "dispatch", "publication"])
def test_denied_receipt_poll_fences_late_cursor_after_regrant(monkeypatch, stage):
    app, auth, profile, _, _ = _application()
    console = app.state.services.console
    gateway = RetainedReadGateway()
    console._postgres = gateway
    receipt = console.reserve_read_target(
        "reader",
        connection_id=profile.id,
        database="reports",
        namespace="qa",
        console_id="con_" + "a" * 32,
        statements=["SELECT 1"],
        protect_result=True,
    )
    # Observe denial while another poll is checking metadata, while the
    # backend runs, or after the summary commits but before cursor publication.
    access = app.state.services.connections.for_product("schemii")
    obj, name = {
        "poll": (access, "check_operation"),
        "dispatch": (gateway, "open_console_read_session"),
        "publication": (console._repository, "succeed"),
    }[stage]
    original = getattr(obj, name)
    denials = []

    def poll_then_regrant(*args, **kwargs):
        result = original(*args, **kwargs)
        with auth.store.transaction(write=True) as state:
            grants = state["roles"]["readers"]["connections"]
            state["roles"]["readers"]["connections"] = []
        with pytest.raises(ConsoleServiceError) as denied:
            console.read_owned("reader", receipt.id, app.state.services.connections)
        denials.append(denied.value.code)
        with auth.store.transaction(write=True) as state:
            state["roles"]["readers"]["connections"] = grants
        return result

    monkeypatch.setattr(obj, name, poll_then_regrant)
    if stage == "poll":
        with pytest.raises(ConsoleServiceError) as interrupted:
            console.read_owned("reader", receipt.id, access)
        assert interrupted.value.code == "console_result_replay_required"
    console.run("reader", receipt.id)
    assert denials == ["console_connection_revoked"]
    with pytest.raises(ConsoleServiceError) as stale:
        console.read_owned("reader", receipt.id, app.state.services.connections)
    assert stale.value.code == "console_result_replay_required"
    if stage == "poll":
        assert not gateway.sessions
    else:
        assert gateway.sessions[0].closed
    assert not console._active_read_sessions and not console._transient_results
    assert not console._execution_scopes and not console._protected_results
    if stage != "publication":
        assert console.get_owned("reader", receipt.id).status == "failed"


def test_protected_cursor_survives_expiry_sweep_during_dispatch(monkeypatch):
    _, _, console, args = setup_target()
    gateway = RetainedReadGateway()
    console._postgres = gateway
    started = console._clock()
    open_session = gateway.open_console_read_session

    def long_query(*args, **kwargs):
        session = open_session(*args, **kwargs)
        monkeypatch.setattr(
            console, "_clock", lambda: started + 2 * console._result_ttl
        )
        with console._transient_results_lock:
            console._purge_transient_results(console._clock())
        return session

    monkeypatch.setattr(gateway, "open_console_read_session", long_query)
    receipt = console.reserve_read_target(OWNER, **args, protect_result=True)
    console.run(OWNER, receipt.id)
    result = console.get_owned(OWNER, receipt.id).results[0]
    assert not console._reclaim_read_session(args["connection_id"], 1, True)
    session = gateway.sessions[0]
    assert not session.closed
    session.page = lambda *args: ((42,),)
    assert console.page(OWNER, None, receipt.id, result.id, None).rows == [[42]]
    monkeypatch.setattr(console, "_clock", lambda: started + 4 * console._result_ttl)
    with console._transient_results_lock:
        console._purge_transient_results(console._clock())
    assert session.closed and not console._protected_results


def test_result_ttl_does_not_expire_the_binding_during_execution(monkeypatch):
    _, postgres, console, args = setup_target()
    execute = postgres.execute_console
    started = console._clock()

    def long_query(*args, **kwargs):
        result = execute(*args, **kwargs)
        monkeypatch.setattr(
            console, "_clock", lambda: started + 2 * console._result_ttl
        )
        with console._transient_results_lock:
            console._purge_transient_results(console._clock())
        return result

    monkeypatch.setattr(postgres, "execute_console", long_query)
    receipt = console.reserve_read_target(OWNER, **args)
    console.run(OWNER, receipt.id)
    completed = console.get_owned(OWNER, receipt.id)
    assert completed.status == "succeeded"
    result = completed.results[0]
    assert console.page(OWNER, None, receipt.id, result.id, None).rows
    monkeypatch.setattr(console, "_clock", lambda: started + 4 * console._result_ttl)
    with pytest.raises(ConsoleServiceError) as expired:
        console.page(OWNER, None, receipt.id, result.id, None)
    assert expired.value.status == 410 and not console._transient_results
