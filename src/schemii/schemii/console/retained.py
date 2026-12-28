"""Process-local authority and ownership of Console results, independent of receipts."""

from __future__ import annotations

from collections import OrderedDict
from collections.abc import Callable, Iterator, Mapping
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
import logging
import secrets
import threading
from typing import TYPE_CHECKING, NamedTuple
from uuid import UUID

from schemii.common.backends import TargetOperation
from schemii.common.backends.adapter import RetainedRead
from schemii.common.backends.budgets import ReadCancellation
from schemii.common.backends.console import ConsoleExecution
from schemii.common.backends.errors import ConsoleCancelledError, ConnectionCapacityError
from schemii.common.backends.results import QueryResult, Statement
from schemii.common.connections.models import is_file_id
from schemii.common.connections.operations import TargetBinding, TargetPermissions
from schemii.common.metadata.limit_events import LimitEventNotice
from schemii.common.query_executions.errors import ConsoleServiceError
from schemii.common.query_executions.watcher import Handle, Intent, Observation

from .repository import ConsoleExecutionRecord, ConsoleTarget

if TYPE_CHECKING:
    from schemii.schemii.ai.source_decision import ApprovedSource


class SessionLimits(NamedTuple):
    maximum: int
    per_identity: int


@dataclass(frozen=True, slots=True)
class ExecutionScope:
    """Only a pending dispatch keeps executable inputs. Never retain a login."""

    binding: TargetBinding
    target: ConsoleTarget
    operation: TargetOperation
    report_id: str | None
    permissions: TargetPermissions | None
    also: tuple[TargetOperation, ...]
    statements: tuple[Statement, ...] = field(repr=False)
    explain_analyze: bool | None = None
    check_sources: Callable[[], None] | None = field(default=None, repr=False)
    source_entries: Mapping[str, object] | None = field(default=None, repr=False)
    approved_sources: tuple[ApprovedSource, ...] | None = field(default=None, repr=False)

    def check_grant(self) -> None:
        if self.permissions is not None and self.permissions.revoked:
            raise ConsoleServiceError(403, "console_connection_revoked", "Access to the database connection was revoked")


@dataclass(slots=True)
class _Execution:
    scope: ExecutionScope
    workspace_id: str | None
    expires: datetime | None
    protected: bool
    lease: RetainedRead | None = None
    fetch_lock: threading.Lock = field(default_factory=threading.Lock)
    invalid: bool = False
    running: ConsoleExecution | None = None
    published: bool = False
    interrupted: bool = False
    generation: UUID | None = None
    outstanding: int = 0


@dataclass(slots=True)
class Result:
    execution_id: str
    query: QueryResult
    page_size: int
    expires_at: datetime
    first_page_requested: bool = False
    streaming_export_claimed: bool = False
    users: int = 0
    pending_close: bool = False


