"""App-local reservations and bounded, immutable results for snapshot reads.

The HTTP caller owns the synchronous worker and its disconnect monitor. Pass
one ReadBudget per request, including to the authorized reader and formatter.
On disconnect stop that budget, cancel any known handle and join the worker.
Call prune from maintenance and close on shutdown. No background jobs here.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
import re
import secrets
from sys import getsizeof
from threading import Lock
from time import monotonic
from typing import Literal, ParamSpec, TypeVar

from schemii.common.backends import TargetOperation
from schemii.common.connections.operations import TargetBinding, TargetChangedError
from schemii.common.sqlite.errors import SnapshotError
from schemii.common.sqlite.reader import (
    ReadBudget,
    ReadCancellation,
    ReadResult,
    SnapshotReadError,
)
from schemii.schemii.workspaces.snapshot_models import valid_snapshot_binding

_RESERVE_SECONDS = 30
_RESULT_SECONDS = 120
_OPERATIONS = (TargetOperation.BROWSE_ROWS, TargetOperation.CONSOLE_READ)
# Per actor, then per app. No waiting queue or eviction of another read.
_RESERVATIONS = (4, 32)
_WORKERS = (2, 8)
_DELIVERIES = (2, 8)
_RESULTS = (4, 32)
_BYTES = (8 * 1024 * 1024, 32 * 1024 * 1024)


@dataclass(frozen=True, slots=True, repr=False)
class ReadScope:
    workspace_id: str
    binding: TargetBinding
    fingerprint: str


@dataclass(frozen=True, slots=True, repr=False)
class ReadReceipt:
    read_id: str
    expires_in_seconds: int


@dataclass(frozen=True, slots=True, repr=False)
class RetainedRead:
    result: ReadResult
    truncated: bool = False
    stable_key: bool = False


Check = Callable[[TargetOperation, ReadBudget], ReadScope]
Run = Callable[[ReadScope, ReadBudget], RetainedRead]


def _result_bytes(read: RetainedRead) -> int:
    """Charge native storage, including tuple slots, empty strings and BLOBs.

    The reader already enforces query limits. Count shared scalars once per
    occurrence conservatively. Never adapt a value or retain a mutable row.
    """
    if (
        type(read) is not RetainedRead
        or type(read.truncated) is not bool
        or type(read.stable_key) is not bool
        or type(read.result) is not ReadResult
    ):
        raise SnapshotReadError("snapshot_denied")
    columns, rows = read.result.columns, read.result.rows
    if (
        type(columns) is not tuple
        or not columns
        or any(type(name) is not str for name in columns)
        or type(rows) is not tuple
    ):
        raise SnapshotReadError("snapshot_denied")
    size = getsizeof(columns) + sum(map(getsizeof, columns)) + getsizeof(rows)
    for row in rows:
        if type(row) is not tuple or len(row) != len(columns):
            raise SnapshotReadError("snapshot_denied")
        size += getsizeof(row)
        for value in row:
            if value is not None and type(value) not in (str, bytes, int, float):
                raise SnapshotReadError("snapshot_denied")
            size += getsizeof(value)
    return size


@dataclass(slots=True, repr=False)
class _Handle:
    read_id: str
    actor: str
    workspace: str
    operation: TargetOperation
    expires: float
    scope: ReadScope | None = None
    retained: RetainedRead | None = None
    size: int = 0
    active: list[ReadCancellation] = field(default_factory=list)
    retired: bool = False

    def authorize(
        self, check: Check, budget: ReadBudget, *, export: bool = False
    ) -> ReadScope:
        """Each callback must freshly check session, saved catalog, grant and file."""
        budget.check()
        expected = self.scope
        operations = (
            (self.operation, TargetOperation.CSV_EXPORT)
            if export
            else (self.operation,)
        )
        for operation in operations:
            current = _invoke(check, operation, budget)
            budget.check()
            if (
                type(current) is not ReadScope
                or type(current.workspace_id) is not str
                or current.workspace_id != self.workspace
                or type(current.binding) is not TargetBinding
                or not valid_snapshot_binding(self.actor, current.binding)
                or type(current.fingerprint) is not str
                or not re.fullmatch("[0-9a-f]{64}", current.fingerprint)
                or (expected is not None and current != expected)
            ):
                raise SnapshotReadError("snapshot_stale")
            expected = current
        return current


_Args = ParamSpec("_Args")
_Return = TypeVar("_Return")


def _invoke(
    callback: Callable[_Args, _Return], *args: _Args.args, **kwargs: _Args.kwargs
) -> _Return:
    """Neither callback diagnostics nor chained driver errors may escape."""
    try:
        return callback(*args, **kwargs)
    except (SnapshotReadError, SnapshotError) as error:
        code = error.code
    except TargetChangedError:
        code = "snapshot_stale"
    except MemoryError:
        code = "snapshot_limit"
    except Exception:
        code = "snapshot_denied"
    # Raise outside the handler to avoid retaining the private exception.
    raise SnapshotReadError(code) from None


def _interrupt(signals: list[ReadCancellation]) -> None:
    # A broken driver interrupt must not prevent signalling the other leases.
    failed = False
    for signal in signals:
        try:
            signal.cancel()
        except Exception:
            failed = True
    if failed:
        raise SnapshotReadError("sqlite_unavailable") from None


class SnapshotReads:
    """A handle is either reserved, running once, or ready for delivery.

    Retirement is immediate, but active leases keep their permits and storage
    until the last worker unwinds. Only bookkeeping runs under the mutex.
    """

    def __init__(self) -> None:
        self._lock = Lock()
        self._handles: dict[str, _Handle] = {}
        self._closed = False

    def _require_room(
        self,
        actor: str,
        limits: tuple[int, int],
        cost: Callable[[_Handle], int],
        addition: int = 1,
    ) -> None:
        # A bounded inventory is the single source of truth for all quotas.
        personal = total = addition
        for handle in self._handles.values():
            used = cost(handle)
            total += used
            if handle.actor == actor:
                personal += used
        if personal > limits[0] or total > limits[1]:
            raise SnapshotReadError("snapshot_busy")

    def _owned(self, actor: str, workspace: str, read_id: str) -> _Handle | None:
        if (
            type(actor) is not str
            or type(workspace) is not str
            or type(read_id) is not str
        ):
            return None
        handle = self._handles.get(read_id)
        if (
            handle is None
            or handle.retired
            or handle.actor != actor
            or handle.workspace != workspace
        ):
            return None
        return handle

    def _retire(self, handle: _Handle) -> list[ReadCancellation]:
        if not handle.active:
            del self._handles[handle.read_id]
        if handle.retired:
            return []
        handle.retired = True
        return handle.active.copy()

    def cancel(self, actor_id: str, workspace_id: str, read_id: str) -> bool:
        with self._lock:
            handle = self._owned(actor_id, workspace_id, read_id)
            if handle is None:
                return False
            current = monotonic() < handle.expires
            signals = self._retire(handle)
        _interrupt(signals)
        return current

    def prune(self) -> None:
        signals: list[ReadCancellation] = []
        with self._lock:
            now = monotonic()
            for handle in list(self._handles.values()):
                if self._closed or now >= handle.expires:
                    signals.extend(self._retire(handle))
        _interrupt(signals)

    def close(self) -> None:
        with self._lock:
            self._closed = True
        self.prune()

    def reserve(
        self,
        actor_id: str,
        workspace_id: str,
        operation: TargetOperation,
        *,
        check: Check,
        budget: ReadBudget | None = None,
    ) -> ReadReceipt:
        if (
            type(actor_id) is not str
            or not actor_id
            or type(workspace_id) is not str
            or not workspace_id
            or type(operation) is not TargetOperation
            or operation not in _OPERATIONS
        ):
            raise SnapshotReadError("snapshot_denied")
        read_id = secrets.token_urlsafe(32)
        with self._lease(
            actor_id, workspace_id, read_id, "reserve", operation, budget
        ) as (handle, active):
            scope = handle.authorize(check, active)
            receipt = ReadReceipt(read_id, _RESERVE_SECONDS)
            self._finish(handle, active, scope=scope)
            return receipt

    def execute(
        self,
        actor_id: str,
        workspace_id: str,
        read_id: str,
        operation: TargetOperation,
        *,
        check: Check,
        run: Run,
        budget: ReadBudget | None = None,
    ) -> ReadReceipt:
        """Run the authorized bounded reader with this exact budget and scope."""
        with self._lease(
            actor_id, workspace_id, read_id, "execute", operation, budget
        ) as (handle, active):
            scope = handle.authorize(check, active)
            retained = _invoke(run, scope, active)
            active.check()
            size = _result_bytes(retained)
            handle.authorize(check, active)
            receipt = ReadReceipt(read_id, _RESULT_SECONDS)
            self._finish(handle, active, retained=retained, size=size)
            return receipt

    @contextmanager
    def delivery(
        self,
        actor_id: str,
        workspace_id: str,
        read_id: str,
        *,
        check: Check,
        export: bool = False,
        budget: ReadBudget | None = None,
    ) -> Iterator[RetainedRead]:
        """Build a complete response inside. Send only after successful exit."""
        if type(export) is not bool:
            raise SnapshotReadError("snapshot_denied")
        with self._lease(actor_id, workspace_id, read_id, "delivery", None, budget) as (
            handle,
            active,
        ):
            handle.authorize(check, active, export=export)
            assert handle.retained is not None
            yield handle.retained
            handle.authorize(check, active, export=export)
            self._finish(handle, active)

    @contextmanager
    def _lease(
        self,
        actor: str,
        workspace: str,
        read_id: str,
        action: Literal["reserve", "execute", "delivery"],
        operation: TargetOperation | None,
        budget: ReadBudget | None,
    ) -> Iterator[tuple[_Handle, ReadBudget]]:
        # Include maintenance waits in the normal reader lifetime. Check the
        # supplied budget after claiming so a pre-cancelled request retires too.
        limit = ReadBudget.start()
        signal = limit.cancel if budget is None else budget.cancel
        self.prune()
        with self._lock:
            if self._closed:
                raise SnapshotReadError("snapshot_cancelled")
            if action == "reserve":
                assert operation is not None
                if read_id in self._handles:
                    raise SnapshotReadError("snapshot_busy")
                self._require_room(
                    actor, _RESERVATIONS, lambda h: int(h.retained is None)
                )
                handle = _Handle(read_id, actor, workspace, operation, limit.deadline)
            else:
                existing = self._owned(actor, workspace, read_id)
                if existing is None or monotonic() >= existing.expires:
                    raise SnapshotReadError("snapshot_stale")
                handle = existing
            if action == "delivery":
                if handle.retained is None:
                    raise SnapshotReadError("snapshot_stale")
                self._require_room(
                    actor, _DELIVERIES, lambda h: len(h.active) if h.retained else 0
                )
            else:
                if handle.active or handle.retained is not None:
                    raise SnapshotReadError("snapshot_stale")
                # The first execution attempt consumes the reservation even if
                # admission fails. Only an admitted worker is registered below.
                if action == "execute":
                    del self._handles[read_id]
                if operation is not handle.operation:
                    raise SnapshotReadError("snapshot_stale")
                self._require_room(
                    actor, _WORKERS, lambda h: 0 if h.retained else len(h.active)
                )
            handle.active.append(signal)
            self._handles[read_id] = handle
        try:
            deadline = min(limit.deadline, handle.expires)
            if budget is not None:
                supplied = ReadBudget.start(budget.deadline, signal)
                deadline = min(deadline, supplied.deadline)
            active = ReadBudget(deadline, signal)
            yield handle, active
        except BaseException as error:
            with self._lock:
                handle.active.remove(signal)
                signals = self._retire(handle)
            _interrupt(signals)
            if isinstance(error, SnapshotReadError) or not isinstance(error, Exception):
                raise
            # Formatting happens in the caller's context manager body.
            if isinstance(error, MemoryError):
                raise SnapshotReadError("snapshot_limit") from None
            raise SnapshotReadError("snapshot_denied") from None

    def _finish(
        self,
        handle: _Handle,
        active: ReadBudget,
        *,
        scope: ReadScope | None = None,
        retained: RetainedRead | None = None,
        size: int = 0,
    ) -> None:
        # Last fence and publication/release are one atomic transition.
        with self._lock:
            if self._closed or handle.retired:
                raise SnapshotReadError("snapshot_cancelled")
            if retained is not None:
                if size > min(_BYTES):
                    raise SnapshotReadError("snapshot_limit")
                self._require_room(
                    handle.actor, _RESULTS, lambda h: int(h.retained is not None)
                )
                self._require_room(handle.actor, _BYTES, lambda h: h.size, size)
            active.check()
            if scope is not None:
                handle.scope = scope
                handle.expires = monotonic() + _RESERVE_SECONDS
            elif retained is not None:
                handle.retained = retained
                handle.size = size
                handle.expires = monotonic() + _RESULT_SECONDS
            handle.active.remove(active.cancel)
