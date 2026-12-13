from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

import pytest

from schemii.common.connections.models import ResolvedPostgresConnection
from schemii.common.postgres import (
    MAX_CONNECT_TIMEOUT_SECONDS,
    PostgresCatalogLimitError,
    PostgresCatalogLimits,
    PostgresConnectionError,
    PostgresDatabaseMismatchError,
    PostgresNamespaceNotFoundError,
    PsycopgPostgresGateway,
    compute_catalog_fingerprint,
)
from schemii.common.postgres.errors import (
    PostgresCatalogValidationError,
    PostgresMigrationExecutionError,
    PostgresMigrationPreconditionError,
    PostgresMigrationStaleError,
)


_REQUESTED_TABLE = object()


class FakeCursor:
    def __init__(self, connection: "FakeConnection") -> None:
        self.connection = connection
        self.rows: list[dict[str, Any]] = []
        self.offset = 0
        self.closed = False

    def execute(self, query: str, parameters: tuple[Any, ...] = ()) -> None:
        self.connection.executed.append((query, parameters))
        self.rows = [dict(row) for row in self.connection.rows_for(query)]
        for row in self.rows:
            if row.get("table_name") is _REQUESTED_TABLE:
                _, row["table_name"] = parameters
            for field in (
                "partition_key",
                "default_expression",
                "definition",
                "predicate",
                "identity_arguments",
                "arguments",
                "return_type",
                "query_definition",
            ):
                bytes_field = f"{field}_bytes"
                if bytes_field in query and bytes_field not in row:
                    value = row.get(field)
                    row[bytes_field] = (
                        len(value.encode("utf-8")) if isinstance(value, str) else None
                    )
        self.offset = 0

    def fetchall(self) -> list[dict[str, Any]]:
        return self.rows

    def fetchmany(self, size: int) -> list[dict[str, Any]]:
        rows = self.rows[self.offset : self.offset + size]
        self.offset += len(rows)
        return rows

    def close(self) -> None:
        self.closed = True
        self.connection.closed_cursors += 1


class FakeConnection:
    def __init__(self, responses: dict[str, list[dict[str, Any]]]) -> None:
        self.responses = responses
        self.executed: list[tuple[str, tuple[Any, ...]]] = []
        self.closed_cursors = 0
        self.cursor_names: list[str | None] = []
        self.rollbacks = 0
        self.commits = 0
        self.closed = False

    def cursor(self, *, name: str | None = None) -> FakeCursor:
        self.cursor_names.append(name)
        return FakeCursor(self)

    def rows_for(self, query: str) -> list[dict[str, Any]]:
        for marker, rows in self.responses.items():
            if marker in query:
                return rows
        if (
            query.startswith("BEGIN TRANSACTION")
            or query.startswith("SET LOCAL")
            or query.startswith("SELECT set_config(")
        ):
            return []
        raise AssertionError("unexpected query")

    def rollback(self) -> None:
        self.rollbacks += 1

    def commit(self) -> None:
        self.commits += 1

    def close(self) -> None:
        self.closed = True


class FakeConnectFactory:
    def __init__(self, responses: dict[str, list[dict[str, Any]]]) -> None:
        self.responses = responses
        self.parameters: list[dict[str, Any]] = []
        self.connections: list[FakeConnection] = []

    def __call__(self, **parameters: Any) -> FakeConnection:
        self.parameters.append(parameters)
        connection = FakeConnection(self.responses)
        self.connections.append(connection)
        return connection


def resolved_connection(*, password: str | None = None) -> ResolvedPostgresConnection:
    return ResolvedPostgresConnection(
        id="pg_0123456789abcdef0123456789abcdef",
        revision=1,
        name="Reporting",
        host="postgres.internal",
        port=5432,
        database="analytics",
        username="reader",
        password=password,
        ssl_mode="require",
        connect_timeout=30,
    )