class RetainedResults:
    """One execution owns its scope and at most one native read across all results.

    A close retires the selected result immediately. A page or export already
    using that result releases the lease when the last consumer unwinds.
    """

    def __init__(self, clock: Callable[[], datetime], ttl: timedelta, limits: SessionLimits,
                 record_limit: Callable) -> None:
        self._clock = clock
        self._ttl = ttl
        self._limits = limits
        self._record_limit = record_limit
        self._lock = threading.Lock()
        self._closed = False
        self._releasing: set[str] = set()
        self._executions: OrderedDict[str, _Execution] = OrderedDict()
        self._results: dict[str, Result] = {}
        self._cursors: dict[str, tuple[str, int]] = {}

    def remember(self, execution: ConsoleExecution, scope: ExecutionScope, *, protect=False, generation: UUID | None = None) -> None:
        with ExitStack() as cleanup, self._lock:
            now = self._clock()
            self._purge(now, cleanup)
            if self._closed or execution.id in self._executions:
                raise ConsoleServiceError(409, "console_execution_changed", "Execution unavailable.")
            self._executions[execution.id] = _Execution(
                scope, execution.workspace_id, now + self._ttl, protect, generation=generation,
            )

    def _current(self, key: str, cleanup: ExitStack) -> _Execution:
        entry = self._executions.get(key)
        if entry is None or entry.invalid or (entry.expires is not None and entry.expires <= self._clock()):
            if entry is not None:
                self._purge(self._clock(), cleanup)
            raise ConsoleServiceError(410, "console_result_replay_required", "Run the query again.")
        return entry

    def scope(self, key: str) -> ExecutionScope:
        with ExitStack() as cleanup, self._lock:
            return self._current(key, cleanup).scope

    def receipt(self, record: ConsoleExecutionRecord) -> ConsoleExecutionRecord:
        """The repository issues result IDs before the local handoff completes."""
        if record.execution.status == "succeeded":
            with self._lock:
                entry = self._executions.get(record.execution.id)
                if entry is not None and not entry.published:
                    if entry.running is None:
                        raise ConsoleServiceError(410, "console_result_replay_required", "Run the query again.")
                    return replace(record, execution=entry.running)
        return record

    @contextmanager
    def dispatch(self, record: ConsoleExecutionRecord) -> Iterator[ExecutionScope]:
        """Pin the reservation across waits. A receipt alone can never start a read."""
        key = record.execution.id
        with ExitStack() as cleanup, self._lock:
            entry = self._current(key, cleanup)
            scope = entry.scope
            if entry.interrupted:
                raise ConsoleCancelledError()
            if (entry.generation is not None and entry.generation != record.generation
                    or entry.expires is None or not scope.statements or entry.workspace_id != record.execution.workspace_id
                    or scope.binding.actor_id != record.owner_id or scope.target != record.target
                    or tuple(item.sql for item in scope.statements) != record.statements):
                raise ConsoleServiceError(409, "console_target_changed", "The reserved execution changed.")
            entry.expires = None
            entry.running = record.execution
            entry.scope = replace(scope, statements=())
        try:
            yield scope
        finally:
            with self._lock:
                entry.running = None
                if entry.expires is None:
                    entry.expires = self._clock() + self._ttl

    def publish(self, record: ConsoleExecutionRecord, execution: ConsoleExecution,
                results: tuple[QueryResult, ...], expires_at: datetime, *,
                read: RetainedRead | None = None, cancel: ReadCancellation | None = None) -> None:
        """Accept ownership only after every fallible admission check succeeds."""
        with ExitStack() as cleanup, self._lock:
            entry = self._current(execution.id, cleanup)
            if entry.interrupted or (cancel is not None and cancel.cancelled):
                raise ConsoleCancelledError()
            if entry.published or entry.running is not record.execution or execution.status != "succeeded":
                raise ConsoleServiceError(410, "console_result_replay_required", "Run the query again.")
            summaries = {item.statement_index: item.id for item in execution.results}
            published = {
                summaries[query.statement_index]: Result(execution.id, query, record.page_size, expires_at)
                for query in results if query.statement_index in summaries
            }
            if read is not None and not published:
                raise ConsoleServiceError(410, "console_result_replay_required", "No result was returned.")
            if read is not None:
                self._make_capacity(record.target, cleanup)
            self._results.update(published)
            entry.outstanding = len(published)
            entry.expires = expires_at
            entry.lease = read
            entry.published = True
            self._executions.move_to_end(execution.id)

    def _result(self, record: ConsoleExecutionRecord, result_id: str, cleanup: ExitStack) -> tuple[_Execution, Result]:
        key = record.execution.id
        self._purge(self._clock(), cleanup)
        entry = self._current(key, cleanup)
        result = self._results.get(result_id)
        if (entry.interrupted or result is None or result.pending_close or result.execution_id != key
                or record.owner_id != entry.scope.binding.actor_id
                or record.execution.workspace_id != entry.workspace_id):
            raise ConsoleServiceError(410, "console_result_replay_required",
                                      "This result is no longer available. Run the query again.")
        return entry, result

    def page(self, record: ConsoleExecutionRecord, result_id: str, cursor: str | None,
             page_size: int | None) -> tuple[_Execution, Result, int, int]:
        with ExitStack() as cleanup, self._lock:
            entry, result = self._result(record, result_id, cleanup)
            size = result.page_size if page_size is None else page_size
            if type(size) is not int or not 1 <= size <= result.page_size:
                raise ConsoleServiceError(422, "console_page_size_limit",
                    f"Rows per batch must be between 1 and {result.page_size}",
                    details={"maximumRowPageSize": result.page_size})
            offset = 0
            if cursor is not None:
                value = self._cursors.get(cursor)
                if value is None or value[0] != result_id:
                    raise ConsoleServiceError(410, "console_result_gone",
                        "This result page cursor has expired or was already used")
                _, offset = self._cursors.pop(cursor)
            elif entry.lease is not None:
                # A forward-only read cannot replay even if the first fetch fails.
                if result.first_page_requested:
                    raise ConsoleServiceError(410, "console_result_gone",
                        "The first page was already requested. Continue with its next cursor or run the query again.")
                result.first_page_requested = True
            result.users += 1
            self._executions.move_to_end(result.execution_id)
            return entry, result, offset, size

    def cursor(self, result_id: str, result: Result, offset: int) -> str | None:
        with self._lock:
            if result.pending_close:
                return None
            token = f"crc_{secrets.token_hex(16)}"
            self._cursors[token] = result_id, offset
            return token

    def export(self, record: ConsoleExecutionRecord, result_id: str) -> tuple[_Execution, Result]:
        with ExitStack() as cleanup, self._lock:
            entry, result = self._result(record, result_id, cleanup)
            if entry.lease is not None and result.query.row_count is None:
                if result.streaming_export_claimed:
                    raise ConsoleServiceError(409, "console_export_already_started",
                        "This CSV export has already started. Run the query again to start another export.")
                result.streaming_export_claimed = True
            result.users += 1
            return entry, result

    def check_delivery(self, entry: _Execution) -> None:
        """Graceful close lets a claimed fetch finish. Stop discards even buffered rows."""
        with self._lock:
            if entry.interrupted or entry.invalid or self._closed:
                raise ConsoleServiceError(410, "console_result_gone", "This result is no longer available.")
            entry.scope.check_grant()

    def release(self, result: Result, *, unused_export=False) -> None:
        with ExitStack() as cleanup, self._lock:
            if unused_export:
                result.streaming_export_claimed = False
            result.users -= 1
            self._purge(self._clock(), cleanup)

    def retire(self, owner_id, workspace_id, execution_id, result_ids=None, *, invalidate=False):
        with ExitStack() as cleanup, self._lock:
            entry = self._executions.get(execution_id)
            if (entry is None or entry.scope.binding.actor_id != owner_id
                    or entry.workspace_id != workspace_id):
                return
            if result_ids is not None and not entry.published:
                raise ConsoleServiceError(409, "console_execution_changed", "Results are not available yet.")
            if invalidate:
                entry.invalid = True
            for key, result in self._results.items():
                if result.execution_id == execution_id and (result_ids is None or key in result_ids):
                    result.pending_close = True
            if result_ids is None:
                entry.protected = False
                if not entry.published:
                    entry.interrupted = True
                if entry.scope.statements:
                    entry.scope = replace(entry.scope, statements=())
            self._purge(self._clock(), cleanup)

    def abandon(self, owner_id: str, key: str) -> None:
        """Release pending inputs on a claim failure, even while metadata is offline."""
        with self._lock:
            entry = self._executions.get(key)
            if entry and entry.scope.binding.actor_id == owner_id and entry.scope.statements:
                entry.scope = replace(entry.scope, statements=())
                entry.protected = False

    def lease(self, key: str) -> RetainedRead | None:
        with self._lock:
            entry = self._executions.get(key)
            return entry.lease if entry else None

    def observe(self, handle: Handle, intent: Intent) -> Observation:
        """Only a finished publication can retire its exact result IDs."""
        with ExitStack() as cleanup, self._lock:
            key = handle.id
            entry = self._executions.get(key)
            if entry is None or entry.generation != handle.generation:
                return Observation(finished=key not in self._releasing)
            closed = intent.closed if entry.published else ()
            for result_id in closed:
                result = self._results.get(result_id)
                if result is not None and result.execution_id == key:
                    result.pending_close = True
            now = self._clock()
            if closed or (entry.expires is not None and entry.expires <= now):
                self._purge(now, cleanup)
            pending = not entry.invalid and bool(entry.scope.statements)
            finished = (not pending and entry.running is None and key not in self._releasing
                        and not entry.outstanding)
            return Observation(intent.stop and entry.interrupted, closed, finished)

    def interrupt(self, owner_id, key, *, protected_only=False, handle: Handle | None = None) -> None:
        with self._lock:
            entry = self._executions.get(key)
            if (entry is None or entry.interrupted or entry.scope.binding.actor_id != owner_id
                    or handle is not None and entry.generation != handle.generation
                    or protected_only and (not entry.protected or entry.workspace_id is not None)):
                return
            entry.interrupted = True
            lease = entry.lease
            workspace = entry.workspace_id
        try:
            if lease is not None:
                lease.cancel()
        finally:
            self.retire(owner_id, workspace, key)

    def prune(self) -> None:
        with ExitStack() as cleanup, self._lock:
            self._purge(self._clock(), cleanup)

    def _purge(self, now: datetime, cleanup: ExitStack) -> None:
        for key, entry in list(self._executions.items()):
            if entry.expires is not None and entry.expires <= now:
                entry.invalid = True
        for key, result in list(self._results.items()):
            if self._executions[result.execution_id].invalid:
                result.pending_close = True
            if result.pending_close and not result.users:
                self._executions[result.execution_id].outstanding -= 1
                del self._results[key]
        self._cursors = {key: value for key, value in self._cursors.items() if value[0] in self._results}
        for key, entry in list(self._executions.items()):
            if entry.outstanding:
                continue
            if entry.invalid and entry.running is None:
                del self._executions[key]
            if entry.lease is not None:
                lease, entry.lease = entry.lease, None
                entry.protected = False
                self._releasing.add(key)
                cleanup.callback(self._close_lease, key, lease)

    def _close_lease(self, key: str, lease: RetainedRead) -> None:
        # Detached under the lock. A close failure cannot undo another transfer.
        try:
            lease.close()
        except Exception:
            logging.getLogger(__name__).error("Failed to close a retired Console read")
        finally:
            with self._lock:
                self._releasing.discard(key)

    def _evict(self, connection_id, revision, cleanup: ExitStack, *, global_capacity: bool, limit: int,
               name: str, reclaim=False) -> bool:
        active = [
            key for key, entry in self._executions.items()
            if entry.lease is not None
            and (not reclaim or not is_file_id(entry.scope.target.connection_id))
            and (global_capacity or (
                entry.scope.target.connection_id, entry.scope.target.connection_revision
            ) == (connection_id, revision))
        ]
        if not reclaim and len(active) < limit:
            return False
        busy = {result.execution_id for result in self._results.values() if result.users}
        for key in active:
            entry = self._executions[key]
            if key in busy or entry.protected or entry.running is not None:
                continue
            owner = entry.scope.binding.actor_id
            for result in self._results.values():
                if result.execution_id == key:
                    result.pending_close = True
            cleanup.callback(self._record_limit,
                LimitEventNotice(resource="console_live_read_sessions", limit_name=name,
                                 configured_limit=limit, observed_value=limit + 1, outcome="evicted"),
                error_code="console_read_session_evicted", owner_id=owner, workspace_id=entry.workspace_id,
            )
            self._purge(self._clock(), cleanup)
            return True
        if reclaim:
            return False
        raise ConnectionCapacityError(name, limit, len(active) + 1)

    def reclaim(self, connection_id, connection_revision, global_capacity=False):
        with ExitStack() as cleanup, self._lock:
            self._purge(self._clock(), cleanup)
            return self._evict(
                connection_id, connection_revision, cleanup, global_capacity=global_capacity,
                limit=self._limits.maximum if global_capacity else self._limits.per_identity, reclaim=True,
                name="postgres.connections.maximum_total" if global_capacity else "postgres.connections.maximum_per_identity",
            )

    def make_capacity(self, target: ConsoleTarget) -> None:
        with ExitStack() as cleanup, self._lock:
            self._make_capacity(target, cleanup)

    def _make_capacity(self, target: ConsoleTarget, cleanup: ExitStack) -> None:
        self._purge(self._clock(), cleanup)
        for shared, limit, name in (
            (False, self._limits.per_identity, "console.results.maximum_live_read_sessions_per_identity"),
            (True, self._limits.maximum, "console.results.maximum_live_read_sessions"),
        ):
            self._evict(target.connection_id, target.connection_revision, cleanup, global_capacity=shared,
                        name=name, limit=limit)

    def observation_snapshot(self) -> dict:
        if not self._lock.acquire(blocking=False):
            return {"readRegistryStatus": "busy"}
        try:
            leases = [entry.lease for entry in self._executions.values() if entry.lease is not None]
            result: dict[str, object] = dict(readRegistryStatus="available", readSessionHandles=len(leases),
                resultPageTokens=len(self._cursors), transientResults=len(self._results))
        finally:
            self._lock.release()
        cursors = [lease.observation_snapshot() for lease in leases]
        if all(cursor["status"] == "available" for cursor in cursors):
            result.update(nativeCursors=sum(c["nativeCursors"] for c in cursors), nativeCursorStatus="available")
        else:
            result["nativeCursorStatus"] = "unavailable_or_busy"
        return result

    def close(self) -> None:
        with ExitStack() as cleanup, self._lock:
            self._closed = True
            for entry in self._executions.values():
                entry.invalid = True
            self._purge(self._clock(), cleanup)
