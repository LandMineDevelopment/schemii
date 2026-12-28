"""Forward-only PostgreSQL portals and independent UI / export positions."""

from __future__ import annotations

from collections import deque
from collections.abc import Callable, Sequence
from contextlib import suppress
from dataclasses import dataclass, replace
import json
import secrets
from typing import Any

from pglast import parse_sql
from psycopg import Error, RawServerCursor
from psycopg.rows import tuple_row

from schemii.common.backends import TargetOperation
from schemii.common.backends.errors import ConsoleCancelledError, ConsoleLimitError, QueryError
from schemii.common.backends.results import QueryResult, Statement
from schemii.common.query_executions.activity import statement_progress

from .execution import json_console_value
from .incremental import console_errors, execute_console_statements, result_columns
from .lease import RetainedLease


class _UnexpectedOffset(QueryError):
    """Rejected before consuming or opening a portal, safe to keep paging."""


@dataclass(slots=True)
class _ReadCursor:
    cursor: Any | None
    rows: tuple[tuple[Any, ...], ...]
    statement: Statement | None = None
    position: int = 0
    pending: tuple[tuple[Any, ...], ...] = ()
    export_cursor: Any | None = None
    export_position: int = 0
    export_pending: tuple[tuple[Any, ...], ...] = ()
    fixed_row_memory_bytes: int | None = None


# Batch only fields with a proven bound from the server description.
_FIXED_SCALAR_OIDS = frozenset((16, 20, 21, 23, 700, 701))


def _fixed_row_memory_bytes(description: Sequence[Any]) -> int | None:
    if not description:
        return None
    total = 128  # Tuple and result row overhead.
    for column in description:
        if column.type_code in _FIXED_SCALAR_OIDS:
            total += 128
        elif column.type_code == 1700:
            # Plain numeric has no type modifier. A declared numeric(p,s)
            # bounds digits on both sides. Exclude unusual scales, and
            # reserve for libpq, Decimal, decimal text and JSON together.
            precision, scale = column.precision, column.scale
            if precision is None or scale is None or not (0 < precision <= 1000 and 0 <= scale <= precision):
                return None
            total += 512 + 8 * precision
        else:
            return None
    return total


