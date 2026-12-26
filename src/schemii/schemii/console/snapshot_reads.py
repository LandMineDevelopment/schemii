"""App-local reservations and bounded, immutable results for snapshot reads.

The HTTP caller owns the synchronous worker and its disconnect monitor. Pass
one ReadBudget per request, including to the authorized reader and formatter.
On disconnect stop that budget, cancel any known handle and join the worker.
For HTTP, pass a fresh ReadPublication and release it after the last send or
fault. Call prune from maintenance and close on shutdown. No background jobs here.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
import re
import secrets
from threading import Lock
from time import monotonic
from typing import Literal, ParamSpec, TypeVar

from schemii.common.backends import TargetOperation
from schemii.common.backends.budgets import ReadBudget, ReadCancellation
from schemii.common.backends.files import SnapshotError, SnapshotReadError, result_bytes
from schemii.common.backends.results import QueryResult
from schemii.common.connections.operations import TargetBinding, TargetChangedError, TargetPermissions
from schemii.schemii.workspaces.snapshot_models import valid_snapshot_binding

_RESERVE_SECONDS = 30
_RESULT_SECONDS = 120
_OPERATIONS = (TargetOperation.BROWSE_ROWS, TargetOperation.CONSOLE_READ, TargetOperation.EXPLAIN)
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
    permissions: TargetPermissions


@dataclass(frozen=True, slots=True, repr=False)
class ReadReceipt:
    read_id: str
    expires_in_seconds: int


@dataclass(frozen=True, slots=True, repr=False)
class RetainedRead:
    result: QueryResult
    truncated: bool = False
    stable_key: bool = False


Grants = Callable[[set[str]], dict[str, Iterator[tuple[str, dict]]]]
Check = Callable[[TargetOperation, bool, ReadBudget], ReadScope]
Run = Callable[[ReadScope, ReadBudget], RetainedRead]


@dataclass(slots=True, repr=False)
class _Handle:
    read_id: str
    actor: str
    workspace: str
    operation: TargetOperation
    expires: float
    scope: ReadScope | None = None
    pending_binding: TargetBinding | None = None
    retained: RetainedRead | None = None
    size: int = 0
    active: list[ReadCancellation] = field(default_factory=list)
    retired: bool = False
    revoked: bool = False

    @property
    def binding(self) -> TargetBinding | None:
        return self.scope.binding if self.scope else self.pending_binding

    def authorize(
        self, check: Check, budget: ReadBudget, *, export: bool = False
    ) -> ReadScope:
        """Each callback must freshly check session, saved catalog, grant and file."""
        budget.check()
        current = _invoke(check, self.operation, export, budget)
        budget.check()
        if (
            type(current) is not ReadScope
            or type(current.workspace_id) is not str
            or current.workspace_id != self.workspace
            or type(current.binding) is not TargetBinding
            or not valid_snapshot_binding(self.actor, current.binding)
            or type(current.permissions) is not TargetPermissions
            or current.permissions.role_id is None
            or type(current.fingerprint) is not str
            or not re.fullmatch("[0-9a-f]{64}", current.fingerprint)
            or (self.scope is not None and current != self.scope)
        ):
            raise SnapshotReadError("snapshot_stale")
        return current


@dataclass(slots=True, repr=False)
class ReadPublication:
    """Transfer the admitted lease from a worker to its HTTP response."""

    lease: tuple[_Handle, ReadBudget] | None = None
    export: bool = False

    def authorize(self, check: Check) -> None:
        assert self.lease is not None
        handle, active = self.lease
        handle.authorize(check, active, export=self.export)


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

    def observe_binding(
        self, workspace: str, binding: TargetBinding, signal: ReadCancellation
    ) -> ReadScope | None:
        """Pin a pending grant or return the scope of this already-admitted read.

        Each HTTP request owns a unique signal. Match the active lease, never
        an unverified handle supplied by the client.
        """
        with self._lock:
            for handle in self._handles.values():
                if (
                    handle.actor == binding.actor_id
                    and handle.workspace == workspace
                    and any(active is signal for active in handle.active)
                ):
                    if handle.scope is None:
                        handle.pending_binding = binding
                    return handle.scope
        raise SnapshotReadError("snapshot_cancelled")

    def retire_actor(
        self,
        actor_id: str,
        *,
        workspace: str | None = None,
        binding: TargetBinding | None = None,
        permissions: TargetPermissions | None = None,
        observer: ReadCancellation | None = None,
    ) -> None:
        """Retire product access, or only a lost workspace and its denied grant.

        Different catalogs can share a grant. Fence every affected lease under
        one lock, then interrupt outside it. The detecting request must unwind
        with its original denial instead of cancelling its own response.
        """
        signals: list[ReadCancellation] = []
        with self._lock:
            for handle in list(self._handles.values()):
                if handle.actor != actor_id:
                    continue
                if permissions is not None and (
                    handle.scope is None or handle.scope.permissions != permissions
                ):
                    continue
                if (
                    (workspace is None and binding is None)
                    or handle.workspace == workspace
                    or (binding is not None and handle.binding == binding)
                ):
                    signals.extend(self._retire(handle))
        _interrupt([signal for signal in signals if signal is not observer])

    def grants_changing(
        self, before: Grants, after: Grants
    ) -> Callable[[], None] | None:
        """Fence a regrant under the identity writer, even without a denied read.

        Remove idle reads on commit. Fence active sends that just checked their
        role, without interrupting the original denial. Before any writer can
        restore access, interrupt even those requests still waiting to check.
        """
        with self._lock:
            targets = {
                key: binding
                for key, handle in self._handles.items()
                if not handle.retired and (binding := handle.binding) is not None
            }
        if not targets:
            return None

        files = {(b.actor_id, b.identity.profile_id) for b in targets.values()}

        def granted(source: Grants) -> set[tuple[str, str, TargetPermissions | None]]:
            evidence: set[tuple[str, str, TargetPermissions | None]] = set()
            for actor, grants in source({actor for actor, _ in files}).items():
                for _, grant in grants:
                    profile = grant["connection_id"]
                    if (actor, profile) in files:
                        # Pending reservations know the file before role selection.
                        evidence.add((actor, profile, None))
                        evidence.add((actor, profile, TargetPermissions.from_grant(profile, grant)))
            return evidence

        previous, current = granted(before), granted(after)
        signals = []
        lost: list[str] = []
        with self._lock:
            for key, binding in targets.items():
                handle = self._handles.get(key)
                if handle is None or handle.retired:
                    continue
                role = replace(handle.scope.permissions, lifetime=None) if handle.scope else None
                grant = binding.actor_id, binding.identity.profile_id, role
                if grant not in previous:
                    signals.extend(self._retire(handle))
                elif grant not in current:
                    lost.append(key)
        _interrupt(signals)

        def committed() -> None:
            # A later edit might already have committed. Touch only IDs from
            # this transition, never a fresh read admitted under a new grant.
            with self._lock:
                for key in lost:
                    handle = self._handles.get(key)
                    if handle is None:
                        continue
                    if handle.active:
                        handle.revoked = True
                    else:
                        self._retire(handle)

        return committed if lost else None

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
        publication: ReadPublication | None = None,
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
            self._finish(handle, active, scope=scope, publication=publication)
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
        publication: ReadPublication | None = None,
    ) -> ReadReceipt:
        """Run the authorized bounded reader with this exact budget and scope."""
        with self._lease(
            actor_id, workspace_id, read_id, "execute", operation, budget
        ) as (handle, active):
            scope = handle.authorize(check, active)
            retained = _invoke(run, scope, active)
            active.check()
            if (
                type(retained) is not RetainedRead
                or type(retained.truncated) is not bool
                or type(retained.stable_key) is not bool
            ):
                raise SnapshotReadError("snapshot_denied")
            size = result_bytes(retained.result)
            handle.authorize(check, active)
            receipt = ReadReceipt(read_id, _RESULT_SECONDS)
            self._finish(
                handle, active, retained=retained, size=size, publication=publication
            )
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
        publication: ReadPublication | None = None,
    ) -> Iterator[RetainedRead]:
        """Format inside the lease. HTTP performs its postcheck at each send."""
        if type(export) is not bool:
            raise SnapshotReadError("snapshot_denied")
        with self._lease(actor_id, workspace_id, read_id, "delivery", None, budget) as (
            handle,
            active,
        ):
            handle.authorize(check, active, export=export)
            assert handle.retained is not None
            yield handle.retained
            if publication is None:
                handle.authorize(check, active, export=export)
            else:
                publication.export = export
            self._finish(handle, active, publication=publication)

    def _require_active(self, handle: _Handle) -> None:
        if self._closed or handle.retired:
            raise SnapshotReadError("snapshot_cancelled")
        if handle.revoked:
            raise SnapshotReadError("snapshot_denied")

    def check_publication(self, publication: ReadPublication) -> ReadBudget:
        """Fence the frame even if retirement is still interrupting workers."""
        with self._lock:
            if publication.lease is None:
                raise SnapshotReadError("snapshot_stale")
            handle, active = publication.lease
            self._require_active(handle)
            active.check()
            if monotonic() >= handle.expires:
                raise SnapshotReadError("snapshot_timeout")
            return active

    def release(self, publication: ReadPublication, *, sent: bool) -> None:
        """Only after all native work and the ASGI send have unwound."""
        with self._lock:
            if publication.lease is None:
                return
            handle, active = publication.lease
            publication.lease = None
            handle.active.remove(active.cancel)
            signals = []
            try:
                active.check()
            except SnapshotReadError:
                sent = False
            if (
                not sent
                or handle.retired
                or handle.revoked
                or self._closed
                or monotonic() >= handle.expires
            ):
                signals = self._retire(handle)
        _interrupt(signals)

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
                self._require_active(existing)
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
        publication: ReadPublication | None = None,
    ) -> None:
        # Last fence and publication/release are one atomic transition.
        with self._lock:
            self._require_active(handle)
            if publication is not None and publication.lease is not None:
                raise SnapshotReadError("snapshot_denied")
            if retained is not None:
                if size > min(_BYTES):
                    raise SnapshotReadError("snapshot_limit")
                self._require_room(
                    handle.actor, _RESULTS, lambda h: int(h.retained is not None)
                )
                self._require_room(handle.actor, _BYTES, lambda h: h.size, size)
                if publication is not None:
                    # Execution changes the charge from worker to result delivery.
                    self._require_room(
                        handle.actor,
                        _DELIVERIES,
                        lambda h: len(h.active) if h.retained else 0,
                    )
            active.check()
            if scope is not None:
                handle.scope = scope
                handle.pending_binding = None
                handle.expires = monotonic() + _RESERVE_SECONDS
            elif retained is not None:
                handle.retained = retained
                handle.size = size
                handle.expires = monotonic() + _RESULT_SECONDS
            if publication is None:
                handle.active.remove(active.cancel)
            else:
                publication.lease = (handle, active)
