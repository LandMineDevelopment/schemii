"""All checked PostgreSQL operations revalidate after admission, before setup SQL."""

from datetime import datetime, timezone

import pytest

from schemii.common.connections.operations import TargetOperation
from schemii.common.connections.store import ConnectionNotFoundError
from schemii.common.postgres.errors import PostgresConsoleCancelledError
from schemii.common.postgres.gateway import ColumnConversionBatch
from schemii.common.query_executions.cancellation import QueryCancellationRegistry
from tests.test_discovery_admission import ProbeDriver
from tests.test_migration_execution import (
    CONNECTION_ID,
    OWNER_ID,
    _catalog,
    _managed_review,
)
from tests.test_postgres_gateway import FakeConnection, _migration_target


@pytest.mark.parametrize(
    ("method", "operation"),
    [
        ("table_emptiness", TargetOperation.MIGRATION_REVIEW),
        ("table_column_rebuild_blockers", TargetOperation.MIGRATION_REVIEW),
        ("validate_column_conversion", TargetOperation.MIGRATION_REVIEW),
        ("execute_console", TargetOperation.BROWSE_ROWS),
        ("open_console_read_session", TargetOperation.CONSOLE_READ),
        ("open_console_transaction", TargetOperation.RAW_SESSION),
        ("console_activity", TargetOperation.CONSOLE_READ),
    ],
)
def test_grant_revoked_during_login_prevents_setup_sql(monkeypatch, method, operation):
    gateway, factory, _ = _migration_target()
    monkeypatch.setattr(gateway, "_introspect_connection", lambda *_: _catalog())
    service, _, auth, _ = _managed_review(gateway)

    def connect(**parameters):
        opened = factory(**parameters)
        with auth.store.transaction(write=True) as state:
            state["roles"]["readers"]["connections"].clear()
        return opened

    before = len(factory.connections)
    monkeypatch.setattr(gateway, "_connect_factory", connect)
    with (
        pytest.raises(ConnectionNotFoundError),
        service._connections.use_operation(
            OWNER_ID, CONNECTION_ID, operation, gateway
        ) as target,
    ):
        invoke = getattr(gateway, method)
        connection = target.connection
        if method.startswith("table_"):
            invoke(connection, "public", ("items",))
        elif method == "validate_column_conversion":
            with ColumnConversionBatch() as batch:
                invoke(connection, "SELECT 1", batch=batch)
        elif method == "console_activity":
            invoke(connection, 32, started_before=datetime.now(timezone.utc))
        elif method == "open_console_transaction":
            invoke(connection, "public").rollback()
        else:
            extra = (
                {"page_memory_bytes": 4096}
                if method == "open_console_read_session"
                else {}
            )
            invoke(
                connection,
                "public",
                ("SELECT 1",),
                on_started=lambda pid: False,
                **extra,
            )
    assert len(factory.connections) == before + 1
    assert not factory.connections[-1].executed
    assert factory.connections[-1].closed
    assert gateway.observation_snapshot()["ordinary"]["permits"] == 0
    assert gateway.observation_snapshot()["monitoring"]["permits"] == 0


def test_conversion_denial_after_setup_is_not_a_cast_error(monkeypatch):
    gateway, factory, _ = _migration_target()
    monkeypatch.setattr(gateway, "_introspect_connection", lambda *_: _catalog())
    service, _, auth, _ = _managed_review(gateway)
    original = FakeConnection.rows_for

    def lose_grant(connection, sql):
        rows = original(connection, sql)
        if "extra_float_digits" in sql:
            with auth.store.transaction(write=True) as state:
                state["roles"]["readers"]["connections"].clear()
        return rows

    monkeypatch.setattr(FakeConnection, "rows_for", lose_grant)
    with (
        pytest.raises(ConnectionNotFoundError),
        service._connections.use_operation(
            OWNER_ID, CONNECTION_ID, TargetOperation.MIGRATION_REVIEW, gateway
        ) as target,
        ColumnConversionBatch() as batch,
    ):
        gateway.validate_column_conversion(target.connection, "SELECT 1", batch=batch)
    database = factory.connections[-1]
    assert "extra_float_digits" in database.executed[-1][0]
    assert database.rollbacks == 1 and database.closed


def test_owner_cancellation_remains_available_after_grant_loss(monkeypatch):
    gateway, factory, _ = _migration_target()
    monkeypatch.setattr(gateway, "_introspect_connection", lambda *_: _catalog())
    service, _, auth, _ = _managed_review(gateway)
    factory.responses["pg_cancel_backend"] = [{"cancelled": True}]
    with service._connections.use_operation(
        OWNER_ID, CONNECTION_ID, TargetOperation.CONSOLE_READ, gateway
    ) as target:
        with auth.store.transaction(write=True) as state:
            state["roles"]["readers"]["connections"].clear()
        assert gateway.cancel_console(target.connection, 32)
    assert factory.connections[-1].closed
    assert gateway.observation_snapshot()["control"]["permits"] == 0


@pytest.mark.parametrize("retained", [True, False])
def test_stopped_assistant_turn_does_not_run_setup_after_login(monkeypatch, retained):
    driver = ProbeDriver("analytics")
    gateway = driver.gateway
    monkeypatch.setattr(gateway, "_introspect_connection", lambda *_: _catalog())
    service, _, _, _ = _managed_review(gateway)
    driver.opened.clear()
    driver.responses["pg_backend_pid() AS backend_pid"] = [
        {"database": "analytics", "backend_pid": 7123}
    ]
    turns = QueryCancellationRegistry()
    key = OWNER_ID, "chat", "turn"
    driver.on_open = lambda: turns.cancel(*key)
    with (
        pytest.raises(PostgresConsoleCancelledError),
        turns.scope(*key),
        service._connections.use_operation(
            OWNER_ID, CONNECTION_ID, TargetOperation.CONSOLE_READ, gateway
        ) as target,
    ):
        if retained:
            gateway.open_console_read_session(
                target.connection,
                "public",
                ("SELECT 1",),
                on_started=lambda pid: False,
                page_memory_bytes=4096,
            )
        else:
            gateway.execute_console(
                target.connection, "public", ("SELECT 1",), on_started=lambda pid: False
            )
    assert len(driver.opened) == 1
    assert not driver.opened[0].executed
    assert driver.opened[0].closed
    assert gateway.observation_snapshot()["ordinary"]["permits"] == 0
