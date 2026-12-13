"""Long-lived Schemii services must resolve managed targets through live grants."""

import json
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from threading import Event
from unittest.mock import Mock

import pytest

from schemii.common.ai.pi import PiReply
from schemii.common.auth.service import AuthService
from schemii.common.connections.models import PostgresConnectionCreate, PostgresConnectionUpdate, SCHEMII_CONNECTION_OWNER_ID
from schemii.common.connections.service import ConnectionService
from schemii.common.connections.store import ConnectionNotFoundError, InMemoryConnectionRepository
from schemii.common.metadata.factory import MetadataRepositories
from schemii.common.postgres.console.models import (
    ConsoleTransactionCommand,
    ConsoleTransactionCreate,
    ConsoleTransactionExecutionCreate,
)
from schemii.common.postgres.models import PostgresCatalog, PostgresColumn, PostgresTable
from schemii.common.query_executions.errors import ConsoleServiceError
from schemii.main import ApplicationServices, create_app
from schemii.schemii.ai.actions import relation_browser
from schemii.schemii.ai.models import AiCapabilities
from schemii.schemii.ai.repository import InMemoryAiRepository
from schemii.schemii.designs.store import InMemoryDesignRepository
from schemii.schemii.migrations.repository import InMemoryMigrationRepository
from schemii.schemii.migrations.service import MigrationService
from schemii.schemii.workspaces.models import WorkspaceCreateRecord
from schemii.schemii.workspaces.store import (
    InMemoryWorkspaceRepository,
    WorkspaceMutationBlockedError,
)


def _user(identifier):
    return dict(id=identifier, username=identifier, display_name=identifier,
                password_hash="unused", is_admin=False, disabled=False)


class CatalogGateway:
    def __init__(self):
        self.resolved_owners = []
        self.catalog = PostgresCatalog.model_construct(
            database="reports", namespace="qa", server_version="16",
            server_version_num=160000, server_timezone="UTC",
            types=(), relationships=(), functions=(), views=(), materialized_views=(),
            tables=(PostgresTable(namespace="qa", name="items", kind="table",
                                  is_partition=False, columns=(PostgresColumn(
                                      name="id", ordinal=1, data_type="bigint", nullable=False),)),),
            captured_at=datetime.now(timezone.utc), fingerprint="a" * 64,
        )

    def introspect(self, connection, namespace):
        assert namespace == "qa"
        self.resolved_owners.append(connection.owner_id)
        return self.catalog


def _application(*, postgres=None, username="qa_reader"):
    repository = InMemoryConnectionRepository()
    designs = InMemoryDesignRepository()
    workspaces = InMemoryWorkspaceRepository(designs=designs)
    connections = ConnectionService(repository, (workspaces,))
    ai_repository = InMemoryAiRepository()
    postgres = postgres or CatalogGateway()
    # The app must bind even prebuilt services to their owning product scope.
    migrations = MigrationService(
        repository=InMemoryMigrationRepository(designs),
        connection_access=connections.for_product("schemoo"),
        postgres=postgres,
        workspaces=workspaces,
        designs=designs,
    )
    app = create_app(ApplicationServices(
        metadata=MetadataRepositories(connections=repository), connections=connections,
        postgres=postgres, workspaces=workspaces, designs=designs,
        migrations=migrations, ai_repository=ai_repository,
    ))
    auth = AuthService(enabled=True, setup_token="unused")
    app.state.auth = auth
    connections.set_authority(auth)
    profile = connections.create_schemii_owned(PostgresConnectionCreate(
        name="QA reports", host="localhost", database="reports", username=username,
        password="test-only-password"))
    with auth.store.transaction(write=True) as state:
        state["users"]["reader"] = _user("reader")
        state["users"]["stranger"] = _user("stranger")
        state["roles"]["readers"] = dict(
            id="readers", name="Readers", capabilities=["schemii:access"],
            user_ids=["reader"], dashboards=[], connections=[dict(
                owner_id=SCHEMII_CONNECTION_OWNER_ID,
                connection_id=profile.id, allow_authoring=True,
            )],
        )
    workspace = workspaces.create("reader", WorkspaceCreateRecord(
        name="QA reports", connection_id=profile.id,
        connection_owner_id=SCHEMII_CONNECTION_OWNER_ID,
        database="reports", namespace="qa",
    ))
    return app, auth, profile, workspace, postgres


