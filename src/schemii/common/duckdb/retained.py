"""Bounded pages detached from the dispatch connection and its cancellation."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import replace
from datetime import datetime
from threading import BoundedSemaphore, Lock

from schemii.common.backends import TargetOperation as Op
from schemii.common.backends.adapter import DatabaseSession, RetainedRead
from schemii.common.backends.budgets import ReadCancellation
from schemii.common.backends.files import MAX_BYTES, MAX_ROWS, SnapshotReadError
from schemii.common.backends.results import QueryResult, Row, Statement
from schemii.common.connections.admission import Claims
from schemii.common.connections.operations import TargetChangedError

from .adapter import DuckDBSession, _unsupported
from .rows import Allowance, project


# Direct session callers need a bound even outside the console's eviction policy.
_BUFFERS = BoundedSemaphore(12)


class _Read:
    def __init__(self, session: DuckDBSession, operation: Op) -> None:
        adapter = session._active
        self._binding = adapter._scope.binding
        self._permissions = adapter._scope.permissions
        self._target = adapter._target
        self._operation = operation
        self._lock = Lock()
        self._workers: set[ReadCancellation] = set()
        self._closed = False
        self._rows: tuple[tuple[Row, ...], ...] = ()
        self._results: tuple[QueryResult, ...] = ()
        self._next: int | None = 0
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
        # Under the lock, on first close or when the last active call exits.
        if self._closed and not self._workers:
            self._rows = ()
            self._results = ()
            cleanup.callback(self._claim.close)
            _BUFFERS.release()

    def close(self) -> None:
        with ExitStack() as cleanup, self._lock:
            if not self._closed:
                self._closed = True
                self._release_if_idle(cleanup)

    def cancel(self) -> None:
        with ExitStack() as cleanup, self._lock:
            if not self._closed:
                self._closed = True
                for signal in self._workers:
                    signal.cancel()
                self._release_if_idle(cleanup)

    @contextmanager
    def _using(
        self, session: DatabaseSession, *, preparing: bool = False, export: bool = False
    ) -> Iterator[DuckDBSession]:
        if type(session) is not DuckDBSession:
            self.close()
            raise TargetChangedError()
        signal = session._budget.cancel
        with self._lock:
            self._check_open()
            if signal in self._workers or (
                self._operation is Op.REPORT_EXPORT and self._workers
            ):
                raise SnapshotReadError("snapshot_busy")
            self._workers.add(signal)
        delivered = False
        try:
            # Never hold the bookkeeping lock across resolver callbacks or I/O.
            adapter = session._active
            scope = adapter._scope
            self._binding.require_current(scope.binding)
            if (
                scope.operation is not self._operation
                or scope.permissions != self._permissions
                or self._permissions.revoked
                or adapter._target != self._target
            ):
                raise TargetChangedError()
            scope.require(self._operation)
            if export and self._operation is Op.REPORT_READ:
                _unsupported()
            self._check_open()
            yield session
            if not preparing:
                # The file digest covers the schema as well as the data.
                # Never re-execute SQL to validate a retained page.
                session._active.confirm()
                if export and self._operation is not Op.REPORT_EXPORT:
                    scope.require_also(Op.CSV_EXPORT)
            session._budget.check()
            delivered = True
        finally:
            with ExitStack() as cleanup, self._lock:
                self._workers.remove(signal)
                if not delivered:
                    self._closed = True
                self._release_if_idle(cleanup)
                if delivered:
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
        with self._using(session, export=export) as current:
            rows = self._statement(index)
            download = self._operation is Op.REPORT_EXPORT
            if (
                type(offset) is not int
                or not 0 <= offset <= len(rows)
                or type(size) is not int
                or not 1 <= size <= MAX_ROWS
                or download
                and offset != self._next
            ):
                raise SnapshotReadError("snapshot_invalid")
            page = []
            for row in rows[offset : offset + size]:
                current._budget.check()
                page.append(project(row, export=export or download))
            if download:
                # A full final page needs one empty forward fetch to signal EOF.
                self._next = offset + size if len(page) == size else None
            return tuple(page)

    def has_buffered_rows(
        self, statement_index: int, *, session: DatabaseSession
    ) -> bool:
        with self._using(session):
            rows = self._statement(statement_index)
            return (
                self._operation is Op.REPORT_EXPORT
                and self._next is not None
                and self._next < len(rows)
            )

    def activity(self, *, session: DatabaseSession, started_before: datetime) -> dict:
        with self._using(session):
            return {"monitoringAvailable": False}

    def observation_snapshot(self) -> dict:
        return {"status": "available", "nativeCursors": 0}


def open_read(
    session: DuckDBSession,
    operation: Op,
    statements: tuple[Statement, ...],
    page_memory_bytes: int,
    on_started: Callable[[RetainedRead], bool] | None,
) -> RetainedRead:
    if type(page_memory_bytes) is not int or page_memory_bytes < 1:
        raise SnapshotReadError("snapshot_denied")
    limit = min(page_memory_bytes, 4 * MAX_BYTES)
    allowance = Allowance(
        memory=limit, encoded=limit, preview=operation is Op.REPORT_READ
    )
    read = _Read(session, operation)
    try:
        with read._using(session, preparing=True):
            if on_started is not None and on_started(read) is not True:
                raise SnapshotReadError("snapshot_cancelled")
            read._check_open()
            results = session._read(statements, operation, allowance)
            download = operation is Op.REPORT_EXPORT
            metadata = tuple(
                replace(
                    item,
                    rows=(),
                    row_count=None if download else len(item.rows),
                    replayable=download,
                )
                for item in results
            )
            with read._lock:
                read._check_open()
                read._rows = tuple(item.rows for item in results)
                read._results = metadata
        return read
    except BaseException:
        read.close()
        raise
