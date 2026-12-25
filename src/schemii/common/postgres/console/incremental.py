"""Single-row libpq execution for SELECT and command/RETURNING results.

Cursor.stream() cannot supply command-only or empty-result receipts. This small
driver boundary retains their final PGresult metadata without buffering rows.
"""

from collections.abc import Callable, Iterator
from contextlib import contextmanager
import json
from typing import Any

from psycopg import Error, generators, pq
from psycopg.adapt import PyFormat, Transformer
from psycopg.errors import error_from_result

from schemii.common.backends.console import ConsoleResultColumn
from schemii.common.backends.errors import ConsoleLimitError, ConsoleQueryError
from schemii.common.backends.results import QueryResult, Statement
from schemii.common.query_executions.activity import statement_progress
from schemii.common.query_executions.cancellation import check_query_authority

from .execution import ConsoleValueLimitError, json_console_value


def execute_incremental(
    connection: Any,
    statement: Statement,
    check: Callable[[], None],
    consume: Callable[[tuple[Any, ...]], None],
) -> tuple[tuple[tuple[str, int], ...], str]:
    """Dispatch exactly once, adapt one row, and restore protocol on all exits.

    This is the same single-row mechanism as Psycopg Cursor.stream, including its
    transaction scheduler. Keep its Psycopg 3.x dependency at this tested boundary.
    Extended query protocol deliberately accepts exactly one validated statement.
    """
    with connection.lock:
        check_query_authority()
        # Match Cursor.execute/stream implicit BEGIN and configured isolation.
        connection.wait(connection._start_query())
        pg = connection.pgconn
        encoding = connection.info.encoding
        transformer = Transformer(connection)
        columns: tuple[tuple[str, int], ...] = ()
        command = "OK"
        sent = False
        consumer_failed = False
        try:
            # Native positional parameters ($1, $2, ...) keep SQL identical to
            # the text parsed by pglast, including literal percent signs.
            values = statement.parameters
            parameters = transformer.dump_sequence(values, [PyFormat.AUTO] * len(values))
            check()
            pg.send_query_params(
                statement.sql.encode(encoding), parameters,
                param_types=transformer.types, param_formats=transformer.formats,
            )
            sent = True
            pg.set_single_row_mode()
            connection.wait(generators.send(pg))
            first = True
            while (response := connection.wait(generators.fetch(pg))) is not None:
                status = response.status
                if status in (
                    pq.ExecStatus.SINGLE_TUPLE,
                    pq.ExecStatus.TUPLES_OK,
                    pq.ExecStatus.COMMAND_OK,
                ):
                    if first:
                        columns = tuple(
                            (
                                (response.fname(index) or b"").decode(encoding),
                                response.ftype(index),
                            )
                            for index in range(response.nfields)
                        )
                    if status == pq.ExecStatus.SINGLE_TUPLE:
                        try:
                            check_query_authority()
                            transformer.set_pgresult(response, set_loaders=first)
                            consume(transformer.load_row(0, tuple))
                        except BaseException:
                            consumer_failed = True
                            raise
                        first = False
                    else:
                        command = (response.command_status or b"OK").decode(encoding)
                elif status == pq.ExecStatus.FATAL_ERROR:
                    raise error_from_result(response, encoding)
                else:
                    # COPY/pipeline modes are excluded by managed validation.
                    # An unsupported protocol cannot be safely reused.
                    connection.close()
                    raise RuntimeError("Unsupported managed Console result protocol")
            return columns, command
        finally:
            if (
                sent
                and not getattr(connection, "closed", False)
                and pg.transaction_status == pq.TransactionStatus.ACTIVE
            ):
                # A cap or authority failure may interrupt a still-running
                # RETURNING. Cancel only this owned query; never replay it.
                try:
                    if consumer_failed:
                        connection.cancel_safe(timeout=1)
                    while connection.wait(generators.fetch(pg)) is not None:
                        pass
                except Exception:
                    # A broken transport must not retain an unusable permit.
                    connection.close()


@contextmanager
def console_errors(
    statement_index: int,
    check: Callable[[], None] | None = None,
    *,
    statement: Statement | None = None,
) -> Iterator[None]:
    """Map only native failures. Preserve the caller's scoped access denials."""
    try:
        yield
    except ConsoleValueLimitError as error:
        raise ConsoleLimitError(
            str(error), statement_index=statement_index,
            resource="console_result_cell", limit_name="console.results.maximum_cell_bytes",
            limit=error.limit, observed=error.observed,
        ) from error
    except Error as error:
        # A stopped lease must not look like an ordinary SQL error. A server
        # timeout without an owner stop still carries its original SQLSTATE.
        if check is not None:
            check()
        # Even the primary diagnostic can quote an entire bound value or a
        # transformed fragment. Keep only fixed text for parameterized SQL.
        message = error.diag.message_primary
        if statement is not None and statement.parameters and message not in (
            "canceling statement due to statement timeout",
            "canceling statement due to lock timeout",
        ):
            message = "PostgreSQL rejected the parameterized query"
        raise ConsoleQueryError(
            message or "PostgreSQL rejected the query",
            statement_index=statement_index, sqlstate=error.sqlstate,
        ) from None


def result_columns(connection, description: tuple[tuple[str, int], ...]) -> tuple[ConsoleResultColumn, ...]:
    if not description:
        return ()
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT oid::integer AS oid, pg_catalog.format_type(oid, NULL) AS data_type "
            "FROM pg_catalog.pg_type WHERE oid = ANY(%s::oid[])",
            (list({oid for _, oid in description}),),
        )
        names = {row["oid"]: row["data_type"] for row in cursor}
    return tuple(
        ConsoleResultColumn(name=name, data_type=names.get(oid, f"oid:{oid}"))
        for name, oid in description
    )


def execute_console_statements(
    connection: Any,
    statements: tuple[Statement, ...],
    *,
    check: Callable[[], None],
    maximum_result_bytes: int,
    maximum_cell_bytes: int,
    start: int = 0,
) -> tuple[QueryResult, ...]:
    """Execute each command once and materialize only bounded JSON-safe rows."""
    results = []
    for index, statement in enumerate(statements, start):
        statement_progress(index)
        rows = []
        result_bytes = 0

        def consume(raw_row):
            nonlocal result_bytes
            converted = tuple(
                json_console_value(value, maximum_bytes=maximum_cell_bytes)
                for value in raw_row
            )
            result_bytes += len(json.dumps(converted, ensure_ascii=False).encode("utf-8"))
            if result_bytes > maximum_result_bytes:
                raise ConsoleLimitError(
                    f"This statement needs more than the configured {maximum_result_bytes}-byte Console memory page. Narrow the selected columns or use managed read and its streaming download.",
                    statement_index=index, resource="console_result_memory",
                    limit_name="console.results.page_memory_bytes",
                    limit=maximum_result_bytes, observed=result_bytes,
                )
            rows.append(converted)

        with console_errors(index, check, statement=statement):
            description, status = execute_incremental(connection, statement, check, consume)
            check()
            columns = result_columns(connection, description)
            results.append(QueryResult(
                statement_index=index, command=status.split(" ", 1)[0],
                columns=columns, rows=tuple(rows), truncated=False,
            ))
        statement_progress(index, True)
    check()
    return tuple(results)
