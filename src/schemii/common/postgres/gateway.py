"""PostgreSQL queries within a single authorized operation."""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import AbstractContextManager, contextmanager
from datetime import datetime, timezone
import secrets
from typing import Any

from pydantic import TypeAdapter, ValidationError

from schemii.common.backends.adapter import ConnectionTest, Namespace
from schemii.common.backends.errors import (
    CatalogLimitError,
    CatalogValidationError,
    ConnectionError,
    ConnectionCapacityError,
    ConsoleCancelledError,
    DatabaseMismatchError,
    GatewayError,
    InvalidNamespaceError,
    NamespaceNotFoundError,
    QueryError,
    conversion_validation_message,
)
from schemii.common.connections.models import ResolvedPostgresConnection
from schemii.common.connections.operations import OperationScope

from .admission import Lease, PostgresRuntime
from .models import (
    CatalogText,
    PostgresIdentifier,
    PostgresCatalog,
    PostgresCheckConstraint,
    PostgresColumn,
    PostgresExclusionConstraint,
    PostgresForeignKeyRelationship,
    PostgresFunction,
    PostgresIndex,
    PostgresMaterializedView,
    PostgresNotNullConstraint,
    PostgresPrimaryKey,
    PostgresTable,
    PostgresTrigger,
    PostgresType,
    PostgresUniqueConstraint,
    PostgresView,
    build_postgres_catalog,
)
from .queries import (
    CATALOG_NAMESPACE_QUERY,
    COLUMNS_QUERY,
    CONNECTION_TEST_QUERY,
    CONSTRAINTS_QUERY,
    FUNCTIONS_QUERY,
    INDEXES_QUERY,
    METADATA_QUERY,
    NAMESPACES_QUERY,
    READABLE_COLUMNS_QUERY,
    TABLES_QUERY,
    TRIGGERS_QUERY,
    TYPES_QUERY,
    VIEWS_QUERY,
)


_IDENTIFIER = TypeAdapter(PostgresIdentifier)
_CATALOG_TEXT = TypeAdapter(CatalogText)
_SYSTEM = TypeAdapter(bool)
IDLE_TRANSACTION_TIMEOUT_MS = 30_000
# Bound the width of generated SELECT lists and catalog predicates.
_REVIEW_TABLE_BATCH_SIZE = 64


def quote_identifier(identifier: str) -> str:
    """Quote one PostgreSQL name part, preserving embedded dots and quotes."""
    return f'"{identifier.replace(chr(34), chr(34) * 2)}"'


def ddl_search_path(namespace: str) -> str:
    # Keep pg_catalog implicitly first, but put temp relations behind the target.
    return f"{quote_identifier(namespace)}, pg_temp"


def literal_namespace(namespace: str) -> bool:
    return (
        isinstance(namespace, str)
        and namespace not in {"", "$user", "pg_temp"}
        and "\x00" not in namespace
        and len(namespace.encode()) <= 63
    )


class ColumnConversionBatch(AbstractContextManager):
    """Lazily lease one target for a review, never sharing a transaction."""

    def __init__(self) -> None:
        self._target: ResolvedPostgresConnection | None = None
        self._database: Any = None

    def _acquire(self, target: ResolvedPostgresConnection, connect: Callable) -> Any:
        if self._database is None:
            self._database = connect(target)
            self._target = target
        elif target != self._target:
            raise ConnectionError()
        return self._database

    def __exit__(self, *exc: Any) -> None:
        PsycopgPostgresGateway._safe_close(self._database)
        self._database = self._target = None