def test_incremental_console_caps_before_adapting_following_rows_and_drains(monkeypatch):
    from types import SimpleNamespace
    import threading
    from psycopg import pq
    from schemii.common.postgres.console import gateway, incremental
    from schemii.common.postgres.errors import PostgresConsoleLimitError
    from tests.test_raw_console import PgResult

    responses = iter([PgResult(pq.ExecStatus.SINGLE_TUPLE, [(str(n).encode(),)]) for n in range(20)]
                     + [PgResult(pq.ExecStatus.TUPLES_OK), None])
    sent, loaded, cancelled = [], [], []
    pg = SimpleNamespace(transaction_status=pq.TransactionStatus.ACTIVE,
                         send_query_params=lambda statement, params: sent.append(statement),
                         set_single_row_mode=lambda: None)
    class Loader:
        def set_pgresult(self, response, set_loaders): self.response = response
        def load_row(self, index, factory):
            loaded.append(True)
            return tuple(value.decode() for value in self.response.rows[index])
    def wait(action):
        if action != "fetch": return None
        result = next(responses)
        if result is None: pg.transaction_status = pq.TransactionStatus.INTRANS
        return result
    connection = SimpleNamespace(lock=threading.RLock(), info=SimpleNamespace(encoding="utf-8"),
        pgconn=pg, _start_query=lambda: "start", wait=wait,
        cancel_safe=lambda **kwargs: cancelled.append(True), close=lambda: None)
    monkeypatch.setattr(incremental.generators, "send", lambda pg: "send")
    monkeypatch.setattr(incremental.generators, "fetch", lambda pg: "fetch")
    monkeypatch.setattr(incremental, "Transformer", lambda _: Loader())
    with pytest.raises(PostgresConsoleLimitError):
        gateway.execute_console_statements(connection, ["UPDATE marker RETURNING value", "SELECT 1"], maximum_result_bytes=10)
    assert sent == [b"UPDATE marker RETURNING value"]
    assert len(loaded) == 3
    assert cancelled == [True]
    assert pg.transaction_status == pq.TransactionStatus.INTRANS


def test_incremental_console_empty_result_keeps_final_metadata(monkeypatch):
    from types import SimpleNamespace
    import threading
    from psycopg import pq
    from schemii.common.postgres.console import gateway, incremental
    from tests.test_raw_console import PgResult

    responses = iter([PgResult(pq.ExecStatus.TUPLES_OK, command=b"SELECT 0"), None])
    sent = []
    connection = SimpleNamespace(lock=threading.RLock(), info=SimpleNamespace(encoding="utf-8"),
        pgconn=SimpleNamespace(transaction_status=pq.TransactionStatus.INTRANS,
            send_query_params=lambda statement, params: sent.append(statement), set_single_row_mode=lambda: None),
        _start_query=lambda: "start", wait=lambda action: next(responses) if action == "fetch" else None)
    monkeypatch.setattr(incremental.generators, "send", lambda pg: "send")
    monkeypatch.setattr(incremental.generators, "fetch", lambda pg: "fetch")
    monkeypatch.setattr(incremental, "Transformer", lambda _: None)
    monkeypatch.setattr(gateway, "_console_type_names", lambda connection, oids: {25: "text"})
    result, = gateway.execute_console_statements(connection, ["SELECT value WHERE false"])
    assert result.command == "SELECT"
    assert result.rows == ()
    assert [(column.name, column.data_type) for column in result.columns] == [("value", "text")]
    assert sent == [b"SELECT value WHERE false"]


def metadata_responses() -> dict[str, list[dict[str, Any]]]:
    return {
        "schemii_catalog_metadata": [
            {
                "database": "analytics",
                "server_version": "17.2",
                "server_version_num": 170002,
                "server_timezone": "UTC",
            }
        ],
        "schemii_connection_test": [
            {"database": "analytics", "server_version": "17.2"}
        ],
        "schemii_namespace_exists": [{"namespace_exists": True}],
        "schemii_namespaces": [
            {"namespace_name": "public", "is_system": False},
            {"namespace_name": "information_schema", "is_system": True},
        ],
    }


