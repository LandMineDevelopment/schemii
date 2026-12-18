"""Synchronous, internal reads of managed SQLite snapshots.

The caller supplies a worker and a fresh, operation-specific grant check. No
cursor, connection, pending job or authority survives delivery. On disconnect
signal the cancellation object and join the worker before declaring it stopped.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass, field
import re
from threading import Event, Lock
from time import monotonic
from typing import TYPE_CHECKING

from schemii.common.connections.models import SCHEMII_CONNECTION_OWNER_ID
from schemii.common.connections.operations import TargetBinding, TargetChangedError

from . import policy
from .errors import SnapshotError
from .policy import Row, Scope, SnapshotReadError as SnapshotReadError
from .snapshots import SnapshotRegistry

if TYPE_CHECKING:
    import sqlite3

Check = Callable[[], TargetBinding]
_MAX_ROWS = 1000
_MAX_BYTES = 1024 * 1024
_MAX_STEPS = 1_000_000
_PROGRESS_INTERVAL = 500
_QUERY_SECONDS = 2.0
_LIFETIME_SECONDS = 10.0
_GLOBAL_LIMIT = 8
_ACTOR_LIMIT = 2
_RESOURCE_LIMIT = 4


@dataclass(frozen=True)
class ReadResult:
    columns: tuple[str, ...] = field(repr=False)
    rows: tuple[Row, ...] = field(repr=False)


class ReadCancellation:
    """A sticky stop signal. Only interrupt() ever crosses worker threads."""

    def __init__(self) -> None:
        self._stopped = Event()
        self._lock = Lock()
        self._connection: sqlite3.Connection | None = None

    def cancel(self) -> None:
        with self._lock:
            self._stopped.set()
            if self._connection is not None:
                self._connection.interrupt()

    def _check(self, deadline: float) -> None:
        if self._stopped.is_set():
            raise SnapshotReadError("snapshot_cancelled")
        if monotonic() >= deadline:
            raise SnapshotReadError("snapshot_timeout")

    @contextmanager
    def _attach(self, connection: sqlite3.Connection) -> Iterator[None]:
        with self._lock:
            if self._connection is not None:
                raise SnapshotReadError("snapshot_busy")
            self._connection = connection
        try:
            yield
        finally:
            # Wait for any in-flight interrupt before the registry can close.
            with self._lock:
                self._connection = None


@dataclass(frozen=True)
class ReadBudget:
    """One absolute deadline and stop signal, including waits and delivery."""

    deadline: float
    cancel: ReadCancellation

    @classmethod
    def start(
        cls, deadline: float | None = None, cancel: ReadCancellation | None = None
    ) -> ReadBudget:
        limit = monotonic() + _LIFETIME_SECONDS
        budget = cls(
            limit if deadline is None else min(limit, deadline),
            cancel if cancel is not None else ReadCancellation(),
        )
        budget.check()
        return budget

    def check(self) -> None:
        self.cancel._check(self.deadline)

    @contextmanager
    def admit(self, actor: str, snapshot: str) -> Iterator[None]:
        """Every storage pass must have capacity, including metadata-only checks."""
        self.check()
        if type(snapshot) is not str:
            raise SnapshotError("snapshot_invalid")
        with _admit(actor, snapshot):
            self.check()
            try:
                yield
            except SnapshotError:
                # Prefer the caller's stop reason to an expired storage budget.
                self.check()
                raise
            self.check()


# Process-wide across readers and profiles. Fail fast instead of building a
# waiting queue. Count all generations of a snapshot against the same quota.
_lock = Lock()
_actors: Counter[str] = Counter()
_resources: Counter[str] = Counter()


@contextmanager
def _admit(actor: str, snapshot: str) -> Iterator[None]:
    with _lock:
        if (
            _actors.total() >= _GLOBAL_LIMIT
            or _actors[actor] >= _ACTOR_LIMIT
            or _resources[snapshot] >= _RESOURCE_LIMIT
        ):
            raise SnapshotReadError("snapshot_busy")
        _actors[actor] += 1
        _resources[snapshot] += 1
    try:
        yield
    finally:
        with _lock:
            for counts, key in ((_actors, actor), (_resources, snapshot)):
                counts[key] -= 1
                if not counts[key]:
                    del counts[key]


def _authorize(check: Check, selected: TargetBinding | None = None) -> TargetBinding:
    try:
        current = check()
        if selected is not None:
            selected.require_current(current)
        identity = current.identity
        if (
            current.actor_id
            and identity.owner_id == SCHEMII_CONNECTION_OWNER_ID
            and identity.role == "read_only"
            and identity.resource.backend == "sqlite"
        ):
            return current
    except TargetChangedError:
        raise SnapshotReadError("snapshot_stale") from None
    except SnapshotReadError:
        raise
    except Exception:
        raise SnapshotReadError("snapshot_denied") from None
    raise SnapshotReadError("snapshot_denied")


def _execute(
    connection: sqlite3.Connection,
    scope: Scope,
    sql: str,
    parameters: Row,
    cancel: ReadCancellation,
    deadline: float,
) -> ReadResult:
    import sqlite3

    steps = 0

    def progress() -> int:
        nonlocal steps
        steps += _PROGRESS_INTERVAL
        return int(
            steps >= _MAX_STEPS or cancel._stopped.is_set() or monotonic() >= deadline
        )

    try:
        cancel._check(deadline)
        try:
            connection.set_progress_handler(progress, _PROGRESS_INTERVAL)
            policy.install(connection, scope)
        except sqlite3.Error:
            cancel._check(deadline)
            raise SnapshotReadError("sqlite_unavailable") from None
        if scope is Scope.READ:
            policy.check_plan(connection, sql, parameters)
        cancel._check(deadline)
        with closing(connection.execute(sql, parameters)) as cursor:
            columns = tuple(column[0] for column in cursor.description)
            remaining = _MAX_BYTES - sum(map(policy.size, columns))
            if remaining < 0:
                raise SnapshotReadError("snapshot_limit")
            rows: list[Row] = []
            for row in cursor:
                cancel._check(deadline)
                remaining -= sum(map(policy.size, row))
                if len(rows) >= _MAX_ROWS or remaining < 0:
                    raise SnapshotReadError("snapshot_limit")
                rows.append(row)
            cancel._check(deadline)
            return ReadResult(columns, tuple(rows))
    except sqlite3.Error as error:
        cancel._check(deadline)
        code = getattr(error, "sqlite_errorcode", 0) & 0xFF
        if steps >= _MAX_STEPS or code == getattr(sqlite3, "SQLITE_TOOBIG"):
            raise SnapshotReadError("snapshot_limit") from None
        if code in (getattr(sqlite3, "SQLITE_BUSY"), getattr(sqlite3, "SQLITE_LOCKED")):
            raise SnapshotReadError("snapshot_busy") from None
        raise SnapshotReadError("snapshot_denied") from None
    finally:
        connection.set_progress_handler(None, 0)
        connection.set_authorizer(None)


class SnapshotReader:
    """Each check must freshly authorize this exact use of the stored profile.

    Pass the digest from the approved binding, never one derived from the file
    at request time. A supplied absolute monotonic deadline can only shorten
    the worker lifetime. The registry receives a non-blocking stop check,
    while authorization callbacks must bound their own metadata queries.
    """

    def __init__(self, registry: SnapshotRegistry) -> None:
        self._registry = registry

    def probe(
        self,
        check: Check,
        *,
        expected_sha256: str,
        cancel: ReadCancellation | None = None,
        deadline: float | None = None,
    ) -> str:
        result = self._run(
            check,
            Scope.PROBE,
            "SELECT sqlite_version()",
            (),
            expected_sha256,
            ReadBudget.start(deadline, cancel),
        )
        version = result.rows[0][0]
        if not isinstance(version, str):
            raise SnapshotReadError("sqlite_unavailable")
        return version

    def catalog(
        self,
        check: Check,
        *,
        expected_sha256: str,
        cancel: ReadCancellation | None = None,
        deadline: float | None = None,
    ) -> ReadResult:
        return self._run(
            check,
            Scope.CATALOG,
            "SELECT type, name FROM main.sqlite_master "
            "WHERE type IN ('table', 'view') AND name NOT GLOB 'sqlite_*'",
            (),
            expected_sha256,
            ReadBudget.start(deadline, cancel),
        )

    def read(
        self,
        check: Check,
        sql: str,
        parameters: Row = (),
        *,
        expected_sha256: str,
        cancel: ReadCancellation | None = None,
        deadline: float | None = None,
    ) -> ReadResult:
        return self._run(
            check,
            Scope.READ,
            sql,
            parameters,
            expected_sha256,
            ReadBudget.start(deadline, cancel),
        )

    def _run(
        self,
        check: Check,
        scope: Scope,
        sql: str,
        parameters: Row,
        expected_sha256: str,
        budget: ReadBudget,
    ) -> ReadResult:
        selected = _authorize(check)
        budget.check()
        resource = selected.identity.resource
        generation = resource.generation
        if (
            len(resource.parts) != 1
            or type(resource.parts[0]) is not str
            or type(generation) is not int
            or type(expected_sha256) is not str
            or not re.fullmatch("[0-9a-f]{64}", expected_sha256)
        ):
            raise SnapshotReadError("snapshot_stale")
        snapshot = resource.parts[0]

        def recheck() -> None:
            budget.check()
            _authorize(check, selected)
            budget.check()

        try:
            if scope is Scope.READ:
                policy.validate_read(sql, parameters)
            with budget.admit(selected.actor_id, snapshot):
                recheck()
                # Pin the approved digest, even after a registry restart.
                with self._registry.open_readonly(
                    snapshot,
                    generation,
                    expected_sha256=expected_sha256,
                    deadline=budget.deadline,
                    check=budget.check,
                ) as connection:
                    recheck()
                    with budget.cancel._attach(connection):
                        result = _execute(
                            connection,
                            scope,
                            sql,
                            parameters,
                            budget.cancel,
                            min(budget.deadline, monotonic() + _QUERY_SECONDS),
                        )
                # Context exit revalidated and closed the handle. Fence delivery
                # against changes during either the close or the grant lookup.
                recheck()
                if (
                    self._registry.fingerprint(
                        snapshot,
                        generation,
                        deadline=budget.deadline,
                        check=budget.check,
                    )
                    != expected_sha256
                ):
                    raise SnapshotReadError("snapshot_stale")
                recheck()
                return result
        except SnapshotReadError:
            raise
        except SnapshotError as error:
            raise SnapshotReadError(error.code) from None
        except MemoryError:
            raise SnapshotReadError("snapshot_limit") from None
        except (OverflowError, UnicodeError):
            raise SnapshotReadError("snapshot_denied") from None
        except Exception:
            raise SnapshotReadError("sqlite_unavailable") from None
