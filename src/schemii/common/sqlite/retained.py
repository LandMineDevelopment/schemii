"""Bounded materialized reads and one authorized forward-only report export."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import replace
from datetime import datetime
import json
from math import isfinite
from sys import getsizeof
from threading import BoundedSemaphore, Lock
from typing import TYPE_CHECKING, cast

from schemii.common.backends import TargetOperation
from schemii.common.backends.adapter import DatabaseSession, RetainedRead
from schemii.common.backends.budgets import ReadBudget, ReadCancellation
from schemii.common.backends.files import (
    MAX_BYTES,
    MAX_ROWS,
    Scalar,
    SnapshotReadError,
    csv_field,
    csv_header,
    result_bytes,
)
from schemii.common.backends.results import QueryResult, Row, Statement
from schemii.common.connections.admission import Claims
from schemii.common.connections.operations import TargetChangedError

from .adapter import SQLiteSession, _validate

if TYPE_CHECKING:
    from .export import Export

# Direct callers can bypass Console eviction. Bound retained buffers to 48 MiB
# process-wide, leaving every native read slot available for fresh verification.
_BUFFERS = BoundedSemaphore(12)
_BUFFER_BYTES = 4 * MAX_BYTES


def _cell(value: Scalar, *, export: bool) -> Scalar:
    # Preserve ordinary numbers for both consumers. Large integers need exact
    # decimal text in the browser. CSV also distinguishes BLOBs from text.
    if type(value) is int and abs(value) < 2**53:
        return value
    if type(value) is float and isfinite(value):
        return value
    if not export and (value is None or type(value) is str):
        return value
    return csv_field(value)


def _project(row: Row, *, export: bool) -> Row:
    return tuple(_cell(cast(Scalar, value), export=export) for value in row)


def _encoded(row: Row) -> int:
    # JSON quoting also bounds a CSV record including doubled quotes and CRLF.
    # Check both projections since a NUL expands further in JSON than in CSV.
    return len(json.dumps(row, ensure_ascii=False, allow_nan=False).encode()) + 2


def _check_size(
    results: tuple[QueryResult, ...], limit: int, budget: ReadBudget
) -> None:
    # Count shared values per occurrence. Bound resident and encoded data
    # independently without keeping either serialized copy.
    memory = 2 * getsizeof(results)
    encoded = 0
    for result in results:
        budget.check()
        memory += getsizeof(result) + getsizeof(result.command) + result_bytes(result)
        if memory > limit:
            raise SnapshotReadError("snapshot_limit")
        header = tuple(column.name for column in result.columns)
        encoded += max(_encoded(header), _encoded(tuple(map(csv_header, header))))
        if encoded > limit:
            raise SnapshotReadError("snapshot_limit")
        for row in result.rows:
            budget.check()
            encoded += max(
                _encoded(_project(row, export=False)),
                _encoded(_project(row, export=True)),
            )
            if encoded > limit:
                raise SnapshotReadError("snapshot_limit")


class _Read:
    """Only in-flight calls own cancellation signals, each from its own scope."""

    def __init__(self, session: SQLiteSession, *, explain: bool) -> None:
        adapter = session._active
        self._binding = adapter._scope.binding
        self._operation = adapter._scope.operation
        self._permissions = adapter._scope.permissions
        self._target = adapter._target
        self._namespace = adapter.dialect.namespace
        self._explain = explain
        self._fingerprint: str | None = None
        self._results: tuple[QueryResult, ...] = ()
        self._rows: tuple[tuple[Row, ...], ...] = ()
        self._lock = Lock()
        self._workers: set[ReadCancellation] = set()
        self._closed = False
        self._stream: Export | None = None
        if not _BUFFERS.acquire(blocking=False):
            raise SnapshotReadError("snapshot_busy")
        try:
            self._claim = Claims(adapter._scope.permits, self._binding, "retained")
        except BaseException:
            _BUFFERS.release()
            raise

    @property
    def results(self) -> tuple[QueryResult, ...]:
        with self._lock:
            return () if self._closed else self._results

    def _check_open(self) -> None:
        if self._closed:
            raise SnapshotReadError("snapshot_cancelled")

    def _release_if_idle(self, cleanup: ExitStack) -> None:
        # Called under the lock on the transition to closed or worker exit.
        if self._closed and not self._workers:
            self._rows = ()
            self._results = ()
            cleanup.callback(self._claim.close)
            cleanup.callback(_BUFFERS.release)
            if self._stream is not None:
                cleanup.callback(self._stream.close)
                self._stream = None

    def close(self) -> None:
        with ExitStack() as cleanup, self._lock:
            if not self._closed:
                self._closed = True
                self._release_if_idle(cleanup)

    def cancel(self) -> None:
        with ExitStack() as cleanup, self._lock:
            if self._closed:
                return
            self._closed = True
            self._release_if_idle(cleanup)
            # Serialize signals with worker removal. ReadCancellation owns
            # interrupt attachment and waits for the callback before reuse.
            for signal in self._workers:
                signal.cancel()

    @contextmanager
    def _using(
        self, session: DatabaseSession, *, export: bool = False, preparing: bool = False
    ) -> Iterator[SQLiteSession]:
        if type(session) is not SQLiteSession:
            self.close()
            raise TargetChangedError()
        signal = session._budget.cancel
        with self._lock:
            self._check_open()
            if signal in self._workers or (
                self._operation is TargetOperation.REPORT_EXPORT and self._workers
            ):
                raise SnapshotReadError("snapshot_busy")
            self._workers.add(signal)
        finished = False
        try:
            # Resolver callbacks can retire this very handle. Never call them
            # under the bookkeeping lock or hold it across SQLite work.
            adapter = session._active
            scope = adapter._scope
            self._binding.require_current(scope.binding)
            if (
                scope.operation is not self._operation
                or scope.permissions != self._permissions
                or adapter._target != self._target
                or adapter.dialect.namespace != self._namespace
            ):
                raise TargetChangedError()
            session._confirm_read(explain=self._explain, export=export)
            self._check_open()
            yield session
            if not preparing:
                # Reinspect metadata only, never rerun the submitted statement.
                # During dispatch there may be no published fingerprint yet.
                if self._stream is not None and self._stream.buffered:
                    # The live read transaction pins the schema. Check the
                    # file before every chunk and inspect afresh after EOF.
                    adapter._confirm()
                else:
                    current = session._read_fingerprint()
                    if self._fingerprint is not None and current != self._fingerprint:
                        raise TargetChangedError()
                session._confirm_read(explain=self._explain, export=export)
            finished = True
        finally:
            with ExitStack() as cleanup, self._lock:
                self._workers.remove(signal)
                if not finished:
                    self._closed = True
                self._release_if_idle(cleanup)
                if finished:
                    self._check_open()

    def _statement(self, index: int) -> tuple[Row, ...]:
        if type(index) is not int or not 0 <= index < len(self._rows):
            raise SnapshotReadError("snapshot_invalid")
        return self._rows[index]

    def page(
        self,
        statement_index: int,
        offset: int,
        page_size: int,
        *,
        session: DatabaseSession,
    ) -> tuple[Row, ...]:
        return self._page(statement_index, offset, page_size, session, export=False)

    def export_page(
        self,
        statement_index: int,
        offset: int,
        page_size: int,
        *,
        session: DatabaseSession,
    ) -> tuple[Row, ...]:
        return self._page(statement_index, offset, page_size, session, export=True)

    def _page(
        self,
        index: int,
        offset: int,
        size: int,
        session: DatabaseSession,
        *,
        export: bool,
    ) -> tuple[Row, ...]:
        # Console owns cursor claims. Counted results use the caller's separate
        # UI and export offsets, including new exports starting from row zero.
        with self._using(session, export=export) as current:
            if self._stream is not None:
                if type(index) is not int or index != 0:
                    raise SnapshotReadError("snapshot_invalid")
                return self._stream.page(offset, size, current._budget)
            rows = self._statement(index)
            if (
                type(offset) is not int
                or not 0 <= offset <= len(rows)
                or type(size) is not int
                or not 1 <= size <= MAX_ROWS
            ):
                raise SnapshotReadError("snapshot_invalid")
            page = []
            for row in rows[offset : offset + size]:
                current._budget.check()
                page.append(_project(row, export=export))
            return tuple(page)

    def has_buffered_rows(
        self, statement_index: int, *, session: DatabaseSession
    ) -> bool:
        with self._using(session):
            if self._stream is not None:
                if type(statement_index) is not int or statement_index != 0:
                    raise SnapshotReadError("snapshot_invalid")
                return self._stream.buffered
            self._statement(statement_index)
            return False  # Exact counts, no cursor lookahead.

    def activity(self, *, session: DatabaseSession, started_before: datetime) -> dict:
        with self._using(session):
            return {"monitoringAvailable": False}

    def observation_snapshot(self) -> dict:
        with self._lock:
            active = self._stream is not None and self._stream.active
            return {"status": "available", "nativeCursors": int(active)}


def open_read(
    session: SQLiteSession,
    statements: tuple[Statement, ...],
    *,
    page_memory_bytes: int,
    on_started: Callable[[RetainedRead], bool] | None = None,
    explain_analyze: bool | None = None,
) -> RetainedRead:
    if (
        type(page_memory_bytes) is not int
        or page_memory_bytes < 1
        or (explain_analyze is not None and explain_analyze is not False)
        or session._active._scope.operation is TargetOperation.EXPLAIN
    ):
        raise SnapshotReadError("snapshot_denied")
    limit = min(page_memory_bytes, _BUFFER_BYTES)
    read = _Read(session, explain=explain_analyze is False)
    try:
        with read._using(session, preparing=True):
            if read._operation is TargetOperation.REPORT_EXPORT:
                _validate(statements, generated=True, single=True)
            if on_started is not None and on_started(read) is not True:
                raise SnapshotReadError("snapshot_cancelled")
            read._check_open()
            if read._operation is TargetOperation.REPORT_EXPORT:
                from .export import Export

                read._stream = Export(session, limit)
                summary = read._stream.open(session, statements[0])
                session._confirm_read(explain=False)
                with read._lock:
                    read._check_open()
                    read._fingerprint = statements[0].catalog_fingerprint
                    read._results = (summary,)
                return read
            results, fingerprint = session._read(
                statements, explain_analyze=explain_analyze, page_memory_bytes=limit
            )
            _check_size(results, limit, session._budget)
            metadata = tuple(
                replace(result, rows=(), row_count=len(result.rows))
                for result in results
            )
            session._confirm_read(explain=read._explain)
            with read._lock:
                read._check_open()
                read._fingerprint = fingerprint
                read._rows = tuple(result.rows for result in results)
                read._results = metadata
        return read
    except BaseException:
        read.close()
        raise
