"""One owner for the lifetime of an authorized target operation."""

from __future__ import annotations

import hmac
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager, nullcontext
from dataclasses import dataclass, field
from math import isfinite
from threading import Condition, Lock, RLock, get_ident
from time import monotonic
from typing import TYPE_CHECKING

from schemii.common.backends import BackendUnavailableError, TargetOperation
from schemii.common.backends.budgets import ReadBudget, ReadCancellation
from schemii.common.backends.errors import ConsoleCancelledError
from schemii.common.backends.files import SnapshotReadError
from schemii.common.backends.placement import Locality
from schemii.common.query_executions.cancellation import cancellable_query

from .models import (
    SCHEMII_CONNECTION_OWNER_ID,
    ResolvedFile,
    ResolvedPostgresConnection,
    ResolvedWorkingCopy,
    is_file_id,
    is_working_id,
    ownership_for_owner,
)
from .operations import (
    FILE_WRITES,
    AuthorizedTarget,
    OperationPlacement,
    OperationScope,
    TargetBinding,
    TargetChangedError,
    TargetPermissions,
    require_operation,
)
from .snapshots import timed_lock
from .store import ConnectionInUseError, ConnectionNotFoundError

if TYPE_CHECKING:
    from pydantic import SecretStr

    from schemii.common.auth.sessions import WriteSession
    from schemii.common.backends.working import WorkingWrite
    from schemii.common.metadata.custody import Assignment, CustodyPin

    from .service import ConnectionService


_WRITES = FILE_WRITES | {TargetOperation.RAW_SESSION, TargetOperation.AI_WRITE}


class CredentialMismatchError(TargetChangedError):
    """An owner's saved password differs from the one supplied for a test."""


def check_admission(deadline: float | None, cancel: ReadCancellation | None) -> None:
    if (cancel is not None and cancel.cancelled) or (
        deadline is not None
        and (
            type(deadline) not in (int, float)
            or not isfinite(deadline)
            or monotonic() >= deadline
        )
    ):
        raise ConsoleCancelledError()


class ProfileLock:
    """Concurrent uses, exclusive profile changes. Never hold a thread lock over a stream."""

    def __init__(self) -> None:
        self.lock = RLock()
        self._idle = Condition(self.lock)
        self._uses: dict[object, tuple[str, int]] = {}

    @contextmanager
    def mutation(self, key: str, *, budget: ReadBudget | None = None) -> Iterator[None]:
        # File deletion keeps its short handoff window, including time spent
        # taking the stripe. Condition.wait_for releases it for departing readers.
        end = min(budget.deadline, monotonic() + 0.25) if budget else None
        guard = timed_lock(self.lock, budget, wait=0.25) if budget else self.lock
        with guard:
            if (key, get_ident()) in self._uses.values():
                raise ConnectionInUseError({"active_operations": 1})
            idle = self._idle.wait_for(
                lambda: all(profile != key for profile, _ in self._uses.values()),
                timeout=max(0.0, end - monotonic()) if end is not None else None,
            )
            if budget:
                budget.check()
                if not idle:
                    raise SnapshotReadError("snapshot_busy")
            yield

    @contextmanager
    def _admission(
        self, deadline: float | None, cancel: ReadCancellation, check_turn: Callable[[], None],
    ) -> Iterator[None]:
        while True:
            check_admission(deadline, cancel)
            if self.lock.acquire(timeout=0.05):
                try:
                    check_admission(deadline, cancel)
                    yield
                finally:
                    self.lock.release()
                return
            check_turn()

    @contextmanager
    def use(
        self, key: str, deadline: float | None, cancel: ReadCancellation,
        check_turn: Callable[[], None], *, file_budget: ReadBudget | None = None,
    ) -> Iterator[None]:
        # Pin the profile, not the whole stripe, across immutable file reads.
        # Admission remains nonblocking when a profile mutation owns the gate.
        guard = (timed_lock(self.lock, file_budget, wait=0) if file_budget
                 else self._admission(deadline, cancel, check_turn))
        token = object()
        with guard:
            self._uses[token] = key, get_ident()
        try:
            # Approval may read metadata. Never run it while holding the lock.
            check_turn()
            if file_budget:
                file_budget.check()
            else:
                check_admission(deadline, cancel)
            yield
        finally:
            # A response iterator can be closed on a different worker thread.
            with self._idle:
                del self._uses[token]
                self._idle.notify_all()


