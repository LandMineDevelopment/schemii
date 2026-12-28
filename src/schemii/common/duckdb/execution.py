"""A single interruptible, read-only transaction per public operation."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from threading import Timer
from time import monotonic
from typing import TYPE_CHECKING

from schemii.common.backends import TargetOperation as Op
from schemii.common.backends.budgets import ReadBudget
from schemii.common.backends.console import MAX_CONSOLE_STATEMENTS
from schemii.common.backends.files import QUERY_SECONDS, SnapshotReadError
from schemii.common.backends.results import QueryResult, Statement
from schemii.common.connections.operations import OperationScope, TargetChangedError
from schemii.common.connections.policy import ConnectionTargetForbiddenError
from schemii.common.query_executions.activity import statement_progress

from . import catalog
from .dialect import DuckDBDialect, validate_statement
from .rows import Allowance, fetch

if TYPE_CHECKING:
    from duckdb import DuckDBPyConnection


@contextmanager
def transaction(
    connection: DuckDBPyConnection, budget: ReadBudget
) -> Iterator[ReadBudget]:
    import duckdb

    query = ReadBudget.start(
        min(budget.deadline, monotonic() + QUERY_SECONDS), budget.cancel
    )
    with query.cancel.attach(connection.interrupt):
        timeout = Timer(query.deadline - monotonic(), connection.interrupt)
        timeout.start()
        try:
            query.check()
            connection.execute("BEGIN TRANSACTION")
            yield query
            query.check()
            # On failure the enclosing file lease closes this connection,
            # discarding its transaction without executing more SQL.
            connection.execute("ROLLBACK")
            query.check()
        except (duckdb.OutOfMemoryException, MemoryError):
            query.check()
            raise SnapshotReadError("snapshot_limit") from None
        except duckdb.Error:
            query.check()
            raise SnapshotReadError("snapshot_denied") from None
        finally:
            # Neither the deadline nor a concurrent cancel may outlive the handle.
            timeout.cancel()
            timeout.join()


def validate(statements: tuple[Statement, ...], operation: Op) -> None:
    if (
        type(statements) is not tuple
        or not 1 <= len(statements) <= MAX_CONSOLE_STATEMENTS
        or operation in (Op.CONSOLE_READ, Op.REPORT_EXPORT)
        and len(statements) != 1
    ):
        raise SnapshotReadError("snapshot_denied")
    generated = operation is not Op.CONSOLE_READ
    for item in statements:
        if type(item) is not Statement:
            raise SnapshotReadError("snapshot_denied")
        if item.purpose != ("analytics" if generated else "user") or (
            generated
            and (
                item.engine != DuckDBDialect.engine
                or type(item.dialect_version) is not int
                or item.dialect_version != DuckDBDialect.version
                or not item.catalog_fingerprint
            )
        ):
            raise ConnectionTargetForbiddenError(
                "The query does not match the authorized read.",
                code="target_operation_forbidden",
            )


def execute(
    connection: DuckDBPyConnection,
    scope: OperationScope,
    statements: tuple[Statement, ...],
    budget: ReadBudget,
    allowance: Allowance,
) -> tuple[QueryResult, ...]:
    from duckdb import StatementType

    # Inspect on the pinned connection. Allow a table only when every column
    # is readable, including through stars and expressions.
    schema = catalog.inspect(connection, scope.binding.identity, budget)
    allowed = catalog.readable(schema).allowed_columns
    tables = frozenset(
        table.name
        for table in schema.tables
        if table.columns
        and all((table.name, col.name) in allowed for col in table.columns)
    )
    for item in statements:
        budget.check()
        if (
            item.purpose == "analytics"
            and item.catalog_fingerprint != schema.fingerprint
        ):
            raise TargetChangedError()
        validate_statement(item, allowed_tables=tables)
        # Require the native parser to agree about the statement boundary and
        # command before dispatching any part of the batch.
        parsed = connection.extract_statements(item.sql)
        if len(parsed) != 1 or parsed[0].type != StatementType.SELECT:
            raise SnapshotReadError("snapshot_denied")

    results = []
    for index, item in enumerate(statements):
        budget.check()
        statement_progress(index)
        scope.recheck()
        budget.check()
        connection.execute(item.sql, item.parameters)
        result = fetch(connection, budget, index=index, allowance=allowance)
        if result.truncated and not allowance.preview:
            raise SnapshotReadError("snapshot_limit")
        results.append(result)
        statement_progress(index, True)
    return tuple(results)