def _revoke(auth):
    with auth.store.transaction(write=True) as state:
        state["roles"]["readers"]["connections"] = []


@pytest.mark.parametrize("when", ["reserved", "replacement", "admission", "between"])
def test_managed_worker_fails_receipt_and_releases_capacity_after_denial(monkeypatch, when):
    from schemii.common.postgres.console import gateway

    app, auth, profile, _, postgres = _application()
    console = app.state.services.console
    sent = []

    def dispatch(connection, statement, consume):
        sent.append(statement)
        _revoke(auth)
        return (), "SELECT 1"

    def execute(connection, namespace, statements, *, on_started):
        if when == "admission":
            _revoke(auth)
        assert on_started(123)
        return gateway.execute_console_statements(None, statements)

    monkeypatch.setattr(gateway, "execute_incremental", dispatch)
    postgres.execute_console = execute
    receipt = console.reserve_read_target("reader", connection_id=profile.id,
        database="reports", namespace="qa", console_id="con_" + "a" * 32,
        statements=["SELECT 1", "SELECT 2"], protect_result=True)
    if when == "reserved":
        _revoke(auth)
    elif when == "replacement":
        app.state.services.connections.update_schemii_owned(profile.id,
            PostgresConnectionUpdate(expected_revision=profile.revision, name="Replacement"))
    console.run("reader", receipt.id)
    final = console.get_owned("reader", receipt.id)
    assert final.status == "failed"
    assert final.error_code == ("console_target_changed" if when == "replacement" else "console_connection_revoked")
    assert sent == (["SELECT 1"] if when == "between" else [])
    assert final.error_statement_index == {"admission": 0, "between": 1}.get(when)
    assert receipt.id not in console._active_targets
    assert receipt.id not in console._protected_results


@pytest.mark.parametrize("stop_after", [0, 1, 2])
def test_cancelled_read_stops_at_authorization_or_discards_late_cursor(stop_after):
    from schemii.common.postgres.console.gateway import PsycopgConsoleReadSession

    app, _, profile, _, postgres = _application()
    console = app.state.services.console
    statements = ["SELECT 1", "SELECT 2"]
    receipt = console.reserve_read_target("reader", connection_id=profile.id,
        database="reports", namespace="qa", console_id="con_" + "a" * 32,
        statements=statements, protect_result=True)
    sent = []
    connection = Mock()
    postgres.cancel_console = Mock()

    def dispatch(sql):
        sent.append(sql)
        if stop_after == len(statements) == len(sent):
            # The last command finished before the idle backend got the signal.
            console.cancel("reader", None, receipt.id)

    connection.cursor.return_value.description = ()
    connection.cursor.return_value.execute.side_effect = dispatch

    def open_read(target, namespace, queries, *, on_started, page_memory_bytes):
        assert on_started(123)
        return PsycopgConsoleReadSession(connection, 123, queries, page_memory_bytes=page_memory_bytes)

    def check_session():
        if len(sent) == stop_after and console._repository.get("reader", receipt.id).backend_pid:
            console.cancel("reader", None, receipt.id)

    postgres.open_console_read_session = open_read
    console.run("reader", receipt.id, check_session=check_session)
    final = console.get_owned("reader", receipt.id)
    postgres.cancel_console.assert_called_once()
    assert sent == statements[:stop_after]
    assert final.status == "cancelled" and final.error_code == "postgres_console_cancelled"
    assert not final.results and receipt.id not in console._active_targets
    assert receipt.id not in console._active_read_sessions and receipt.id not in console._protected_results
    if sent:
        connection.close.assert_called_once()