@dataclass(frozen=True)
class Decision:
    binding: TargetBinding
    permissions: TargetPermissions = TargetPermissions()
    file: ResolvedFile | None = field(default=None, repr=False)
    required: tuple[str, ...] = ()
    placement: OperationPlacement | None = None

    def require_placement(self) -> OperationPlacement:
        if self.placement is None:
            raise BackendUnavailableError()
        return self.placement

    def custody(
        self, connections: ConnectionService, expected: Assignment | None = None
    ) -> AbstractContextManager[CustodyPin | None]:
        if self.file is None or connections.permits is None:
            if expected is not None:
                raise BackendUnavailableError()
            return nullcontext()
        provider = connections.backends.for_target(self.file)
        if provider.placement.locality is not Locality.EXCLUSIVE:
            if expected is not None:
                raise BackendUnavailableError()
            return nullcontext()
        for holder in connections.custodians:
            if (
                holder.provider is provider and holder.stamp.owner == connections.permits.ref
                and (expected is None or holder.stamp == expected)
            ):
                return holder.use(self.binding.identity.resource)
        raise BackendUnavailableError()

    def validate_file(self, connections: ConnectionService, budget: ReadBudget) -> None:
        """Validate the resolved file outside metadata locks. Recheck the decision after I/O."""
        if self.file is None:
            raise TargetChangedError()
        files = connections.backends.for_target(self.file).files
        if files is None:
            raise BackendUnavailableError()
        with self.custody(connections):
            files.validate(self.file, self.binding.actor_id, budget)
        budget.check()

    def require_current(self, current: Decision) -> TargetBinding:
        self.binding.require_current(current.binding)
        if self.file != current.file or self.placement != current.placement:
            raise TargetChangedError()
        if self.permissions != current.permissions:
            raise ConnectionNotFoundError("Connection access changed")
        return current.binding


def checked_decision(
    connections: ConnectionService, checked: TargetBinding | tuple[TargetBinding, TargetPermissions],
    operation: TargetOperation,
) -> Decision:
    """A scoped caller rechecks its role. Bind the exact file on every call."""
    # A scoped report's evidence can restrict a lease, never enable an adapter operation.
    binding, evidence = checked if isinstance(checked, tuple) else (checked, None)
    permissions = TargetPermissions(lifetime=evidence)
    identity = binding.identity
    if not is_file_id(identity.profile_id):
        return Decision(binding, permissions)
    if (
        identity.owner_id != SCHEMII_CONNECTION_OWNER_ID or operation in _WRITES
        or binding.product not in {"schemer", "schemoo"}
    ):
        raise ConnectionNotFoundError("Connection was not found")
    if binding.product == "schemer" and (
        type(evidence) is not TargetPermissions or not evidence.role_id or not evidence.allow_analytics
        or operation not in (TargetOperation.INSPECT_READABLE, TargetOperation.REPORT_READ, TargetOperation.REPORT_EXPORT)
    ):
        raise ConnectionNotFoundError("Connection was not found")
    target = connections._repository.resolve_file(identity.profile_id)
    provider = connections.backends.for_target(target)
    if binding.product == "schemer":
        # Even a scoped inspection is private to an authorized report read.
        require_operation(binding.product, TargetOperation.REPORT_READ, provider.operations, managed=True)
        require_operation(binding.product, operation, provider.operations, managed=True)
    if provider.identity_for(target) != identity:
        raise TargetChangedError()
    return Decision(binding, permissions, target)