def catalog_responses() -> dict[str, list[dict[str, Any]]]:
    responses = metadata_responses()
    responses.update(
        {
            "schemii_catalog_types": [
                {
                    "type_name": "order_state",
                    "type_kind": "enum",
                    "definition": "CREATE TYPE order_state AS ENUM ('open', 'paid')",
                }
            ],
            "schemii_catalog_tables": [
                {
                    "table_name": "orders",
                    "relation_kind": "r",
                    "is_partition": False,
                    "partition_key": None,
                },
                {
                    "table_name": "users",
                    "relation_kind": "r",
                    "is_partition": False,
                    "partition_key": None,
                },
            ],
            "schemii_catalog_columns": [
                {
                    "relation_name": "orders",
                    "relation_kind": "r",
                    "column_name": "id",
                    "ordinal": 1,
                    "data_type": "bigint",
                    "nullable": False,
                    "default_expression": "nextval('orders_id_seq'::regclass)",
                    "identity_kind": "",
                    "generated_kind": "",
                    "collation_schema": None,
                    "collation_name": None,
                },
                {
                    "relation_name": "orders",
                    "relation_kind": "r",
                    "column_name": "user_id",
                    "ordinal": 2,
                    "data_type": "bigint",
                    "nullable": False,
                    "default_expression": None,
                    "identity_kind": "",
                    "generated_kind": "",
                    "collation_schema": None,
                    "collation_name": None,
                },
                {
                    "relation_name": "users",
                    "relation_kind": "r",
                    "column_name": "id",
                    "ordinal": 1,
                    "data_type": "bigint",
                    "nullable": False,
                    "default_expression": None,
                    "identity_kind": "a",
                    "generated_kind": "",
                    "collation_schema": None,
                    "collation_name": None,
                },
                {
                    "relation_name": "order_totals",
                    "relation_kind": "v",
                    "column_name": "user_id",
                    "ordinal": 1,
                    "data_type": "bigint",
                    "nullable": True,
                    "default_expression": None,
                    "identity_kind": "",
                    "generated_kind": "",
                    "collation_schema": None,
                    "collation_name": None,
                },
                {
                    "relation_name": "daily_orders",
                    "relation_kind": "m",
                    "column_name": "day",
                    "ordinal": 1,
                    "data_type": "date",
                    "nullable": True,
                    "default_expression": None,
                    "identity_kind": "",
                    "generated_kind": "",
                    "collation_schema": None,
                    "collation_name": None,
                },
            ],
            "schemii_catalog_constraints": [
                {
                    "constraint_name": "orders_pkey",
                    "table_name": "orders",
                    "constraint_type": "p",
                    "columns": ["id"],
                    "target_namespace": None,
                    "target_table": None,
                    "target_columns": [],
                    "update_action": " ",
                    "delete_action": " ",
                    "match_type": " ",
                    "validated": True,
                    "deferrable": False,
                    "initially_deferred": False,
                    "definition": "PRIMARY KEY (id)",
                },
                {
                    "constraint_name": "orders_user_unique",
                    "table_name": "orders",
                    "constraint_type": "u",
                    "columns": ["user_id"],
                    "target_namespace": None,
                    "target_table": None,
                    "target_columns": [],
                    "update_action": " ",
                    "delete_action": " ",
                    "match_type": " ",
                    "validated": True,
                    "deferrable": False,
                    "initially_deferred": False,
                    "definition": "UNIQUE (user_id)",
                },
                {
                    "constraint_name": "orders_id_check",
                    "table_name": "orders",
                    "constraint_type": "c",
                    "columns": ["id"],
                    "target_namespace": None,
                    "target_table": None,
                    "target_columns": [],
                    "update_action": " ",
                    "delete_action": " ",
                    "match_type": " ",
                    "validated": True,
                    "deferrable": False,
                    "initially_deferred": False,
                    "definition": "CHECK ((id > 0))",
                },
                {
                    "constraint_name": "orders_user_fkey",
                    "table_name": "orders",
                    "constraint_type": "f",
                    "columns": ["user_id"],
                    "target_namespace": "public",
                    "target_table": "users",
                    "target_columns": ["id"],
                    "update_action": "c",
                    "delete_action": "r",
                    "match_type": "s",
                    "validated": True,
                    "deferrable": False,
                    "initially_deferred": False,
                    "definition": "FOREIGN KEY (user_id) REFERENCES users(id)",
                },
                {
                    "constraint_name": "orders_id_exclusion",
                    "table_name": "orders",
                    "constraint_type": "x",
                    "columns": ["id"],
                    "target_namespace": None,
                    "target_table": None,
                    "target_columns": [],
                    "update_action": " ",
                    "delete_action": " ",
                    "match_type": " ",
                    "validated": True,
                    "deferrable": False,
                    "initially_deferred": False,
                    "definition": "EXCLUDE USING gist (id WITH =)",
                },
                {
                    "constraint_name": "orders_user_id_not_null",
                    "table_name": "orders",
                    "constraint_type": "n",
                    "columns": ["user_id"],
                    "target_namespace": None,
                    "target_table": None,
                    "target_columns": [],
                    "update_action": " ",
                    "delete_action": " ",
                    "match_type": " ",
                    "validated": True,
                    "deferrable": False,
                    "initially_deferred": False,
                    "definition": "NOT NULL user_id",
                },
            ],
            "schemii_catalog_indexes": [
                {
                    "table_name": "orders",
                    "index_name": "orders_id_desc_idx",
                    "definition": "CREATE INDEX orders_id_desc_idx ON public.orders USING btree (id DESC)",
                    "method": "btree",
                    "is_unique": False,
                    "is_valid": True,
                    "predicate": None,
                }
            ],
            "schemii_catalog_triggers": [
                {
                    "table_name": "orders",
                    "trigger_name": "orders_audit",
                    "definition": "CREATE TRIGGER orders_audit BEFORE UPDATE ON orders EXECUTE FUNCTION audit_order()",
                    "enabled": "O",
                }
            ],
            "schemii_catalog_functions": [
                {
                    "function_name": "audit_order",
                    "function_kind": "f",
                    "identity_arguments": "",
                    "arguments": "",
                    "return_type": "trigger",
                    "language": "plpgsql",
                    "definition": "CREATE FUNCTION public.audit_order() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN RETURN NEW; END $$",
                }
            ],
            "schemii_catalog_views": [
                {
                    "view_name": "daily_orders",
                    "relation_kind": "m",
                    "query_definition": "SELECT current_date AS day;",
                    "populated": True,
                },
                {
                    "view_name": "order_totals",
                    "relation_kind": "v",
                    "query_definition": "SELECT user_id FROM orders;",
                    "populated": True,
                },
            ],
        }
    )
    return responses