def _open_write(monkeypatch, **limits):
    from schemii.common.postgres.console import gateway, incremental
    from tests.test_query_cancellation import Connection

    app, auth, _, workspace, postgres = _application()
    console = app.state.services.console
    # Keep the transaction, progress and single-row dispatch paths real.
    connection = Connection()
    connection.rollback = Mock()
    connection.close = Mock()
    monkeypatch.setattr(incremental.generators, "send", lambda pg: "send")
    monkeypatch.setattr(incremental.generators, "fetch", lambda pg: "fetch")
    transformer = Mock()
    transformer.load_row.return_value = (123,)
    monkeypatch.setattr(incremental, "Transformer", lambda _: transformer)
    native = gateway.PsycopgConsoleTransaction(connection, 123, **limits)
    postgres.open_console_transaction = lambda *args: native
    postgres.cancel_console = Mock()  # An idle backend cannot interrupt the worker.
    opened = console.create_transaction("reader", workspace.id, ConsoleTransactionCreate(
        console_id="con_" + "a" * 32, expected_workspace_revision=workspace.revision,
        expected_settings_revision=1))
    return console, auth, postgres, connection, native, opened


@pytest.mark.parametrize(("reason", "stop_after"), [
    ("cancel", 0), ("cancel", 1), ("gateway", 0), ("completion", 2),
    ("revoke", 0), ("revoke", 1),
])
def test_transaction_stop_during_authorization_cannot_be_committed(monkeypatch, reason, stop_after):
    console, auth, postgres, connection, native, opened = _open_write(monkeypatch)
    workspace_id = opened.workspace_id
    statements = ["UPDATE items SET id = 1", "UPDATE items SET id = 2"]
    receipt = console.reserve_transaction_execution("reader", workspace_id, opened.id,
        ConsoleTransactionExecutionCreate(expected_revision=opened.revision, statements=statements))
    sent = connection.executed
    waiting, release = Event(), Event()
    get_profile = console._connections.get
    execute_native = native.execute

    def wait_for_stop():
        waiting.set()
        assert release.wait(3)

    def get(*args):
        if reason == "revoke" and len(sent) == stop_after:
            wait_for_stop()
        return get_profile(*args)

    def check_session():
        if reason == "cancel" and len(sent) == stop_after:
            wait_for_stop()

    def execute(script):
        if reason == "gateway":
            # The gateway can still wait for its own authority before progress(0).
            wait_for_stop()
        results = execute_native(script)
        if reason == "completion":
            wait_for_stop()
        return results

    monkeypatch.setattr(console._connections, "get", get)
    monkeypatch.setattr(native, "execute", execute)
    with ThreadPoolExecutor(max_workers=1) as pool:
        worker = pool.submit(console.run_transaction, "reader", receipt.id, check_session=check_session)
        try:
            assert waiting.wait(2)
            if reason != "revoke":
                console.cancel("reader", workspace_id, receipt.id)
                postgres.cancel_console.assert_called_once()
            else:
                _revoke(auth)
        finally:
            release.set()
        worker.result(timeout=3)

    final = console.get_owned("reader", receipt.id)
    assert sent == statements[:stop_after]
    if reason != "revoke":
        assert final.status == "cancelled" and final.error_code == "postgres_console_cancelled"
    else:
        assert final.status == "failed" and final.error_code == "console_connection_revoked"
    assert not final.results and receipt.id not in console._active_targets
    assert console.activity("reader", receipt.id)["completedStatementIndexes"] == list(range(stop_after))
    current = console.get_transaction("reader", workspace_id, opened.id)
    assert current.status in {"expired", "failed"}
    command = ConsoleTransactionCommand(expected_revision=current.revision)
    with pytest.raises(ConsoleServiceError):
        console.commit_transaction("reader", workspace_id, opened.id, command)
    if current.status == "failed":
        console.rollback_transaction("reader", workspace_id, opened.id, command)
    assert connection.commits == 0
    connection.rollback.assert_called_once()
    connection.close.assert_called_once()
    assert opened.id not in console._active_transactions


