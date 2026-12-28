"""Inspect and browse ordinary tables in the active, immutable DuckDB database."""

from __future__ import annotations

from collections.abc import Iterator
from typing import TYPE_CHECKING, Any

from schemii.common.backends import TargetIdentity
from schemii.common.backends.budgets import ReadBudget
from schemii.common.backends.files import (
    MAX_BYTES,
    MAX_COLUMNS,
    MAX_ROWS,
    MAX_VALUE,
    SnapshotReadError,
    size,
)
from schemii.common.backends.results import BrowseRequest, RowPage, TableAccess
from schemii.common.backends.schema import SchemaModel

from .schema import Catalog, Column, Constraint, Table, family, normalize
from .schema import CatalogCodec as CatalogCodec
from .schema import readable as readable

if TYPE_CHECKING:
    from duckdb import DuckDBPyConnection


def quote_identifier(name: str) -> str:
    if (
        type(name) is not str
        or not name
        or "\0" in name
        or len(name) > MAX_VALUE
        or len(name.encode()) > MAX_VALUE
    ):
        raise ValueError("Invalid DuckDB identifier")
    return '"' + name.replace('"', '""') + '"'


def _inspect(
    connection: DuckDBPyConnection, identity: TargetIdentity, budget: ReadBudget
) -> SchemaModel:
    remaining = MAX_BYTES

    def query(sql: str) -> Iterator[tuple[Any, ...]]:
        nonlocal remaining
        budget.check()
        connection.execute(sql + " LIMIT $1", (MAX_ROWS + 1,))
        count = 0
        while (row := connection.fetchone()) is not None:
            budget.check()
            count += 1
            if count > MAX_ROWS:
                raise SnapshotReadError("snapshot_limit")
            for value in row:
                # Only DuckDB's constraint metadata contains lists of identifiers.
                parts = value if isinstance(value, list) else (value,)
                for part in parts:
                    length = 1 if type(part) is bool else size(part)
                    remaining -= length
                    if length > MAX_VALUE or remaining < 0:
                        raise SnapshotReadError("snapshot_limit")
            yield row

    # duckdb_columns() can bind a view even when that view is filtered out.
    # Inspect definitions first. Storage has already excluded stored macros.
    if next(query("SELECT 1 FROM system.main.duckdb_views() WHERE NOT internal"), None):
        raise SnapshotReadError("snapshot_denied")

    definitions = {}
    columns: dict[str, list[Column]] = {}
    constraints: dict[str, list[Constraint]] = {}
    for namespace, name, count, sql in query(
        "SELECT schema_name, table_name, column_count, sql "
        "FROM system.main.duckdb_tables() "
        "WHERE database_name = current_database() AND NOT internal ORDER BY table_name"
    ):
        # DuckDB's column_default also contains virtual expressions. Only the
        # canonical CREATE text distinguishes those and non-binary collations.
        if (
            namespace != "main"
            or not sql
            or " GENERATED ALWAYS AS(" in sql
            or " COLLATE " in sql
            or name in definitions
        ):
            raise SnapshotReadError("snapshot_denied")
        if count > MAX_COLUMNS:
            raise SnapshotReadError("snapshot_limit")
        definitions[name] = (count, sql)
        columns[name] = []
        constraints[name] = []

    for table, name, ordinal, nullable, default, kind in query(
        "SELECT table_name, column_name, column_index, is_nullable, column_default, data_type "
        "FROM system.main.duckdb_columns() "
        "WHERE database_name = current_database() AND schema_name = 'main' AND NOT internal "
        "ORDER BY table_name, column_index"
    ):
        if family(kind) == "unknown":
            raise SnapshotReadError("snapshot_denied")
        columns[table].append(
            Column(
                name=name,
                ordinal=ordinal,
                nullable=nullable,
                data_type=kind,
                default_expression=default,
            )
        )

    for table, name, kind, source, parent, target, text in query(
        "SELECT table_name, constraint_name, constraint_type, constraint_column_names, "
        "referenced_table, referenced_column_names, constraint_text "
        "FROM system.main.duckdb_constraints() "
        "WHERE database_name = current_database() AND schema_name = 'main' "
        "AND constraint_type <> 'NOT NULL' ORDER BY table_name, constraint_index"
    ):
        constraints[table].append(
            Constraint(
                name=name,
                kind=kind,
                columns=tuple(source),
                referenced_table=parent,
                referenced_columns=tuple(target),
                definition=text,
            )
        )

    tables = []
    for name, (count, sql) in definitions.items():
        budget.check()
        if count != len(columns[name]):
            raise SnapshotReadError("snapshot_invalid")
        tables.append(
            Table(
                name=name,
                sql=sql,
                columns=tuple(columns[name]),
                constraints=tuple(constraints[name]),
            )
        )
    catalog = Catalog(
        version=1,
        namespace="main",
        identity=identity,
        objects=tuple(tables),
        warnings=(),
    )
    return normalize(catalog)


def inspect(
    connection: DuckDBPyConnection, identity: TargetIdentity, budget: ReadBudget
) -> SchemaModel:
    try:
        schema = _inspect(connection, identity, budget)
    except (KeyError, TypeError, ValueError):
        raise SnapshotReadError("snapshot_invalid") from None
    budget.check()
    return schema


def browse(
    connection: DuckDBPyConnection,
    schema: SchemaModel,
    request: BrowseRequest,
    budget: ReadBudget,
) -> RowPage:
    from .rows import fetch

    budget.check()
    if request.schema != schema:
        raise SnapshotReadError("snapshot_stale")
    if (
        type(request.limit) is not int
        or not 1 <= request.limit <= MAX_ROWS
        or type(request.offset) is not int
        or not 0 <= request.offset <= 2**31 - 1
        or type(request.table) is not str
    ):
        raise SnapshotReadError("snapshot_invalid")
    # Use only names from the live inspection, never SQL from saved evidence.
    table = next((t for t in schema.tables if t.name == request.table), None)
    if not table or not table.browsable or table.namespace != "main":
        raise SnapshotReadError("snapshot_denied")
    required = {c.name for c in table.columns if c.nullable is False}
    key = next(
        (
            k.columns
            for k in (table.primary_key, *table.unique_constraints)
            if k and k.validated and required.issuperset(k.columns)
        ),
        (),
    )
    order = ", ".join(quote_identifier(name) for name in key) if key else "ALL"
    connection.execute(
        f'SELECT * FROM "main".{quote_identifier(table.name)} '
        f"ORDER BY {order} LIMIT $1 OFFSET $2",
        (request.limit + 1, request.offset),
    )
    result = fetch(connection, budget, limit=request.limit)
    budget.check()
    return RowPage(TableAccess(table.name, bool(key)), result, result.truncated)