class PsycopgPostgresGateway:
    """Execute under one scope, sharing only limits and admission across users."""

    def __init__(self, runtime: PostgresRuntime, scope: OperationScope) -> None:
        self._runtime = runtime
        self.scope = scope
        self.active: Lease | None = None
        config = runtime.config
        self._limits = config.postgres_catalog
        self._maximum_console_statements = config.console.maximum_statements_per_run
        self._console_page_memory_bytes = config.console_results.page_memory_bytes
        self._console_maximum_cell_bytes = config.console_results.maximum_cell_bytes
        self._catalog_statement_timeout_ms = config.postgres_timeouts.catalog_statement_seconds * 1000
        self._migration_statement_timeout_ms = config.postgres_timeouts.migration_statement_seconds * 1000
        self._lock_timeout_ms = config.postgres_timeouts.lock_wait_seconds * 1000
        self._console_idle_transaction_timeout_ms = config.console.transaction_idle_seconds * 1000

    def _connect(
        self, connection: ResolvedPostgresConnection, *, monitoring: bool = False,
        retained: bool = False,
    ) -> Lease:
        return self._runtime.connect(self, connection, monitoring=monitoring, retained=retained)

    def test_connection(
        self,
        connection: ResolvedPostgresConnection,
    ) -> ConnectionTest:
        database_connection: Any | None = None
        try:
            database_connection = self._connect(connection)
            self._begin_read_only(database_connection)
            row = self._one(self._execute_rows(database_connection, CONNECTION_TEST_QUERY))
            self._require_database(row, connection.database)
            return ConnectionTest(
                database=row["database"],
                server_version=_CATALOG_TEXT.validate_python(row["server_version"]),
            )
        except GatewayError:
            raise
        except (KeyError, TypeError, ValidationError):
            raise QueryError() from None
        finally:
            self._cleanup(database_connection)

    def list_namespaces(
        self,
        connection: ResolvedPostgresConnection,
    ) -> tuple[Namespace, ...]:
        """Return visible non-temporary schemas through a bounded read-only query."""

        database_connection: Any | None = None
        limit = self._limits.maximum_namespaces
        try:
            database_connection = self._connect(connection)
            self._begin_read_only(database_connection)
            metadata = self._one(self._execute_rows(database_connection, METADATA_QUERY))
            self._require_database(metadata, connection.database)
            rows = self._execute_rows(
                database_connection,
                NAMESPACES_QUERY,
                (limit + 1,),
            )
            if len(rows) > limit:
                raise CatalogLimitError("namespaces", limit, len(rows))
            return tuple(
                Namespace(
                    name=_IDENTIFIER.validate_python(row["namespace_name"]),
                    system=_SYSTEM.validate_python(row["is_system"], strict=True),
                )
                for row in rows
            )
        except GatewayError:
            raise
        except (KeyError, TypeError, ValidationError):
            raise QueryError() from None
        finally:
            self._cleanup(database_connection)

    def introspect(
        self,
        connection: ResolvedPostgresConnection,
        namespace: str,
    ) -> PostgresCatalog:
        with self._catalog_snapshot(connection, namespace) as (_, catalog):
            return catalog

    def introspect_readable(
        self,
        connection: ResolvedPostgresConnection,
        namespace: str,
    ) -> tuple[PostgresCatalog, set[tuple[str, str]]]:
        """Read the catalog and its SELECT grants under the same target identity."""
        with self._catalog_snapshot(connection, namespace) as (database_connection, catalog):
            limit = self._limits.maximum_columns
            rows = self._execute_rows(
                database_connection, READABLE_COLUMNS_QUERY, (catalog.namespace, limit + 1)
            )
            if len(rows) > limit:
                raise CatalogLimitError("columns", limit, len(rows))
            return catalog, {(row["relation_name"], row["column_name"]) for row in rows}

    @contextmanager
    def _catalog_snapshot(
        self,
        connection: ResolvedPostgresConnection,
        namespace: str,
    ) -> Iterator[tuple[Any, PostgresCatalog]]:
        namespace = self._validated_namespace(namespace)
        database_connection: Any | None = None
        try:
            database_connection = self._connect(connection)
            self._begin_read_only(database_connection, repeatable_read=True)
            catalog = self._introspect_connection(database_connection, connection, namespace)
            yield database_connection, catalog
        except GatewayError:
            raise
        except (KeyError, TypeError, ValueError, ValidationError):
            raise CatalogValidationError() from None
        finally:
            self._cleanup(database_connection)

    def table_emptiness(
        self,
        connection: ResolvedPostgresConnection,
        namespace: str,
        table_names: Sequence[str],
    ) -> dict[str, bool]:
        """Read exact table emptiness without copying or counting application rows."""

        namespace = self._validated_namespace(namespace)
        names = self._validated_table_names(table_names)
        database_connection: Any | None = None
        try:
            database_connection = self._connect(connection)
            self._begin_read_only(database_connection, repeatable_read=True)
            return self._table_emptiness_connection(
                database_connection,
                namespace,
                names,
                batch_size=_REVIEW_TABLE_BATCH_SIZE,
            )
        except GatewayError:
            raise
        except (KeyError, TypeError, ValueError):
            raise CatalogValidationError() from None
        finally:
            self._cleanup(database_connection)

    def table_column_rebuild_blockers(
        self,
        connection: ResolvedPostgresConnection,
        namespace: str,
        table_names: Sequence[str],
    ) -> dict[str, tuple[str, ...]]:
        """Inventory data and metadata risks for an in-place physical rebuild."""

        namespace = self._validated_namespace(namespace)
        names = self._validated_table_names(table_names)
        database_connection: Any | None = None
        try:
            database_connection = self._connect(connection)
            self._begin_read_only(database_connection, repeatable_read=True)
            return self._table_column_rebuild_blockers_connection(
                database_connection, namespace, names, batch_size=_REVIEW_TABLE_BATCH_SIZE
            )
        finally:
            self._cleanup(database_connection)

    def _table_column_rebuild_blockers_connection(
        self,
        database_connection: Any,
        namespace: str,
        names: Sequence[str],
        *,
        batch_size: int = 1,
    ) -> dict[str, tuple[str, ...]]:
        """Use the caller's transaction so execution checks the tables it locked."""
        try:
            result: dict[str, tuple[str, ...]] = {}
            for start in range(0, len(names), batch_size):
                batch = names[start:start + batch_size]
                placeholders = ", ".join(["%s"] * len(batch))
                rows = self._execute_rows(
                    database_connection,
                    f"""
                    /* schemii_column_rebuild_safety */
                    SELECT c.relname AS table_name,
                        EXISTS (
                            SELECT 1 FROM pg_attribute a
                            WHERE a.attrelid = c.oid AND a.attnum > 0
                              AND NOT a.attisdropped AND a.attacl IS NOT NULL
                        ) AS column_privileges,
                        EXISTS (
                            SELECT 1 FROM pg_description d
                            WHERE d.classoid = 'pg_class'::regclass
                              AND d.objoid = c.oid AND d.objsubid > 0
                        ) AS column_comments,
                        EXISTS (
                            SELECT 1 FROM pg_seclabel s
                            WHERE s.classoid = 'pg_class'::regclass
                              AND s.objoid = c.oid AND s.objsubid > 0
                        ) AS column_security_labels,
                        EXISTS (
                            SELECT 1
                            FROM pg_attribute a
                            JOIN pg_type t ON t.oid = a.atttypid
                            WHERE a.attrelid = c.oid AND a.attnum > 0
                              AND NOT a.attisdropped
                              AND (
                                  a.attstattarget <> -1
                                  OR a.attstorage <> t.typstorage
                                  OR a.attcompression::text <> ''
                              )
                        ) AS column_storage_settings,
                        EXISTS (
                            SELECT 1 FROM pg_catalog.pg_inherits i
                            WHERE i.inhparent = c.oid OR i.inhrelid = c.oid
                        ) AS table_inheritance,
                        c.relforcerowsecurity AS forced_row_security,
                        EXISTS (SELECT 1 FROM pg_policy p WHERE p.polrelid = c.oid) AS policies,
                        EXISTS (SELECT 1 FROM pg_statistic_ext e WHERE e.stxrelid = c.oid) AS extended_statistics,
                        EXISTS (SELECT 1 FROM pg_publication_rel p WHERE p.prrelid = c.oid) AS publications,
                        c.relreplident <> 'd' AS custom_replica_identity,
                        EXISTS (
                            SELECT 1
                            FROM pg_depend d
                            JOIN pg_rewrite r
                              ON r.oid = d.objid
                             AND d.classid = 'pg_rewrite'::regclass
                            JOIN pg_class dependent ON dependent.oid = r.ev_class
                            WHERE d.refclassid = 'pg_class'::regclass
                              AND d.refobjid = c.oid
                              AND dependent.oid <> c.oid
                        ) AS dependent_views,
                        EXISTS (
                            SELECT 1 FROM pg_rewrite r
                            WHERE r.ev_class = c.oid AND r.rulename <> '_RETURN'
                        ) AS custom_rules,
                        EXISTS (
                            SELECT 1
                            FROM pg_attribute a
                            JOIN pg_sequence identity_sequence
                              ON identity_sequence.seqrelid = pg_get_serial_sequence(
                                  format('%%I.%%I', n.nspname, c.relname), a.attname
                              )::regclass
                            WHERE a.attrelid = c.oid
                              AND a.attnum > 0
                              AND NOT a.attisdropped
                              AND a.attidentity <> ''
                              AND (
                                  identity_sequence.seqstart <> 1
                                  OR identity_sequence.seqincrement <> 1
                                  OR identity_sequence.seqmin <> 1
                                  OR identity_sequence.seqcache <> 1
                                  OR identity_sequence.seqcycle
                                  OR identity_sequence.seqmax <> CASE identity_sequence.seqtypid
                                      WHEN 'int2'::regtype THEN 32767
                                      WHEN 'int4'::regtype THEN 2147483647
                                      ELSE 9223372036854775807
                                  END
                              )
                        ) AS custom_identity_sequence,
                        EXISTS (
                            SELECT 1
                            FROM pg_attribute a
                            JOIN pg_class sequence_class
                              ON sequence_class.oid = pg_get_serial_sequence(
                                  format('%%I.%%I', n.nspname, c.relname), a.attname
                              )::regclass
                            WHERE a.attrelid = c.oid
                              AND a.attnum > 0
                              AND NOT a.attisdropped
                              AND a.attidentity <> ''
                              AND (
                                  sequence_class.relacl IS NOT NULL
                                  OR EXISTS (
                                      SELECT 1 FROM pg_description d
                                      WHERE d.classoid = 'pg_class'::regclass
                                        AND d.objoid = sequence_class.oid
                                  )
                              )
                        ) AS identity_sequence_metadata
                    FROM pg_class c
                    JOIN pg_namespace n ON n.oid = c.relnamespace
                    WHERE n.nspname = %s AND c.relname IN ({placeholders}) AND c.relkind = 'r'
                    """,
                    (namespace, *batch),
                )
                by_name = {row["table_name"]: row for row in rows}
                if len(rows) != len(batch) or by_name.keys() != set(batch):
                    raise CatalogValidationError()
                fields = {
                    "column_privileges": "Column-specific privileges would be lost.",
                    "column_comments": "Column comments would be lost.",
                    "column_security_labels": "Column security labels would be lost.",
                    "column_storage_settings": "Custom column statistics or storage settings would be lost.",
                    "table_inheritance": "Physical reordering cannot preserve table inheritance and child-specific values.",
                    "forced_row_security": "Forced row-level security can hide rows during a rebuild.",
                    "policies": "Row-security policies may depend on physical columns.",
                    "extended_statistics": "Extended statistics depend on physical columns.",
                    "publications": "Publication column lists or row filters may depend on physical columns.",
                    "custom_replica_identity": "The table uses a custom replica identity.",
                    "dependent_views": "A database view or materialized view depends on the table.",
                    "custom_rules": "A custom PostgreSQL rule depends on the table.",
                    "custom_identity_sequence": "A custom identity sequence configuration would be lost.",
                    "identity_sequence_metadata": "Identity-sequence privileges or comments would be lost.",
                }
                for table_name in batch:
                    row = by_name[table_name]
                    if any(type(row.get(key)) is not bool for key in fields):
                        raise CatalogValidationError()
                    result[table_name] = tuple(
                        message for key, message in fields.items() if row[key]
                    )
            return result
        except (KeyError, TypeError, ValueError):
            raise CatalogValidationError() from None

    def console_activity(self, connection: ResolvedPostgresConnection, backend_pid: int, *, started_before: datetime) -> dict:
        """Use a small independent admission pool so saturated query slots remain observable."""
        database_connection = None
        try:
            database_connection = self._connect(connection, monitoring=True)
            self._begin_read_only(database_connection)
            self._set_timeout_ceiling(database_connection, "statement_timeout", 1000)
            rows = self._execute_rows(database_connection,
                "SELECT state, wait_event_type, wait_event "
                "FROM pg_stat_activity WHERE pid = %s AND datname = current_database() "
                "AND usename = current_user AND application_name = 'schemii' AND backend_start <= %s",
                (backend_pid, started_before))
            row = rows[0] if rows else {}
            visible = bool(row.get("state"))
            return {
                "databaseState": row.get("state"),
                "waitEventType": row.get("wait_event_type"),
                "waitEvent": row.get("wait_event"),
                "blockerPids": [],
                "monitoringAvailable": visible,
                "monitoringMessage": None if visible else "Database session ended or activity visibility is restricted.",
                "statementTimeoutMs": None,
                "lockTimeoutMs": None,
                "configuredStatementTimeoutMs": self._catalog_statement_timeout_ms,
                "configuredLockTimeoutMs": self._lock_timeout_ms,
            }
        finally:
            self._cleanup(database_connection)

    def validate_column_conversion(
        self, connection: ResolvedPostgresConnection, query: str,
        *, batch: ColumnConversionBatch | None = None,
    ) -> str | None:
        """Evaluate a server-compiled scalar check without returning row data."""
        database_connection = batch._acquire(connection, self._connect) if batch else None
        try:
            if database_connection is None:
                database_connection = self._connect(connection)
                self._begin_read_only(database_connection)
                self._execute_statement(database_connection, "SET LOCAL row_security = off")
                self._execute_statement(database_connection, "SET LOCAL extra_float_digits = 3")
            else:
                self._begin_read_only(database_connection, conversion=True)
            database_connection.check_access()
            try:
                with database_connection.cursor() as cursor:
                    cursor.execute(query)
                    row = cursor.fetchone()
            except (ConnectionCapacityError, ConsoleCancelledError):
                raise
            except Exception as error:
                return conversion_validation_message(getattr(error, "sqlstate", None))
            if not isinstance(row, Mapping):
                return conversion_validation_message(None)
            if row.get("invalid") is True:
                return conversion_validation_message("SC001")
            if row.get("invalid") is False or (type(row.get("count")) is int and row["count"] >= 0):
                return None
            return conversion_validation_message(None)
        except (ConnectionCapacityError, ConsoleCancelledError):
            raise
        except GatewayError as error:
            return conversion_validation_message(getattr(error, "sqlstate", None))
        finally:
            if batch is None:
                self._cleanup(database_connection)
            else:
                # Even a rejected cast must release locks and leave a fresh
                # transaction for the next check. Never reuse a failed rollback.
                try:
                    database_connection.rollback()
                except Exception:
                    raise QueryError() from None

    @staticmethod
    def _execute_statement(database_connection: Any, query: str) -> None:
        database_connection.check_access()
        cursor: Any | None = None
        try:
            cursor = database_connection.cursor()
            cursor.execute(query)
        except Exception as error:
            database_connection.check_access()
            raise QueryError(sqlstate=getattr(error, "sqlstate", None)) from None
        finally:
            PsycopgPostgresGateway._safe_close(cursor)

    @classmethod
    def _set_timeout_ceiling(
        cls,
        database_connection: Any,
        setting: str,
        configured_milliseconds: int,
    ) -> None:
        """Apply an application ceiling without weakening a stricter role setting."""
        cls._execute_statement(
            database_connection,
            "SELECT " + cls._timeout_ceiling_sql(setting, configured_milliseconds),
        )

    @staticmethod
    def _timeout_ceiling_sql(setting: str, configured_milliseconds: int) -> str:
        if setting not in {
            "statement_timeout",
            "lock_timeout",
            "idle_in_transaction_session_timeout",
        }:
            raise ValueError("unsupported PostgreSQL timeout setting")
        value = f"{configured_milliseconds}ms"
        return (
            f"set_config('{setting}', CASE "
            f"WHEN current_setting('{setting}')::interval = interval '0' "
            f"OR current_setting('{setting}')::interval > interval '{value}' "
            f"THEN '{value}' ELSE current_setting('{setting}') END, true)"
        )

    def _begin_read_only(
        self,
        database_connection: Any,
        *,
        repeatable_read: bool = False,
        idle_timeout_ms: int = IDLE_TRANSACTION_TIMEOUT_MS,
        conversion: bool = False,
    ) -> None:
        isolation = " ISOLATION LEVEL REPEATABLE READ" if repeatable_read else ""
        self._execute_statement(
            database_connection,
            f"BEGIN TRANSACTION{isolation}, READ ONLY" if isolation else "BEGIN TRANSACTION READ ONLY",
        )
        limits = (
            ("statement_timeout", self._catalog_statement_timeout_ms),
            ("lock_timeout", self._lock_timeout_ms),
            ("idle_in_transaction_session_timeout", idle_timeout_ms),
        )
        if conversion:
            settings = [self._timeout_ceiling_sql(*limit) for limit in limits]
            settings.extend((
                "set_config('row_security', 'off', true)",
                "set_config('extra_float_digits', '3', true)",
            ))
            self._execute_statement(database_connection, "SELECT " + ", ".join(settings))
        else:
            for limit in limits:
                self._set_timeout_ceiling(database_connection, *limit)

    def _begin_console_write(self, database_connection: Any) -> None:
        """Begin a human-controlled transaction using PostgreSQL's normal isolation."""

        self._execute_statement(database_connection, "BEGIN TRANSACTION")
        self._set_timeout_ceiling(
            database_connection, "statement_timeout", self._catalog_statement_timeout_ms
        )
        self._set_timeout_ceiling(
            database_connection, "lock_timeout", self._lock_timeout_ms
        )
        self._set_timeout_ceiling(
            database_connection,
            "idle_in_transaction_session_timeout",
            self._console_idle_transaction_timeout_ms,
        )

    @classmethod
    def _set_console_namespace(cls, database_connection: Any, namespace: str) -> None:
        cls._execute_statement(
            database_connection,
            f"SET LOCAL search_path TO {quote_identifier(namespace)}, pg_catalog",
        )

    def _introspect_connection(
        self,
        database_connection: Any,
        connection: ResolvedPostgresConnection,
        namespace: str,
    ) -> PostgresCatalog:
        """Inspect using the caller's transaction snapshot and locks."""

        metadata = self._one(self._execute_rows(database_connection, METADATA_QUERY))
        self._require_database(metadata, connection.database)
        namespace_row = self._one(
            self._execute_rows(
                database_connection,
                CATALOG_NAMESPACE_QUERY,
                (ddl_search_path(namespace), namespace),
            )
        )
        if namespace_row.get("namespace_exists") is not True:
            if namespace_row.get("namespace_exists") is False:
                raise NamespaceNotFoundError()
            raise CatalogValidationError()

        text_budget = [0]
        groups = [
            self._bounded_rows(
                database_connection, "types", TYPES_QUERY, namespace,
                self._limits.maximum_types, text_budget, ("definition",),
            ),
            self._bounded_rows(
                database_connection, "tables", TABLES_QUERY, namespace,
                self._limits.maximum_tables, text_budget, ("partition_key",),
            ),
            self._bounded_rows(
                database_connection, "columns", COLUMNS_QUERY, namespace,
                self._limits.maximum_columns, text_budget, ("default_expression",),
            ),
            self._bounded_rows(
                database_connection, "constraints", CONSTRAINTS_QUERY, namespace,
                self._limits.maximum_constraints, text_budget, ("definition",),
            ),
            self._bounded_rows(
                database_connection, "indexes", INDEXES_QUERY, namespace,
                self._limits.maximum_indexes, text_budget, ("definition", "predicate"),
            ),
            self._bounded_rows(
                database_connection, "triggers", TRIGGERS_QUERY, namespace,
                self._limits.maximum_triggers, text_budget, ("definition",),
            ),
            self._bounded_rows(
                database_connection, "functions", FUNCTIONS_QUERY, namespace,
                self._limits.maximum_functions, text_budget,
                ("identity_arguments", "arguments", "return_type", "definition"),
            ),
            self._bounded_rows(
                database_connection, "views", VIEWS_QUERY, namespace,
                self._limits.maximum_views, text_budget, ("query_definition",),
            ),
        ]
        if sum(len(rows) for rows in groups) > self._limits.maximum_total_objects:
            raise CatalogLimitError(
                "total_objects",
                self._limits.maximum_total_objects,
                sum(len(rows) for rows in groups),
            )
        return self._build_catalog(
            namespace=namespace,
            metadata=metadata,
            catalog_overlaps=tuple(namespace_row["catalog_overlaps"]),
            type_rows=groups[0],
            table_rows=groups[1],
            column_rows=groups[2],
            constraint_rows=groups[3],
            index_rows=groups[4],
            trigger_rows=groups[5],
            function_rows=groups[6],
            view_rows=groups[7],
        )

    @staticmethod
    def _execute_rows(
        database_connection: Any,
        query: str,
        parameters: tuple[Any, ...] = (),
        *,
        maximum: int | None = None,
        row_consumer: Callable[[dict[str, Any]], None] | None = None,
    ) -> list[dict[str, Any]]:
        database_connection.check_access()
        cursor: Any | None = None
        try:
            cursor = (
                database_connection.cursor(name=f"schemii_catalog_{secrets.token_hex(8)}")
                if maximum is not None
                else database_connection.cursor()
            )
            cursor.execute(query, parameters)
            rows: list[dict[str, Any]] = []
            if maximum is not None and hasattr(cursor, "fetchmany"):
                while len(rows) <= maximum:
                    raw_rows = cursor.fetchmany(min(32, maximum + 1 - len(rows)))
                    if not isinstance(raw_rows, Sequence):
                        raise TypeError
                    if not raw_rows:
                        break
                    for row in raw_rows:
                        if not isinstance(row, Mapping):
                            raise TypeError
                        converted = dict(row)
                        if row_consumer is not None:
                            row_consumer(converted)
                        rows.append(converted)
            else:
                raw_rows = cursor.fetchall()
                if not isinstance(raw_rows, Sequence):
                    raise TypeError
                for row in raw_rows:
                    if not isinstance(row, Mapping):
                        raise TypeError
                    converted = dict(row)
                    if row_consumer is not None:
                        row_consumer(converted)
                    rows.append(converted)
            return rows
        except GatewayError:
            raise
        except Exception:
            database_connection.check_access()
            raise QueryError() from None
        finally:
            PsycopgPostgresGateway._safe_close(cursor)

    @staticmethod
    def _one(rows: list[dict[str, Any]]) -> dict[str, Any]:
        if len(rows) != 1:
            raise QueryError()
        return rows[0]

    @staticmethod
    def _require_database(row: Mapping[str, Any], expected_database: str) -> None:
        database = row.get("database")
        if not isinstance(database, str):
            raise QueryError()
        if database != expected_database:
            raise DatabaseMismatchError()

    @staticmethod
    def _validated_namespace(namespace: str) -> str:
        if not literal_namespace(namespace):
            raise InvalidNamespaceError()
        return namespace

    @classmethod
    def _validated_table_names(cls, table_names: Sequence[str]) -> tuple[str, ...]:
        names = tuple(sorted(set(table_names)))
        for name in names:
            if (
                not isinstance(name, str)
                or not name
                or "\x00" in name
                or len(name.encode("utf-8")) > 63
            ):
                raise CatalogValidationError()
        return names

    @staticmethod
    def _qualified(namespace: str, table_name: str) -> str:
        return f"{quote_identifier(namespace)}.{quote_identifier(table_name)}"

    @classmethod
    def _table_emptiness_connection(
        cls,
        database_connection: Any,
        namespace: str,
        table_names: Sequence[str],
        *,
        batch_size: int = 1,
    ) -> dict[str, bool]:
        result: dict[str, bool] = {}
        for start in range(0, len(table_names), batch_size):
            batch = table_names[start:start + batch_size]
            probes = []
            aliases = ["is_empty"] if len(batch) == 1 else [f"empty_{i}" for i in range(len(batch))]
            for name, alias in zip(batch, aliases):
                # _execute_rows passes a parameter tuple, so psycopg also
                # interprets percent signs inside quoted identifiers.
                table = cls._qualified(namespace, name).replace("%", "%%")
                probes.append(f"NOT EXISTS (SELECT 1 FROM {table} LIMIT 1) AS {alias}")
            row = cls._one(cls._execute_rows(
                database_connection,
                "/* schemii_table_emptiness */ SELECT " + ", ".join(probes),
            ))
            for name, alias in zip(batch, aliases):
                value = row.get(alias)
                if type(value) is not bool:
                    raise CatalogValidationError()
                result[name] = value
        return result

    def _bounded_rows(
        self,
        database_connection: Any,
        category: str,
        query: str,
        namespace: str,
        limit: int,
        text_budget: list[int],
        bounded_text_fields: tuple[str, ...],
    ) -> list[dict[str, Any]]:
        def consume(row: dict[str, Any]) -> None:
            for field_name in bounded_text_fields:
                byte_count = row.pop(f"{field_name}_bytes", None)
                if byte_count is None:
                    if row.get(field_name) is not None:
                        raise CatalogValidationError()
                    continue
                if type(byte_count) is not int or byte_count < 0:
                    raise CatalogValidationError()
                if byte_count > self._limits.maximum_definition_bytes:
                    raise CatalogLimitError(
                        "catalog_text",
                        self._limits.maximum_definition_bytes,
                        byte_count,
                    )
            self._consume_text((row,), text_budget)

        rows = self._execute_rows(
            database_connection,
            query,
            (
                *(self._limits.maximum_definition_bytes for _ in bounded_text_fields),
                namespace,
                limit + 1,
            ),
            maximum=limit,
            row_consumer=consume,
        )
        if len(rows) > limit:
            raise CatalogLimitError(category, limit, len(rows))
        return rows

    def _consume_text(
        self,
        rows: Sequence[Mapping[str, Any]],
        text_budget: list[int],
    ) -> None:
        def text_bytes(value: Any) -> int:
            if isinstance(value, str):
                encoded = len(value.encode("utf-8"))
                if encoded > self._limits.maximum_definition_bytes:
                    raise CatalogLimitError(
                        "catalog_text",
                        self._limits.maximum_definition_bytes,
                        encoded,
                    )
                return encoded
            if isinstance(value, Mapping):
                return sum(text_bytes(item) for item in value.values())
            if isinstance(value, Sequence) and not isinstance(value, (bytes, bytearray)):
                return sum(text_bytes(item) for item in value)
            return 0

        for row in rows:
            text_budget[0] += text_bytes(row)
            if text_budget[0] > self._limits.maximum_total_text_bytes:
                raise CatalogLimitError(
                    "catalog_text_total",
                    self._limits.maximum_total_text_bytes,
                    text_budget[0],
                )

    def _build_catalog(
        self,
        *,
        namespace: str,
        metadata: Mapping[str, Any],
        catalog_overlaps: tuple[str, ...],
        type_rows: list[dict[str, Any]],
        table_rows: list[dict[str, Any]],
        column_rows: list[dict[str, Any]],
        constraint_rows: list[dict[str, Any]],
        index_rows: list[dict[str, Any]],
        trigger_rows: list[dict[str, Any]],
        function_rows: list[dict[str, Any]],
        view_rows: list[dict[str, Any]],
    ) -> PostgresCatalog:
        types = tuple(
            PostgresType(
                namespace=namespace,
                name=row["type_name"],
                kind=row["type_kind"],
                definition=row["definition"],
            )
            for row in sorted(
                type_rows,
                key=lambda item: (item["type_name"], item["type_kind"]),
            )
        )

        relation_columns: dict[tuple[str, str], list[PostgresColumn]] = {}
        for row in sorted(
            column_rows,
            key=lambda item: (
                item["relation_kind"],
                item["relation_name"],
                item["ordinal"],
            ),
        ):
            key = (row["relation_kind"], row["relation_name"])
            relation_columns.setdefault(key, []).append(
                PostgresColumn(
                    name=row["column_name"],
                    ordinal=row["ordinal"],
                    data_type=row["data_type"],
                    nullable=row["nullable"],
                    default_expression=row.get("default_expression"),
                    identity=self._identity_kind(row.get("identity_kind")),
                    generated=self._generated_kind(row.get("generated_kind")),
                    collation_schema=row.get("collation_schema"),
                    collation_name=row.get("collation_name"),
                )
            )

        primary_keys: dict[str, PostgresPrimaryKey] = {}
        unique_constraints: dict[str, list[PostgresUniqueConstraint]] = {}
        checks: dict[str, list[PostgresCheckConstraint]] = {}
        not_null_constraints: dict[str, list[PostgresNotNullConstraint]] = {}
        exclusion_constraints: dict[str, list[PostgresExclusionConstraint]] = {}
        relationships: list[PostgresForeignKeyRelationship] = []
        for row in sorted(
            constraint_rows,
            key=lambda item: (
                item["table_name"],
                item["constraint_type"],
                item["constraint_name"],
            ),
        ):
            table_name = row["table_name"]
            columns = tuple(row.get("columns") or ())
            common = {
                "name": row["constraint_name"],
                "table": table_name,
                "columns": columns,
                "definition": row["definition"],
                "validated": row["validated"],
            }
            kind = row["constraint_type"]
            if kind == "p":
                if table_name in primary_keys:
                    raise CatalogValidationError()
                primary_keys[table_name] = PostgresPrimaryKey(
                    **common,
                    deferrable=row["deferrable"],
                    initially_deferred=row["initially_deferred"],
                )
            elif kind == "u":
                unique_constraints.setdefault(table_name, []).append(
                    PostgresUniqueConstraint(
                        **common,
                        deferrable=row["deferrable"],
                        initially_deferred=row["initially_deferred"],
                    )
                )
            elif kind == "c":
                checks.setdefault(table_name, []).append(
                    PostgresCheckConstraint(**common)
                )
            elif kind == "f":
                relationships.append(
                    PostgresForeignKeyRelationship(
                        name=row["constraint_name"],
                        source_namespace=namespace,
                        source_table=table_name,
                        source_columns=columns,
                        target_namespace=row["target_namespace"],
                        target_table=row["target_table"],
                        target_columns=tuple(row.get("target_columns") or ()),
                        definition=row["definition"],
                        on_update=self._foreign_key_action(row["update_action"]),
                        on_delete=self._foreign_key_action(row["delete_action"]),
                        match_type=self._foreign_key_match(row["match_type"]),
                        validated=row["validated"],
                        deferrable=row["deferrable"],
                        initially_deferred=row["initially_deferred"],
                    )
                )
            elif kind == "n":
                not_null_constraints.setdefault(table_name, []).append(
                    PostgresNotNullConstraint(**common)
                )
            elif kind == "x":
                exclusion_constraints.setdefault(table_name, []).append(
                    PostgresExclusionConstraint(
                        **common,
                        deferrable=row["deferrable"],
                        initially_deferred=row["initially_deferred"],
                    )
                )
            else:
                raise CatalogValidationError()

        indexes: dict[str, list[PostgresIndex]] = {}
        for row in sorted(index_rows, key=lambda item: (item["table_name"], item["index_name"])):
            table_name = row["table_name"]
            indexes.setdefault(table_name, []).append(
                PostgresIndex(
                    name=row["index_name"],
                    table=table_name,
                    definition=row["definition"],
                    method=row["method"],
                    unique=row["is_unique"],
                    valid=row["is_valid"],
                    predicate=row.get("predicate"),
                )
            )

        triggers: dict[str, list[PostgresTrigger]] = {}
        for row in sorted(trigger_rows, key=lambda item: (item["table_name"], item["trigger_name"])):
            table_name = row["table_name"]
            triggers.setdefault(table_name, []).append(
                PostgresTrigger(
                    name=row["trigger_name"],
                    table=table_name,
                    definition=row["definition"],
                    enabled=self._trigger_enabled(row["enabled"]),
                )
            )

        table_names = {row["table_name"] for row in table_rows}
        referenced_tables = (
            set(primary_keys)
            | set(unique_constraints)
            | set(checks)
            | set(not_null_constraints)
            | set(exclusion_constraints)
            | set(indexes)
            | {relationship.source_table for relationship in relationships}
        )
        if not referenced_tables.issubset(table_names):
            raise CatalogValidationError()

        tables = tuple(
            PostgresTable(
                namespace=namespace,
                name=row["table_name"],
                kind=self._table_kind(row["relation_kind"]),
                is_partition=row["is_partition"],
                partition_key=row.get("partition_key"),
                columns=tuple(relation_columns.pop((row["relation_kind"], row["table_name"]), ())),
                primary_key=primary_keys.get(row["table_name"]),
                unique_constraints=tuple(unique_constraints.get(row["table_name"], ())),
                checks=tuple(checks.get(row["table_name"], ())),
                not_null_constraints=tuple(
                    not_null_constraints.get(row["table_name"], ())
                ),
                exclusion_constraints=tuple(
                    exclusion_constraints.get(row["table_name"], ())
                ),
                indexes=tuple(indexes.get(row["table_name"], ())),
                triggers=tuple(triggers.pop(row["table_name"], ())),
            )
            for row in sorted(table_rows, key=lambda item: (item["table_name"], item["relation_kind"]))
        )

        views: list[PostgresView] = []
        materialized_views: list[PostgresMaterializedView] = []
        for row in sorted(view_rows, key=lambda item: (item["view_name"], item["relation_kind"])):
            relation_kind = row["relation_kind"]
            columns = tuple(
                relation_columns.pop((relation_kind, row["view_name"]), ())
            )
            if relation_kind == "v":
                views.append(
                    PostgresView(
                        namespace=namespace,
                        name=row["view_name"],
                        columns=columns,
                        triggers=tuple(triggers.pop(row["view_name"], ())),
                        query_definition=row["query_definition"],
                    )
                )
            elif relation_kind == "m":
                materialized_views.append(
                    PostgresMaterializedView(
                        namespace=namespace,
                        name=row["view_name"],
                        columns=columns,
                        query_definition=row["query_definition"],
                        populated=row["populated"],
                    )
                )
            else:
                raise CatalogValidationError()
        if relation_columns or triggers:
            raise CatalogValidationError()

        functions = tuple(
            PostgresFunction(
                namespace=namespace,
                name=row["function_name"],
                kind=self._function_kind(row["function_kind"]),
                identity_arguments=row["identity_arguments"],
                arguments=row["arguments"],
                return_type=row.get("return_type"),
                language=row["language"],
                definition=row["definition"],
            )
            for row in sorted(
                function_rows,
                key=lambda item: (
                    item["function_name"],
                    item["identity_arguments"],
                    item["function_kind"],
                ),
            )
        )

        return build_postgres_catalog(
            database=metadata["database"],
            namespace=namespace,
            server_version=metadata["server_version"],
            server_version_num=metadata["server_version_num"],
            server_timezone=metadata["server_timezone"],
            catalog_overlaps=catalog_overlaps,
            types=types,
            tables=tables,
            relationships=tuple(sorted(relationships, key=lambda r: (r.source_table, r.name))),
            functions=functions,
            views=tuple(views),
            materialized_views=tuple(materialized_views),
            captured_at=datetime.now(timezone.utc),
        )

    @staticmethod
    def _identity_kind(value: Any) -> str | None:
        mapping = {"": None, None: None, "a": "always", "d": "by_default"}
        if value not in mapping:
            raise CatalogValidationError()
        return mapping[value]

    @staticmethod
    def _generated_kind(value: Any) -> str | None:
        mapping = {"": None, None: None, "s": "stored", "v": "virtual"}
        if value not in mapping:
            raise CatalogValidationError()
        return mapping[value]

    @staticmethod
    def _table_kind(value: Any) -> str:
        mapping = {"r": "table", "p": "partitioned_table"}
        if value not in mapping:
            raise CatalogValidationError()
        return mapping[value]

    @staticmethod
    def _function_kind(value: Any) -> str:
        mapping = {"f": "function", "p": "procedure"}
        if value not in mapping:
            raise CatalogValidationError()
        return mapping[value]

    @staticmethod
    def _foreign_key_action(value: Any) -> str:
        mapping = {
            "a": "NO ACTION",
            "r": "RESTRICT",
            "c": "CASCADE",
            "n": "SET NULL",
            "d": "SET DEFAULT",
        }
        if value not in mapping:
            raise CatalogValidationError()
        return mapping[value]

    @staticmethod
    def _foreign_key_match(value: Any) -> str:
        mapping = {"f": "FULL", "p": "PARTIAL", "s": "SIMPLE"}
        if value not in mapping:
            raise CatalogValidationError()
        return mapping[value]

    @staticmethod
    def _trigger_enabled(value: Any) -> str:
        mapping = {"O": "origin", "D": "disabled", "R": "replica", "A": "always"}
        if value not in mapping:
            raise CatalogValidationError()
        return mapping[value]

    @staticmethod
    def _safe_close(resource: Any | None) -> None:
        if resource is None:
            return
        try:
            resource.close()
        except Exception:
            pass

    @classmethod
    def _cleanup(cls, database_connection: Any | None) -> None:
        if database_connection is None:
            return
        try:
            database_connection.rollback()
        except Exception:
            pass
        cls._safe_close(database_connection)