@pytest.mark.parametrize("cancel", [True, False], ids=["cancelled", "failed"])
@pytest.mark.parametrize("failure", ["receipt", "returning", "cleanup"])
def test_concurrent_commit_cannot_accept_an_unsuccessful_write(monkeypatch, failure, cancel):
    from psycopg import pq
    from schemii.schemii.console.repository import ConsoleStorageUnavailableError
    from tests.test_raw_console import PgResult

    console, _, _, connection, native, opened = _open_write(monkeypatch, maximum_result_bytes=1)
    key = ("reader", opened.workspace_id, opened.id)
    sql = "UPDATE items SET id = 123"
    if failure == "returning":
        sql += " RETURNING id"
    receipt = console.reserve_transaction_execution(*key, ConsoleTransactionExecutionCreate(
        expected_revision=opened.revision, statements=[sql]))
    command = ConsoleTransactionCommand(expected_revision=console.get_transaction(*key).revision)
    native.commit = Mock(wraps=native.commit)
    repository = console._repository
    if failure != "returning":
        repository.succeed = Mock(side_effect=ConsoleStorageUnavailableError("Receipt unavailable"))
    if failure == "cleanup":
        # Even the original open revision can survive a metadata outage. A
        # waiter that already selected the session must still reject COMMIT.
        repository.fail_transaction = Mock(side_effect=ConsoleStorageUnavailableError())
        repository.expire_transaction = Mock(side_effect=ConsoleStorageUnavailableError())
        repository.fail = Mock(side_effect=ConsoleStorageUnavailableError())
        connection.rollback.side_effect = RuntimeError("Lost connection")

    dispatched, selected, reported, finish = Event(), Event(), Event(), Event()
    wait = connection.wait
    select_session = console._session
    record_failure = console._record_run_failure

    def fetch(action):
        if action == "fetch" and not dispatched.is_set():
            dispatched.set()
            assert selected.wait(3)
            if failure == "returning":
                return PgResult(pq.ExecStatus.SINGLE_TUPLE, [(b"123",)])
        return wait(action)

    def select_commit(*args):
        session = select_session(*args)
        selected.set()
        return session

    def publish_failure(*args):
        record_failure(*args)
        reported.set()
        assert finish.wait(3)

    connection.wait = fetch
    monkeypatch.setattr(console, "_record_run_failure", publish_failure)
    with ThreadPoolExecutor(max_workers=2) as pool:
        worker = pool.submit(console.run_transaction, "reader", receipt.id)
        try:
            assert dispatched.wait(2)
            if cancel:
                console.cancel("reader", opened.workspace_id, receipt.id)
            monkeypatch.setattr(console, "_session", select_commit)
            commit = pool.submit(console.commit_transaction, *key, command)
            assert reported.wait(2)
            with pytest.raises(ConsoleServiceError):
                commit.result(timeout=2)
        finally:
            selected.set()
            finish.set()
        worker.result(timeout=2)

    assert connection.executed == [sql] and connection.commits == 0
    native.commit.assert_not_called()
    assert receipt.id not in console._active_targets
    if failure == "cleanup":
        repository.fail.assert_called_once()
        assert repository.fail.call_args.kwargs["cancelled"] == cancel
        repository.expire_transaction.assert_called_once()
        with pytest.raises(ConsoleServiceError):
            console.commit_transaction(*key, command)
    else:
        final = console.get_owned("reader", receipt.id)
        assert final.status == ("cancelled" if cancel else "failed")
        if cancel:
            assert final.error_code == "postgres_console_cancelled"
        elif failure == "returning":
            assert final.error_code == "postgres_console_result_limit"
            assert final.error_statement_index == 0
        current = console.get_transaction(*key)
        if not cancel:
            assert current.status == "failed"
            latest = ConsoleTransactionCommand(expected_revision=current.revision)
            with pytest.raises(ConsoleServiceError, match="rolled back"):
                console.commit_transaction(*key, latest)
            assert console.rollback_transaction(*key, latest).status == "rolled_back"
        else:
            assert current.status == "expired"
    connection.rollback.assert_called_once()
    connection.close.assert_called_once()
    assert opened.id not in console._active_transactions