def test_connection_uses_safe_bounded_parameters_and_omits_missing_password() -> None:
    factory = FakeConnectFactory(metadata_responses())
    gateway = PsycopgPostgresGateway(connect_factory=factory)

    result = gateway.test_connection(resolved_connection())

    assert result.ok is True
    assert result.database == "analytics"
    assert factory.parameters[0]["application_name"] == "schemii"
    assert factory.parameters[0]["connect_timeout"] == MAX_CONNECT_TIMEOUT_SECONDS
    assert factory.parameters[0]["autocommit"] is False
    assert callable(factory.parameters[0]["row_factory"])
    assert "password" not in factory.parameters[0]
    connection = factory.connections[0]
    assert connection.rollbacks == 1
    assert connection.closed is True
    assert connection.closed_cursors == len(connection.executed)
    assert any("statement_timeout" in query for query, _ in connection.executed)


def test_transaction_recovery_binds_status_to_fresh_target_identity() -> None:
    responses = {
        "current_database() AS database": [
            {
                "database": "analytics",
                "database_oid": "16384",
                "server_version_num": "170002",
                "server_address": "10.0.0.12",
                "server_port": 5432,
            }
        ],
        "pg_xact_status": [{"status": "committed"}],
    }
    factory = FakeConnectFactory(responses)

    recovery = PsycopgPostgresGateway(
        connect_factory=factory,
    ).transaction_status(resolved_connection(), "42")

    assert recovery.status == "committed"
    assert recovery.target_identity == responses["current_database() AS database"][0]
    connection = factory.connections[0]
    assert connection.rollbacks == 1
    assert connection.closed is True
    assert any(
        parameters == ("42",)
        for query, parameters in connection.executed
        if "pg_xact_status" in query
    )


def test_console_transaction_retains_exact_target_until_explicit_commit() -> None:
    factory = FakeConnectFactory(
        {
            "current_database() AS database, pg_backend_pid() AS backend_pid": [
                {"database": "analytics", "backend_pid": 7123}
            ]
        }
    )

    transaction = PsycopgPostgresGateway(
        connect_factory=factory,
    ).open_console_transaction(resolved_connection(), "custom schema")

    connection = factory.connections[0]
    assert transaction.backend_pid == 7123
    assert connection.closed is False
    assert connection.rollbacks == 0
    assert any(
        "idle_in_transaction_session_timeout" in query and "300000ms" in query
        for query, _parameters in connection.executed
    )
    assert any(
        query == 'SET LOCAL search_path TO "custom schema", pg_catalog'
        for query, _parameters in connection.executed
    )

    transaction.commit()

    assert connection.commits == 1
    assert connection.closed is True


