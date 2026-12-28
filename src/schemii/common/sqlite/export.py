"""A single forward-only, request-driven cursor for a fresh report export."""

from __future__ import annotations

from contextvars import Context
from dataclasses import replace
from queue import Empty, SimpleQueue
from sys import getsizeof
from threading import Thread
from time import monotonic
from typing import TYPE_CHECKING

from schemii.common.backends.budgets import ReadBudget
from schemii.common.backends.files import MAX_BYTES, MAX_ROWS, SnapshotReadError
from schemii.common.backends.results import QueryResult, Row, Statement
from schemii.common.connections.admission import attached
from schemii.common.connections.operations import TargetChangedError
from schemii.common.query_executions.activity import statement_progress

from .adapter import SQLiteSession, _catalog
from .codec import readable
from .policy import Scope, validate_read
from .reader import ReadResult, StepCounter, _execution, admit
from .retained import _check_size, _encoded, _project

if TYPE_CHECKING:
    import sqlite3


_Reply = QueryResult | tuple[tuple[Row, ...], bool] | None


class Export:
    """Only the worker owns SQLite. Only the caller can authorize more work.

    The request and reply alternate. A stopped caller wakes the worker, and
    the absolute deadline bounds even an idle cursor. No session or grant
    callback crosses a thread or survives a call.
    """

    def __init__(self, session: SQLiteSession, page_bytes: int):
        adapter = session._active
        self._target = adapter._target
        self._permit_ledger = adapter._scope.permits
        self._binding = adapter._scope.binding
        self._storage = adapter._storage
        self._limit = min(page_bytes, MAX_BYTES)
        self._budget = ReadBudget.start(session._budget.deadline)
        self._thread: Thread | None = None
        self._requests: SimpleQueue[int] = SimpleQueue()
        self._replies: SimpleQueue[_Reply | BaseException] = SimpleQueue()
        self._offset = 0
        self.buffered = True
        self._last: tuple[Row, ...] = ()

    def _stop(self) -> None:
        self._budget.cancel.cancel()
        self._requests.put(0)

    def close(self) -> None:
        self._stop()
        if self._thread is not None:
            self._thread.join()

    def _receive(self, budget: ReadBudget) -> _Reply:
        try:
            reply = self._replies.get(timeout=max(0, budget.deadline - monotonic()))
        except Empty:
            raise SnapshotReadError("snapshot_timeout") from None
        budget.check()
        if isinstance(reply, BaseException):
            raise reply
        return reply

    @property
    def active(self) -> bool:
        return self.buffered and self._thread is not None and self._thread.is_alive()

    def open(self, session: SQLiteSession, statement: Statement) -> QueryResult:
        statement_progress(0)
        with session._budget.cancel.attach(self._stop):
            session._budget.check()
            thread = Thread(
                target=Context().run,
                args=(self._run, statement),
                name="sqlite-report-export",
                daemon=True,
            )
            thread.start()
            self._thread = thread
            while True:
                reply = self._receive(session._budget)
                if isinstance(reply, QueryResult):
                    return reply
                if reply is not None:
                    raise SnapshotReadError("sqlite_unavailable")
                # Recheck both sides of the native plan check on this caller,
                # while the worker remains paused on the pinned connection.
                session._confirm_read(explain=False)
                self._requests.put(0)

    def page(self, offset: int, size: int, budget: ReadBudget) -> tuple[Row, ...]:
        if (
            type(offset) is not int
            or offset != self._offset
            or type(size) is not int
            or not 1 <= size <= MAX_ROWS
            or not self.buffered
        ):
            raise SnapshotReadError("snapshot_invalid")
        with budget.cancel.attach(self._stop):
            budget.check()
            self._requests.put(size)
            reply = self._receive(budget)
        if not isinstance(reply, tuple):
            raise SnapshotReadError("sqlite_unavailable")
        rows, self.buffered = reply
        self._offset += len(rows)
        return rows

    def _wait(self, reply: _Reply = None) -> int:
        self._budget.check()
        self._replies.put(reply)
        try:
            size = self._requests.get(
                timeout=max(0, self._budget.deadline - monotonic())
            )
        except Empty:
            raise SnapshotReadError("snapshot_timeout") from None
        self._budget.check()
        return size

    def _stream(self, cursor: sqlite3.Cursor, metadata: ReadResult) -> None:
        # Console stores unknown row counts for live portals. The offset
        # check above still prevents any rewind or re-execution.
        result = replace(metadata.as_query_result(), row_count=None, replayable=True)
        _check_size((result,), self._limit, self._budget)
        size = self._wait(result)
        page: list[Row] = []
        used = 0
        for row in cursor:
            self._budget.check()
            projected = _project(row, export=True)
            charge = max(
                _encoded(projected),
                getsizeof(projected) + sum(map(getsizeof, projected)) + 16,
            )
            if charge > self._limit:
                raise SnapshotReadError("snapshot_limit")
            if used + charge > self._limit:
                size = self._wait((tuple(page), True))
                page, used = [], 0
            page.append(projected)
            used += charge
            if len(page) == size:
                size = self._wait((tuple(page), True))
                page, used = [], 0
        self._last = tuple(page)

    def _run(self, statement: Statement) -> None:
        try:
            counter = StepCounter()
            with (
                admit(self._budget, self._binding.actor_id, self._target.resource, export=True),
                attached(self._permit_ledger, self._binding),
                self._storage._database(self._target, self._budget, False) as db,
            ):
                schema = readable(
                    _catalog(self._target.identity, db, self._budget, counter)
                )
                if statement.catalog_fingerprint != schema.schema.fingerprint:
                    raise TargetChangedError()
                params = validate_read(
                    statement.sql, statement.parameters, generated=True
                )
                with _execution(
                    db,
                    Scope.GENERATED,
                    self._budget,
                    allowed_columns=schema.allowed_columns,
                    counter=counter,
                    check_access=self._wait,
                    stream=self._stream,
                ) as query:
                    query(statement.sql, params)
            # A failure during rollback, close or identity verification must
            # abort the download, including an exact multiple of a page.
            self._replies.put((self._last, False))
        except BaseException as error:
            self._replies.put(error.with_traceback(None))
        finally:
            self._last = ()