@pytest.mark.parametrize("cancel", [False, True], ids=["failed", "late-cancel"])
def test_failed_write_releases_session_when_metadata_admission_fails(monkeypatch, cancel):
    from psycopg import pq
    from schemii.common.errors import MetadataCapacityError
    from schemii.schemii.console.repository import PostgresConsoleRepository
    from tests.test_raw_console import PgResult

    console, _, _, connection, _, opened = _open_write(monkeypatch)
    key = ("reader", opened.workspace_id, opened.id)
    sql = "UPDATE items SET id = 1 / 0"
    receipt = console.reserve_transaction_execution(*key, ConsoleTransactionExecutionCreate(
        expected_revision=opened.revision, statements=[sql]))
    wait = connection.wait

    def reject_query(action):
        response = wait(action)
        if action == "fetch" and response is not None:
            connection.pgconn.transaction_status = pq.TransactionStatus.INERROR
            return PgResult(pq.ExecStatus.FATAL_ERROR, error=(b"division by zero", b"22012"))
        return response

    def deny_admission():
        # The active backend has already been unpublished. Cancellation can
        # still reach the execution receipt while failure is being recorded.
        if cancel and opened.id in console._active_transactions:
            console.cancel("reader", opened.workspace_id, receipt.id)
        raise MetadataCapacityError()

    connection.wait = reject_query
    unavailable = PostgresConsoleRepository(deny_admission)
    console._repository.fail_transaction = unavailable.fail_transaction
    console._repository.expire_transaction = unavailable.expire_transaction
    console.run_transaction("reader", receipt.id)

    assert connection.executed == [sql] and connection.commits == 0
    connection.rollback.assert_called_once()
    connection.close.assert_called_once()
    assert opened.id not in console._active_transactions
    final = console.get_owned("reader", receipt.id)
    assert final.status == ("cancelled" if cancel else "failed")
    assert final.error_code == ("postgres_console_cancelled" if cancel else "postgres_console_query_failed")


@pytest.mark.parametrize("stage", ["profile", "admission"])
def test_open_transaction_denial_never_registers_a_session(monkeypatch, stage):
    from contextlib import contextmanager
    from tests.test_console import FakeConsoleTransaction

    app, auth, _, workspace, postgres = _application()
    console = app.state.services.console
    native = FakeConsoleTransaction()
    connections = app.state.services.connections
    use = connections.use

    @contextmanager
    def delayed(owner, identifier):
        if stage == "profile":
            _revoke(auth)
        with use(owner, identifier) as target:
            yield target

    def open_transaction(*args):
        assert stage == "admission"
        _revoke(auth)
        return native

    monkeypatch.setattr(connections, "use", delayed)
    postgres.open_console_transaction = open_transaction
    with pytest.raises(ConsoleServiceError) as denied:
        console.create_transaction("reader", workspace.id, ConsoleTransactionCreate(
            console_id="con_" + "a" * 32, expected_workspace_revision=workspace.revision,
            expected_settings_revision=1))
    assert denied.value.code == "console_connection_revoked"
    assert native.rolled_back == (stage == "admission")
    assert not console._active_transactions


@pytest.mark.parametrize("action", ["execute", "commit", "rollback"])
def test_transaction_rechecks_after_session_lock_and_always_allows_rollback(monkeypatch, action):
    from tests.test_console import FakeConsoleTransaction

    app, auth, _, workspace, postgres = _application()
    console = app.state.services.console
    native = FakeConsoleTransaction()
    postgres.open_console_transaction = lambda *args: native
    opened = console.create_transaction("reader", workspace.id, ConsoleTransactionCreate(
        console_id="con_" + "a" * 32, expected_workspace_revision=workspace.revision,
        expected_settings_revision=1))
    command = ConsoleTransactionCommand(expected_revision=opened.revision)
    session = console._active_transactions[opened.id]
    if action == "rollback":
        _revoke(auth)
        rolled_back = console.rollback_transaction("reader", workspace.id, opened.id, command)
        assert rolled_back.status == "rolled_back"
    else:
        if action == "execute":
            receipt = console.reserve_transaction_execution("reader", workspace.id, opened.id,
                ConsoleTransactionExecutionCreate(expected_revision=opened.revision,
                                                  statements=["UPDATE items SET id = 1"]))
        selected = Event()
        get_session = console._session

        def select(*args):
            result = get_session(*args)
            selected.set()
            return result

        monkeypatch.setattr(console, "_session", select)
        with ThreadPoolExecutor(max_workers=1) as pool:
            with session.lock:
                if action == "execute":
                    future = pool.submit(console.run_transaction, "reader", receipt.id)
                else:
                    future = pool.submit(console.commit_transaction, "reader", workspace.id, opened.id, command)
                assert selected.wait(2)
                _revoke(auth)
            if action == "execute":
                future.result(timeout=2)
                final = console.get_owned("reader", receipt.id)
                assert final.status == "failed" and final.error_code == "console_connection_revoked"
                assert receipt.id not in console._active_targets
            else:
                with pytest.raises(ConsoleServiceError) as denied:
                    future.result(timeout=2)
                assert denied.value.code == "console_connection_revoked"
        assert console.get_transaction("reader", workspace.id, opened.id).status == "expired"
    assert native.rolled_back and not native.committed and not native.executed
    assert opened.id not in console._active_transactions