@contextmanager
def open_operation(
    connections: ConnectionService,
    operation: TargetOperation,
    check: Callable[[TargetPermissions | None], Decision],
    *,
    expected_password: SecretStr | None = None,
    check_operation: Callable[[TargetOperation, TargetPermissions], TargetBinding] | None = None,
    write_session: WriteSession | None = None,
    write: WorkingWrite | None = None,
    expected_custody: Assignment | None = None,
    deadline: float | None = None,
    cancel: ReadCancellation | None = None,
) -> Iterator[AuthorizedTarget]:
    """Only this scope resolves credentials. No metadata transaction spans admission."""
    cancel = cancel if cancel is not None else ReadCancellation()
    with cancellable_query(cancel.cancel) as check_turn:
        check_admission(deadline, cancel)
        selected = check(None)
        routed = None
        if connections.directory is not None:
            from .handoff import delivery_check
            routed = delivery_check()
            if routed:
                routed(selected.binding, selected.permissions, operation)
        identity = selected.binding.identity
        owner, key = identity.owner_id, identity.profile_id
        if not owner:
            raise TargetChangedError()
        if write is not None and (
            type(selected.file) is not ResolvedWorkingCopy or operation not in FILE_WRITES
            or selected.binding.product != "schemii" or write_session is None
        ):
            raise ConnectionNotFoundError("Working copy was not found")
        if expected_password is not None and (
            operation is not TargetOperation.TEST_CONNECTION
            or owner != selected.binding.actor_id
            or owner == SCHEMII_CONNECTION_OWNER_ID
            or identity.resource.backend != "postgresql"
        ):
            raise TargetChangedError()
        store = connections._repository
        gate = connections._lock_for(owner, key)
        lock: AbstractContextManager[None] = nullcontext()
        budget = None
        if is_file_id(key):
            if owner != SCHEMII_CONNECTION_OWNER_ID:
                raise TargetChangedError()
            budget = ReadBudget.start(deadline, cancel)
            deadline, cancel = budget.deadline, budget.cancel
            # Working copies permit concurrent optimistic readers. Only the final
            # write commit takes a short, non-waiting metadata pin.
            if is_working_id(key):
                check_turn()
            else:
                lock = gate.use(key, deadline, cancel, check_turn, file_budget=budget)
        elif operation in _WRITES:
            lock = gate.use(key, deadline, cancel, check_turn)

        def check_limits() -> None:
            if budget is None:
                check_admission(deadline, cancel)
            else:
                budget.check()

        def recheck() -> TargetBinding:
            check_limits()
            current = selected.require_current(check(selected.permissions))
            if routed:
                routed(current, selected.permissions, operation)
            check_turn()
            check_limits()
            return current

        target: ResolvedFile | ResolvedPostgresConnection
        with lock, selected.custody(connections, expected_custody) as custody:
            if budget is not None:
                if selected.file is None:
                    raise TargetChangedError()
                target = selected.file
            else:
                with (
                    nullcontext()
                    if operation in _WRITES
                    else gate.use(key, deadline, cancel, check_turn)
                ):
                    target = store.resolve(owner, key)
                if type(target) is not ResolvedPostgresConnection:
                    raise BackendUnavailableError()
                if (
                    target.id != key
                    or target.owner_id not in (None, owner)
                    or target.ownership != ownership_for_owner(owner)
                    or (target.owner_id is None and owner == SCHEMII_CONNECTION_OWNER_ID)
                ):
                    raise ConnectionNotFoundError("PostgreSQL connection was not found")
                if target.owner_id is None:
                    target = target.model_copy(update={"owner_id": owner})
                connections._target_policy.validate(target)
                if expected_password is not None:
                    # Authority can change while resolving the saved credential.
                    recheck()
                    if target.password is None or not hmac.compare_digest(
                        target.password.get_secret_value().encode("utf-8"),
                        expected_password.get_secret_value().encode("utf-8"),
                    ):
                        raise CredentialMismatchError()

            once = Lock()

            @contextmanager
            def commit_guard() -> Iterator[Callable[[], None]]:
                if (
                    type(target) is not ResolvedWorkingCopy
                    or write is None
                    or write_session is None
                    or budget is None
                    or operation not in FILE_WRITES
                    or selected.permissions.role_id is None
                    or not selected.required
                    or not selected.permissions.allows(selected.required)
                    or not once.acquire(blocking=False)
                ):
                    raise ConnectionNotFoundError("Working copy was not found")
                # Recheck product approvals before pinning. The cursor must not be
                # nested inside another metadata checkout, including on revocation.
                scope.recheck()
                with (
                    store.pin_working(target) as cursor,
                    write_session.pin_working(
                        connections._auth, cursor, selected.binding,
                        required=selected.required, role_id=selected.permissions.role_id,
                        grant_revision=selected.permissions.grant_revision,
                    ) as recheck_session,
                ):
                    budget.check()
                    if cursor is None or selected.permissions.revoked:
                        raise ConnectionNotFoundError("Working copy was not found")
                    # The grant and session are pinned on this profile cursor.
                    # Reuse it for the claim and any one-use review approval.
                    write.pin(cursor)
                    budget.check()

                    def confirm() -> None:
                        if custody is not None:
                            custody.pin(cursor, custody.file)
                        recheck_session()

                    yield confirm

            scope = OperationScope(
                selected.binding,
                operation,
                recheck,
                check_operation=(
                    (lambda required: check_operation(required, selected.permissions))
                    if check_operation is not None else None
                ),
                deadline=deadline,
                cancel=cancel,
                permissions=selected.permissions,
                permits=connections.permits,
                custody=custody,
                write=write,
                commit_guard=commit_guard
                if type(target) is ResolvedWorkingCopy
                else nullcontext,
            )
            with connections.backends.open(target, scope) as adapter:
                yield AuthorizedTarget(
                    selected.binding, operation, adapter, selected.permissions
                )
                # Never relabel a known write as a rejection after dispatch. The
                # provider owns commit diagnostics, the product owns durable status.
                if operation not in _WRITES:
                    scope.recheck()