def test_console_read_session_uses_configured_idle_timeout() -> None:
    factory = FakeConnectFactory({})
    gateway = PsycopgPostgresGateway(
        connect_factory=factory,
        console_idle_transaction_seconds=420,
    )

    connection = gateway._connect(resolved_connection())  # noqa: SLF001
    gateway._begin_read_only(  # noqa: SLF001 - verifies the shared transaction boundary
        connection,
        repeatable_read=True,
        idle_timeout_ms=gateway._console_idle_transaction_timeout_ms,  # noqa: SLF001
    )

    assert any(
        "idle_in_transaction_session_timeout" in query and "420000ms" in query
        for query, _parameters in connection.executed
    )


def test_driver_failures_are_mapped_without_leaking_credentials_or_driver_text() -> None:
    secret = "this-password-must-not-leak"

    def fail_connect(**parameters: Any) -> Any:
        assert parameters["password"] == secret
        raise RuntimeError(f"dsn with password={secret}; SELECT private_data")

    gateway = PsycopgPostgresGateway(connect_factory=fail_connect)

    with pytest.raises(PostgresConnectionError) as caught:
        gateway.test_connection(resolved_connection(password=secret))

    rendered = str(caught.value)
    assert secret not in rendered
    assert "dsn" not in rendered.lower()
    assert "select" not in rendered.lower()


def test_namespace_check_is_parameterized_and_rejects_database_drift() -> None:
    responses = metadata_responses()
    responses["schemii_catalog_metadata"][0]["database"] = "other_database"
    factory = FakeConnectFactory(responses)
    gateway = PsycopgPostgresGateway(connect_factory=factory)

    with pytest.raises(PostgresDatabaseMismatchError):
        gateway.namespace_exists(resolved_connection(), "custom schema")

    connection = factory.connections[0]
    assert connection.rollbacks == 1
    assert connection.closed is True


def test_namespace_listing_is_bounded_and_preserves_system_classification() -> None:
    factory = FakeConnectFactory(metadata_responses())
    gateway = PsycopgPostgresGateway(connect_factory=factory)

    namespaces = gateway.list_namespaces(resolved_connection())

    assert [(item.name, item.system) for item in namespaces] == [
        ("public", False),
        ("information_schema", True),
    ]
    executed = factory.connections[0].executed
    assert any(
        "schemii_namespaces" in query and parameters == (10_001,)
        for query, parameters in executed
    )


def test_introspection_maps_all_domains_in_one_read_only_snapshot() -> None:
    captured_at = datetime(2026, 8, 29, 12, 0, tzinfo=timezone.utc)
    factory = FakeConnectFactory(catalog_responses())
    gateway = PsycopgPostgresGateway(
        connect_factory=factory,
        clock=lambda: captured_at,
    )

    catalog = gateway.introspect(resolved_connection(), "public")

    assert catalog.captured_at == captured_at
    assert catalog.fingerprint == compute_catalog_fingerprint(catalog)
    assert catalog.types[0].name == "order_state"
    assert catalog.types[0].kind == "enum"
    assert [table.name for table in catalog.tables] == ["orders", "users"]
    orders = catalog.tables[0]
    assert orders.primary_key is not None
    assert orders.primary_key.columns == ("id",)
    assert orders.unique_constraints[0].name == "orders_user_unique"
    assert orders.checks[0].name == "orders_id_check"
    assert orders.not_null_constraints[0].name == "orders_user_id_not_null"
    assert orders.exclusion_constraints[0].name == "orders_id_exclusion"
    assert orders.indexes[0].method == "btree"
    assert orders.triggers[0].enabled == "origin"
    assert catalog.relationships[0].on_update == "CASCADE"
    assert catalog.relationships[0].on_delete == "RESTRICT"
    assert catalog.functions[0].name == "audit_order"
    assert catalog.views[0].columns[0].name == "user_id"
    assert catalog.materialized_views[0].name == "daily_orders"
    assert catalog.materialized_views[0].populated is True

    connection = factory.connections[0]
    begin_statements = [
        query for query, _ in connection.executed if query.startswith("BEGIN TRANSACTION")
    ]
    assert begin_statements == [
        "BEGIN TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"
    ]
    for query, parameters in connection.executed:
        if "schemii_catalog_" in query and "metadata" not in query:
            assert parameters[-2] == "public"
    assert sum(name is not None for name in connection.cursor_names) == 8
    assert connection.rollbacks == 1
    assert connection.closed is True