def test_application_registers_bulk_work_guard_for_workspace_lifecycle():
    app, _, _, workspace, _ = _application()
    workspaces = app.state.services.workspaces
    job_repository = app.state.bulk_jobs.repository
    job_repository.list = lambda owner, workspace_id: [
        {"status": "queued"}
    ] if workspace_id == workspace.id else []

    with pytest.raises(WorkspaceMutationBlockedError):
        workspaces.delete("reader", workspace.id, workspace.revision)


def test_migration_worker_uses_managed_grant_and_rechecks_revocation():
    app, auth, profile, _, _ = _application()
    raw = app.state.services.connections
    coordinator = app.state.services.migrations.execution_coordinator
    scoped = coordinator.connection_access

    with pytest.raises(ConnectionNotFoundError):
        with raw.use("reader", profile.id):
            pass
    with scoped.use("reader", profile.id) as selected:
        assert selected.owner_id == SCHEMII_CONNECTION_OWNER_ID
    with pytest.raises(ConnectionNotFoundError):
        with scoped.use("stranger", profile.id):
            pass

    with auth.store.transaction(write=True) as state:
        state["roles"]["readers"]["connections"] = []
    with pytest.raises(ConnectionNotFoundError):
        with scoped.use("reader", profile.id):
            pass


def test_ai_live_context_refresh_and_relation_tools_use_same_revocable_grant():
    app, auth, profile, workspace, postgres = _application()
    service = app.state.ai_service
    repository = service.repository
    chat = repository.create_chat("reader", workspace.id, "Read reports", "provider", "model",
                                  AiCapabilities(live_catalog=True, structured_data_read=True))
    turn, _ = repository.create_turn("reader", chat.id, "Describe items", None, 4, 2, 100)

    class Runtime:
        def status(self, owner):
            return {"healthy": True, "providers": [{"id": "provider", "available": True,
                    "models": [{"id": "model", "status": "active"}]}]}

        def run(self, owner, turn_id, provider, model, system, prompt, tools, **kwargs):
            context = json.loads(system.split("\nCONTEXT ", 1)[1])
            assert context["liveCatalog"]["tables"][0]["name"] == "items"
            return PiReply("One items table.", ())

    service.runtime = Runtime()
    service.run_turn("reader", chat.id, turn.id)
    assert repository.get_turn("reader", chat.id, turn.id).status == "succeeded"
    assert postgres.resolved_owners == [SCHEMII_CONNECTION_OWNER_ID]
    assert service._zen_scope("reader", workspace.id) == (
        "schemii", SCHEMII_CONNECTION_OWNER_ID, profile.id)

    refreshed = service._refresh_tool_context("reader", chat,
        'Instructions\nCONTEXT {"workspace": {}, "design": {}}')
    assert json.loads(refreshed.split("\nCONTEXT ", 1)[1])["liveCatalog"]["tables"][0]["name"] == "items"
    listed = relation_browser(
        service.services, connection_access=service.connection_access
    ).list(
        "reader", workspace.id, cursor=None, page_size=20, search=None)
    assert [relation.name for relation in listed.relations] == ["items"]
    assert postgres.resolved_owners == [SCHEMII_CONNECTION_OWNER_ID] * 3

    with auth.store.transaction(write=True) as state:
        state["roles"]["readers"]["connections"] = []
    with pytest.raises(ConnectionNotFoundError):
        service._refresh_tool_context("reader", chat,
            'Instructions\nCONTEXT {"workspace": {}, "design": {}}')
    with pytest.raises(ConnectionNotFoundError):
        relation_browser(
            service.services, connection_access=service.connection_access
        ).list(
            "reader", workspace.id, cursor=None, page_size=20, search=None)
    with pytest.raises(ConnectionNotFoundError):
        service._zen_scope("reader", workspace.id)


