"""Process-wide admission and bounded execution on a pinned SQLite transaction."""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from threading import Lock
from time import monotonic
from typing import TYPE_CHECKING

from schemii.common.backends.budgets import ReadBudget
from schemii.common.backends.console import ConsoleResultColumn
from schemii.common.backends.files import (
    MAX_BYTES,
    MAX_ROWS,
    MAX_STEPS,
    Row,
    SnapshotError,
    SnapshotReadError,
    size,
)
from schemii.common.backends.results import QueryResult

from . import policy
from .policy import Scope

if TYPE_CHECKING:
    import sqlite3

_PROGRESS_INTERVAL = 500
_GLOBAL_LIMIT = 8
_ACTOR_LIMIT = 2
_RESOURCE_LIMIT = 4


@dataclass(frozen=True, repr=False)
class ReadResult:
    """Raw labels are needed by metadata and scratch verification queries."""

    columns: tuple[str, ...]
    rows: tuple[Row, ...]

    def as_query_result(
        self, *, page_size: int | None = None, index: int = 0, explain: bool = False
    ) -> QueryResult:
        # sqlite3.description omits types. Cells retain their actual storage class.
        columns = tuple(
            ConsoleResultColumn(name=name, data_type="dynamic") for name in self.columns
        )
        rows = self.rows[:page_size]
        # At the hard row cap a full page has no room for a lookahead.
        truncated = len(rows) < len(self.rows) or page_size == len(rows) == MAX_ROWS
        command = "EXPLAIN" if explain else "SELECT"
        return QueryResult(index, command, columns, rows, truncated, len(rows))


_Query = Callable[[str, Row], ReadResult]


# Process-wide across readers and profiles. Fail fast instead of building a
# waiting queue. Every generation of a resource shares the same quota.
_lock = Lock()
_actors: Counter[str] = Counter()
_resources: Counter[str] = Counter()


@contextmanager
def admit(budget: ReadBudget, actor: str, resource: str) -> Iterator[None]:
    budget.check()
    if type(resource) is not str:
        raise SnapshotError("snapshot_invalid")
    with _lock:
        if (
            _actors.total() >= _GLOBAL_LIMIT
            or _actors[actor] >= _ACTOR_LIMIT
            or _resources[resource] >= _RESOURCE_LIMIT
        ):
            raise SnapshotReadError("snapshot_busy")
        _actors[actor] += 1
        _resources[resource] += 1
    try:
        budget.check()
        yield
        budget.check()
    except SnapshotError:
        budget.check()
        raise
    finally:
        with _lock:
            for counts, key in ((_actors, actor), (_resources, resource)):
                counts[key] -= 1
                if not counts[key]:
                    del counts[key]


@dataclass(slots=True)
class StepCounter:
    """Share the native step ceiling across inspection and a complete batch."""

    used: int = 0


@contextmanager
def _execution(
    connection: sqlite3.Connection,
    scope: Scope,
    budget: ReadBudget,
    *,
    preview: Callable[[Row], Row] | None = None,
    update: tuple[str, frozenset[str]] | None = None,
    allowed_columns: frozenset[tuple[str, str]] | None = None,
    check_access: Callable[[], object] | None = None,
    explain: bool = False,
    byte_limit: int = MAX_BYTES,
    counter: StepCounter | None = None,
) -> Iterator[_Query]:
    import sqlite3

    steps = counter if counter is not None else StepCounter()
    # SQLite resets its progress interval for each statement. Count even
    # short metadata queries against the same operation-wide budget.
    interval = 1 if scope in (Scope.INSPECT, Scope.GENERATED) else _PROGRESS_INTERVAL
    rows_left = MAX_ROWS
    remaining = min(MAX_BYTES, byte_limit)

    def progress() -> int:
        steps.used += interval
        return int(
            steps.used >= MAX_STEPS
            or budget.cancel.cancelled
            or monotonic() >= budget.deadline
        )

    def query(sql: str, parameters: Row) -> ReadResult:
        nonlocal rows_left, remaining
        budget.check()
        if scope in (Scope.READ, Scope.GENERATED, Scope.PREVIEW):
            if check_access is not None:
                check_access()
                budget.check()
            policy.check_plan(connection, sql, parameters, scratch=scratch)
            if check_access is not None:
                check_access()
            if explain:
                sql = policy.PLAN_PREFIX + sql
        budget.check()
        with closing(connection.execute(sql, parameters)) as cursor:
            if cursor.description is None:
                raise SnapshotReadError("sqlite_unavailable")
            columns = tuple(column[0] for column in cursor.description)
            remaining -= sum(map(size, columns))
            if remaining < 0:
                raise SnapshotReadError("snapshot_limit")
            rows: list[Row] = []
            for row in cursor:
                budget.check()
                if preview is not None:
                    row = preview(row)
                remaining -= sum(map(size, row))
                rows_left -= 1
                if rows_left < 0 or remaining < 0:
                    raise SnapshotReadError("snapshot_limit")
                rows.append(row)
            budget.check()
            return ReadResult(columns, tuple(rows))

    try:
        budget.check()
        try:
            connection.set_progress_handler(progress, interval)
            scratch = policy.install(
                connection, scope, update, allowed_columns=allowed_columns
            )
        except sqlite3.Error:
            budget.check()
            if steps.used >= MAX_STEPS:
                raise SnapshotReadError("snapshot_limit") from None
            raise SnapshotReadError("sqlite_unavailable") from None
        yield query
        budget.check()
        if steps.used >= MAX_STEPS:
            raise SnapshotReadError("snapshot_limit")
    except sqlite3.Error as error:
        budget.check()
        code = getattr(error, "sqlite_errorcode", 0) & 0xFF
        if steps.used >= MAX_STEPS or code in (
            getattr(sqlite3, "SQLITE_TOOBIG"),
            getattr(sqlite3, "SQLITE_FULL"),
        ):
            raise SnapshotReadError("snapshot_limit") from None
        if code in (getattr(sqlite3, "SQLITE_BUSY"), getattr(sqlite3, "SQLITE_LOCKED")):
            raise SnapshotReadError("snapshot_busy") from None
        raise SnapshotReadError("snapshot_denied") from None
    finally:
        connection.set_progress_handler(None, 0)
        connection.set_authorizer(None)


def probe(connection: sqlite3.Connection, budget: ReadBudget) -> str:
    with _execution(connection, Scope.PROBE, budget) as query:
        version = query("SELECT sqlite_version()", ()).rows[0][0]
        if not isinstance(version, str):
            raise SnapshotReadError("sqlite_unavailable")
        return version