def test_fingerprint_excludes_capture_time() -> None:
    first = PsycopgPostgresGateway(
        connect_factory=FakeConnectFactory(catalog_responses()),
        clock=lambda: datetime(2026, 1, 1, tzinfo=timezone.utc),
    ).introspect(resolved_connection(), "public")
    second = PsycopgPostgresGateway(
        connect_factory=FakeConnectFactory(catalog_responses()),
        clock=lambda: datetime(2027, 1, 1, tzinfo=timezone.utc),
    ).introspect(resolved_connection(), "public")

    assert first.captured_at != second.captured_at
    assert first.fingerprint == second.fingerprint


def test_table_emptiness_uses_an_exact_bounded_probe() -> None:
    responses = metadata_responses()
    responses["schemii_table_emptiness"] = [{"is_empty": True}]
    factory = FakeConnectFactory(responses)

    result = PsycopgPostgresGateway(connect_factory=factory).table_emptiness(
        resolved_connection(),
        "public",
        ["empty_table"],
    )

    assert result == {"empty_table": True}
    query, parameters = next(
        item
        for item in factory.connections[0].executed
        if "schemii_table_emptiness" in item[0]
    )
    assert 'FROM "public"."empty_table" LIMIT 1' in query
    assert parameters == ()
    assert "count" not in query.lower()


def _rebuild_safety(**changes: bool) -> dict[str, bool]:
    return {
        "column_privileges": False,
        "column_comments": False,
        "column_security_labels": False,
        "column_storage_settings": False,
        "table_inheritance": False,
        "forced_row_security": False,
        "policies": False,
        "extended_statistics": False,
        "publications": False,
        "custom_replica_identity": False,
        "dependent_views": False,
        "custom_rules": False,
        "custom_identity_sequence": False,
        "identity_sequence_metadata": False,
        **changes,
    }


def test_column_rebuild_safety_reports_unpreserved_postgresql_features() -> None:
    responses = metadata_responses()
    responses["schemii_column_rebuild_safety"] = [
        dict(_rebuild_safety(
            column_comments=True,
            table_inheritance=True,
            forced_row_security=True,
            policies=True,
        ), table_name="events")
    ]
    factory = FakeConnectFactory(responses)

    result = PsycopgPostgresGateway(
        connect_factory=factory,
    ).table_column_rebuild_blockers(
        resolved_connection(),
        "public",
        ["events"],
    )

    assert result == {
        "events": (
            "Column comments would be lost.",
            "Physical reordering cannot preserve table inheritance and child-specific values.",
            "Forced row-level security can hide rows during a rebuild.",
            "Row-security policies may depend on physical columns.",
        )
    }
    query, parameters = next(
        item
        for item in factory.connections[0].executed
        if "schemii_column_rebuild_safety" in item[0]
    )
    assert parameters == ("public", "events")
    assert "FROM pg_catalog.pg_inherits" in query
    assert "i.inhparent = c.oid OR i.inhrelid = c.oid" in query
    assert "c.relforcerowsecurity AS forced_row_security" in query
    assert "format('%%I.%%I'" in query
    # An in-place reorder leaves dropped pg_attribute rows behind. Identity
    # inspection must ignore them just like the other column safety checks.
    assert query.count("a.attnum > 0") == 4
    assert query.count("NOT a.attisdropped") == 4


def _migration_target() -> tuple[PsycopgPostgresGateway, FakeConnectFactory, str]:
    responses = catalog_responses()
    responses.update(
        {
            "pg_advisory_xact_lock": [],
            "LOCK TABLE": [],
            "schemii_column_rebuild_safety": [dict(_rebuild_safety(), table_name=_REQUESTED_TABLE)],
            "schemii_table_emptiness": [{"is_empty": True}],
            "AS database_oid": [
                {
                    "database": "analytics",
                    "database_oid": "123",
                    "server_version_num": "170002",
                    "server_address": "local",
                    "server_port": 0,
                }
            ],
            "pg_current_xact_id": [{"transaction_id": "42"}],
            "/* reviewed */": [],
        }
    )
    factory = FakeConnectFactory(responses)
    gateway = PsycopgPostgresGateway(connect_factory=factory)
    reviewed = gateway.introspect(resolved_connection(), "public")
    return gateway, factory, reviewed.fingerprint