class Portals:
    """Native portal state. The owning lease controls authorization and release."""

    def __init__(self, connection, page_memory_bytes: int, maximum_cell_bytes: int):
        self._connection = connection
        self._page_memory_bytes = page_memory_bytes
        self._maximum_cell_bytes = maximum_cell_bytes
        self.readers: dict[int, _ReadCursor] = {}

    def prepare(
        self, statements: tuple[Statement, ...], check: Callable[[], None],
    ) -> tuple[QueryResult, ...]:
        results = []
        for index, statement in enumerate(statements):
            node = parse_sql(statement.sql)[0].stmt
            if type(node).__name__ != "SelectStmt":
                materialized, = execute_console_statements(
                    self._connection, (statement,), check=check, start=index,
                    maximum_result_bytes=self._page_memory_bytes,
                    maximum_cell_bytes=self._maximum_cell_bytes,
                )
                self.readers[index] = _ReadCursor(cursor=None, rows=materialized.rows)
                results.append(replace(materialized, rows=(), row_count=len(materialized.rows)))
                continue

            statement_progress(index)
            with console_errors(index, check, statement=statement):
                check()
                cursor = self._open_cursor(statement, index)
                description = tuple(cursor.description or ())
                self.readers[index] = _ReadCursor(
                    cursor=cursor, rows=(), statement=statement,
                    fixed_row_memory_bytes=_fixed_row_memory_bytes(description),
                )
                check()
                columns = result_columns(
                    self._connection, tuple((column.name, column.type_code) for column in description),
                )
                results.append(QueryResult(index, "SELECT", columns, (), False, replayable=True))
        check()
        return tuple(results)

    def _open_cursor(self, statement: Statement, statement_index: int):
        cursor = RawServerCursor(
            self._connection, name=f"schemii_read_{statement_index}_{secrets.token_hex(8)}",
            scrollable=False, withhold=False, row_factory=tuple_row,
        )
        try:
            cursor.execute(statement.sql, statement.parameters or None)
            return cursor
        except BaseException:
            with suppress(Error):
                cursor.close()
            raise

    def close(self) -> None:
        for reader in self.readers.values():
            for cursor in (reader.cursor, reader.export_cursor):
                if cursor is not None:
                    with suppress(Error):
                        cursor.close()
        self.readers.clear()

    def page(self, index, offset, size, *, export: bool, check: Callable[[], None]):
        reader = self.readers.get(index)
        if reader is None or offset < 0 or size < 1:
            raise QueryError()
        with console_errors(index, check, statement=reader.statement):
            return self._fetch_forward(
                reader, statement_index=index, offset=offset, page_size=size, export=export, check=check,
            )

    def _fetch_forward(
        self,
        reader: _ReadCursor,
        *,
        statement_index: int,
        offset: int,
        page_size: int,
        export: bool,
        check: Callable[[], None],
    ) -> tuple[tuple[Any, ...], ...]:
        cursor = reader.export_cursor if export else reader.cursor
        position = reader.export_position if export else reader.position
        pending = deque(reader.export_pending if export else reader.pending)
        if reader.statement is None:
            return reader.rows[offset : offset + page_size]
        if offset != position:
            raise _UnexpectedOffset()
        if cursor is None:
            if not export:
                # Only export may open a second portal. Never replay a lost page.
                raise QueryError()
            cursor = self._open_cursor(reader.statement, statement_index)
            reader.export_cursor = cursor
        rows: list[tuple[Any, ...]] = []
        used_bytes = 0
        remaining: tuple[tuple[Any, ...], ...] = ()
        while len(rows) < page_size:
            if not pending:
                # Unknown/variable-width rows may already exceed the byte cap
                # before decoding, so receive only one. Trusted fixed scalars can
                # batch from their conservative native/Python/JSON allowance.
                size = 1
                if reader.fixed_row_memory_bytes is not None:
                    size = max(1, min(page_size - len(rows),
                        (self._page_memory_bytes - used_bytes) // reader.fixed_row_memory_bytes))
                check()
                batch = cursor.fetchmany(size)
                if not batch:
                    break
                pending.extend(batch)
            raw_row = pending.popleft()
            converted = tuple(
                json_console_value(value, maximum_bytes=self._maximum_cell_bytes)
                for value in raw_row
            )
            row_bytes = len(json.dumps(converted, ensure_ascii=False).encode("utf-8"))
            if rows and used_bytes + row_bytes > self._page_memory_bytes:
                remaining = (tuple(raw_row),) + tuple(pending)
                break
            if row_bytes > self._page_memory_bytes:
                raise ConsoleLimitError(
                    f"One PostgreSQL row is {row_bytes} bytes, above the configured Console page memory limit of {self._page_memory_bytes} bytes. Narrow the selected columns or ask the administrator to raise console.results.page_memory_bytes.",
                    statement_index=statement_index,
                    resource="console_result_page",
                    limit_name="console.results.page_memory_bytes",
                    limit=self._page_memory_bytes,
                    observed=row_bytes,
                )
            rows.append(converted)
            used_bytes += row_bytes
        if not remaining:
            remaining = tuple(pending)
        if export:
            reader.export_position += len(rows)
            reader.export_pending = remaining
        else:
            reader.position += len(rows)
            reader.pending = remaining
        return tuple(rows)


class RetainedRead(RetainedLease):
    """One exact read snapshot. Data and activity always use current authority."""

    def __init__(self, lease, session, page_memory_bytes: int, *, also_explain: bool):
        super().__init__(lease, session)
        self._portals = Portals(
            lease, page_memory_bytes, session._gateway._console_maximum_cell_bytes,
        )
        self._also_explain = also_explain
        self._results: tuple[QueryResult, ...] = ()

    @property
    def results(self) -> tuple[QueryResult, ...]:
        return self._results

    def _prepare(self, session, statements, on_started):
        with self._lock:
            self._authorize(session)
            if on_started is not None and not on_started(self):
                raise ConsoleCancelledError()
            self._results = self._portals.prepare(statements, lambda: self._authorize(session))
            self._lease.detach()
            self._authorize(session)

    def _authorize(self, session):
        try:
            super()._authorize(session)
            if self._also_explain:
                session._scope.require_explain()
                self._check_cancelled(session)
        except BaseException:
            # Activity and lookahead can discover revocation between pages.
            # A busy creator or fetcher owns its own failure cleanup.
            self._close_if_idle()
            raise

    def page(self, statement_index, offset, page_size, *, session):
        return self._page(session, statement_index, offset, page_size, export=False)

    def export_page(self, statement_index, offset, page_size, *, session):
        return self._page(session, statement_index, offset, page_size, export=True)

    def _page(self, session, index, offset, size, *, export):
        def check():
            self._authorize(session)
            if export and self._operation != TargetOperation.REPORT_EXPORT:
                session._scope.require_also(TargetOperation.CSV_EXPORT)
                self._check_cancelled(session)

        try:
            with self._using(session):
                check()
                rows = self._portals.page(
                    index, offset, size, export=export, check=lambda: self._check_cancelled(session),
                )
            # An interrupt or grant change can race detach after the last row.
            check()
            return rows
        except _UnexpectedOffset:
            # A second export cannot rewind this portal. Its refusal leaves
            # the independent UI cursor intact unless a stop raced the request.
            if self._cancelled.is_set():
                self.close()
            raise
        except BaseException:
            # A partially consumed cursor must never be retried or exposed.
            self.close()
            raise

    def has_buffered_rows(self, statement_index: int, *, session) -> bool:
        with self._lock:
            reader = self._portals.readers.get(statement_index)
            buffered = bool(reader is not None and reader.pending)
        self._authorize(session)
        return buffered

    def observation_snapshot(self) -> dict:
        if not self._lock.acquire(blocking=False):
            return {"status": "busy"}
        try:
            return {"status": "available", "nativeCursors": sum(
                cursor is not None and not cursor.closed
                for reader in self._portals.readers.values()
                for cursor in (reader.cursor, reader.export_cursor))}
        finally:
            self._lock.release()

    def cancel(self) -> None:
        super().cancel()
        self._close_if_idle()

    def _close_if_idle(self) -> None:
        # Idle handles have no blocked worker to perform terminal cleanup.
        # An active page closes on the sticky stop once PostgreSQL unblocks.
        if self._lock.acquire(blocking=False):
            try:
                self._close_locked()
            finally:
                self._lock.release()

    def _close_locked(self):
        # Closing the lease releases every portal on the server at once.
        # Local cursor close then drops driver state without further SQL.
        try:
            self._release()
        finally:
            self._portals.close()

    def close(self) -> None:
        with self._lock:
            self._close_locked()