def test_managed_writer_console_and_ai_use_exact_profile_and_do_not_fall_back():
    from tests.test_console import FakeConsoleTransaction
    from schemii.common.postgres.console.models import (
        ConsoleExecutionCreate, ConsoleTransactionCommand, ConsoleTransactionCreate,
        ConsoleTransactionExecutionCreate,
    )
    from schemii.schemii.ai.write_actions import execute_write
    from schemii.schemii.console.service import ConsoleServiceError

    class WriterGateway(CatalogGateway):
        def __init__(self):
            super().__init__()
            self.opened = []
            self.transactions = []

        def open_console_transaction(self, connection, namespace):
            assert namespace == "qa"
            self.opened.append((connection.owner_id, connection.username))
            transaction = FakeConsoleTransaction()
            self.transactions.append(transaction)
            return transaction

    gateway = WriterGateway()
    app, auth, profile, workspace, _ = _application(
        postgres=gateway, username="scoped_writer")
    services = app.state.services
    # A stronger personal identity exists, but is never selected for this workspace.
    personal = services.connections.create("reader", PostgresConnectionCreate(
        name="Private owner", host="localhost", database="reports",
        username="database_owner", password="private-owner-password"))
    console = services.console
    transaction = console.create_transaction("reader", workspace.id, ConsoleTransactionCreate(
        console_id="con_" + "a" * 32, expected_workspace_revision=workspace.revision,
        expected_settings_revision=console.settings("reader").revision))
    execution = console.reserve_transaction_execution("reader", workspace.id, transaction.id,
        ConsoleTransactionExecutionCreate(expected_revision=transaction.revision,
            statements=["UPDATE qa.items SET id=2 WHERE id=1"]))
    console.run_transaction("reader", execution.id)
    assert console.get("reader", workspace.id, execution.id).status == "succeeded"
    current = console.get_transaction("reader", workspace.id, transaction.id)
    assert console.commit_transaction("reader", workspace.id, transaction.id,
        ConsoleTransactionCommand(expected_revision=current.revision)).status == "committed"
    outcome = execute_write(services, "reader", workspace.id, workspace.revision,
        {"statements": ["UPDATE qa.items SET id=3 WHERE id=2"]})
    assert outcome["commitOutcome"] == "committed"
    assert gateway.opened == [(SCHEMII_CONNECTION_OWNER_ID, "scoped_writer")] * 2
    assert all(transaction.committed for transaction in gateway.transactions)
    # A writer profile does not weaken the safe-read execution contract.
    with pytest.raises(ConsoleServiceError):
        console.reserve("reader", workspace.id, ConsoleExecutionCreate(
            console_id="con_" + "c" * 32, expected_workspace_revision=workspace.revision,
            expected_settings_revision=console.settings("reader").revision,
            mode="managed_read", statements=["UPDATE qa.items SET id=4"]))
    assert gateway.opened == [(SCHEMII_CONNECTION_OWNER_ID, "scoped_writer")] * 2

    with auth.store.transaction(write=True) as state:
        state["roles"]["readers"]["connections"] = []
    for action in (
        lambda: console.create_transaction("reader", workspace.id, ConsoleTransactionCreate(
            console_id="con_" + "b" * 32, expected_workspace_revision=workspace.revision,
            expected_settings_revision=console.settings("reader").revision)),
        lambda: execute_write(services, "reader", workspace.id, workspace.revision,
            {"statements": ["UPDATE qa.items SET id=4"]}),
    ):
        with pytest.raises(ConsoleServiceError) as revoked:
            action()
        assert revoked.value.code == "console_connection_missing"
    assert gateway.opened == [(SCHEMII_CONNECTION_OWNER_ID, "scoped_writer")] * 2
    assert services.connections.get("reader", personal.id).username == "database_owner"
    assert profile.owner_id == SCHEMII_CONNECTION_OWNER_ID