@pytest.mark.parametrize(
    ("empty", "conversions", "rebuilds", "isolation"),
    [
        ((), (), (), "SERIALIZABLE"),
        (("users",), (), (), "SERIALIZABLE"),
        ((), ("users",), (), "READ COMMITTED"),
        ((), (), ("users",), "READ COMMITTED"),
        (("orders",), (), ("orders",), "READ COMMITTED"),
        (("users",), ("orders",), ("users", 'a"b', "users"), "READ COMMITTED"),
    ],
)
def test_migration_locks_before_revalidation_on_the_execution_connection(
    empty,
    conversions,
    rebuilds,
    isolation,
) -> None:
    gateway, factory, fingerprint = _migration_target()
    events: list[str] = []
    result = gateway.execute_migration(
        resolved_connection(),
        "public",
        fingerprint,
        ["/* reviewed */ SELECT 1"],
        required_empty_tables=empty,
        conversion_tables=conversions,
        rebuild_tables=rebuilds,
        on_started=lambda *_: events.append("started"),
        on_intended=lambda *_: events.append("intended"),
    )

    review, execution = factory.connections
    assert review.closed and execution.closed
    assert execution.commits == 1 and result.completed_step_count == 1
    assert events == ["started", "intended"]
    queries = [query for query, _ in execution.executed]
    assert queries[0] == f"BEGIN TRANSACTION ISOLATION LEVEL {isolation}"
    assert ("SET LOCAL row_security = off" in queries) == bool(conversions or rebuilds)
    assert ("SET LOCAL extra_float_digits = 3" in queries) == bool(conversions)
    locked = [i for i, query in enumerate(queries) if query.startswith("LOCK TABLE")]
    names = sorted(set(empty + conversions + rebuilds))
    assert [queries[i] for i in locked] == [
        'LOCK TABLE "public"."{}" IN ACCESS EXCLUSIVE MODE'.format(
            name.replace('"', '""')
        )
        for name in names
    ]
    assert [
        parameters
        for query, parameters in execution.executed
        if "schemii_column_rebuild_safety" in query
    ] == [("public", name) for name in sorted(set(rebuilds))]
    assert sum("schemii_table_emptiness" in query for query in queries) == len(empty)
    advisory = next(i for i, q in enumerate(queries) if "pg_advisory_xact_lock" in q)
    xid = next(i for i, q in enumerate(queries) if "pg_current_xact_id" in q)
    checks = [
        index
        for index, query in enumerate(queries[:xid])
        if "schemii_catalog_" in query
        or "schemii_column_rebuild_safety" in query
        or "schemii_table_emptiness" in query
    ]
    assert all(advisory < index < min(checks) for index in locked)
    assert advisory < min(checks) < xid < queries.index("/* reviewed */ SELECT 1")


@pytest.mark.parametrize(
    ("change", "error"),
    [
        ("column_comments", PostgresMigrationStaleError),
        ("table_inheritance", PostgresMigrationStaleError),
        ("forced_row_security", PostgresMigrationStaleError),
        ("missing_evidence", PostgresCatalogValidationError),
        ("new_rows", PostgresMigrationPreconditionError),
    ],
)
def test_rebuild_rechecks_blockers_and_empty_tables_before_start(change, error) -> None:
    gateway, factory, fingerprint = _migration_target()
    if change == "new_rows":
        factory.responses["schemii_table_emptiness"] = [{"is_empty": False}]
    elif change == "missing_evidence":
        del factory.responses["schemii_column_rebuild_safety"][0]["forced_row_security"]
    else:
        factory.responses["schemii_column_rebuild_safety"][0][change] = True

    with pytest.raises(error):
        gateway.execute_migration(
            resolved_connection(),
            "public",
            fingerprint,
            ["/* reviewed */ SELECT 1"],
            rebuild_tables=("orders",),
            required_empty_tables=("orders",) if change == "new_rows" else (),
            on_started=lambda *_: pytest.fail("unexpected start"),
            on_intended=lambda *_: pytest.fail("unexpected result"),
        )

    _, execution = factory.connections
    assert execution.closed and execution.rollbacks == 1 and execution.commits == 0
    assert not any("/* reviewed */" in query for query, _ in execution.executed)


def test_cancelled_conversion_in_rebuild_plan_rolls_back_with_safe_sqlstate(
    monkeypatch,
) -> None:
    from psycopg.errors import QueryCanceled

    gateway, factory, fingerprint = _migration_target()
    rows_for = FakeConnection.rows_for

    def cancel_conversion(connection, query):
        if query == "/* conversion guard */":
            raise QueryCanceled("sensitive value")
        return rows_for(connection, query)

    monkeypatch.setattr(FakeConnection, "rows_for", cancel_conversion)
    with pytest.raises(PostgresMigrationExecutionError) as caught:
        gateway.execute_migration(
            resolved_connection(),
            "public",
            fingerprint,
            ["/* reviewed */ SELECT 1", "/* conversion guard */"],
            rebuild_tables=("users",),
            conversion_tables=("orders",),
            on_started=lambda *_: None,
            on_intended=lambda *_: pytest.fail("unexpected result"),
        )

    assert caught.value.completed_step_count == 1
    assert caught.value.sqlstate == "57014"
    assert "sensitive value" not in str(caught.value)
    _, execution = factory.connections
    assert execution.closed and execution.rollbacks == 1 and execution.commits == 0


def test_missing_namespace_has_no_fallback() -> None:
    responses = catalog_responses()
    responses["schemii_namespace_exists"] = [{"namespace_exists": False}]
    factory = FakeConnectFactory(responses)

    with pytest.raises(PostgresNamespaceNotFoundError):
        PsycopgPostgresGateway(connect_factory=factory).introspect(
            resolved_connection(),
            "missing",
        )

    assert not any(
        "schemii_catalog_tables" in query
        for query, _ in factory.connections[0].executed
    )


def test_catalog_object_limits_reject_instead_of_returning_partial_authority() -> None:
    responses = catalog_responses()
    factory = FakeConnectFactory(responses)
    limits = PostgresCatalogLimits(max_tables=1)

    with pytest.raises(PostgresCatalogLimitError) as caught:
        PsycopgPostgresGateway(
            connect_factory=factory,
            limits=limits,
        ).introspect(resolved_connection(), "public")

    assert caught.value.category == "tables"
    assert caught.value.limit == 1
    assert factory.connections[0].rollbacks == 1
    assert factory.connections[0].closed is True


def test_catalog_text_is_rejected_before_an_oversized_value_is_materialized() -> None:
    responses = catalog_responses()
    responses["schemii_catalog_functions"][0]["definition"] = "x" * 256
    factory = FakeConnectFactory(responses)

    with pytest.raises(PostgresCatalogLimitError) as caught:
        PsycopgPostgresGateway(
            connect_factory=factory,
            limits=PostgresCatalogLimits(max_definition_bytes=128),
        ).introspect(resolved_connection(), "public")

    assert caught.value.category == "catalog_text"
    function_query = next(
        (query, parameters)
        for query, parameters in factory.connections[0].executed
        if "schemii_catalog_functions" in query
    )
    assert function_query[1][:4] == (128, 128, 128, 128)


def test_console_monitor_has_independent_bounded_capacity_and_original_backend_filter():
    factory = FakeConnectFactory({"FROM pg_stat_activity": [{
        "state": "active", "wait_event_type": "Lock", "wait_event": "transactionid", "blockers": [42],
    }]})
    gateway = PsycopgPostgresGateway(connect_factory=factory,
        maximum_connections=1, maximum_connections_per_identity=1)
    target = resolved_connection()
    occupied = gateway._connect(target)
    observed_at = datetime.now(timezone.utc)
    try:
        activity = gateway.console_activity(target, 123, started_before=observed_at)
        assert activity["monitoringAvailable"] is True
        assert activity["blockerPids"] == [42]
        assert activity["statementTimeoutMs"] is None
        assert activity["configuredStatementTimeoutMs"] == 15000
        assert factory.parameters[-1]["connect_timeout"] == 2
        observer = factory.connections[-1]
        query, params = next(item for item in observer.executed if "pg_stat_activity" in item[0])
        assert "backend_start <= %s" in query
        assert "usename = current_user" in query
        assert params == (123, observed_at)
        assert observer.closed
        assert not occupied.closed
    finally:
        occupied.close()


def test_console_cancel_is_admitted_when_query_and_monitor_slots_are_occupied():
    factory = FakeConnectFactory({"pg_cancel_backend": [{"cancelled": True}]})
    gateway = PsycopgPostgresGateway(connect_factory=factory,
        maximum_connections=1, maximum_connections_per_identity=1)
    target = resolved_connection()
    query = gateway._connect(target)
    observer = gateway._connect(target, monitoring=True)
    try:
        assert gateway.cancel_console(target, 123)
        assert factory.connections[-1].closed
    finally:
        observer.close()
        query.close()
