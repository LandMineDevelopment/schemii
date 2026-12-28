"""Bound native sessions to fresh operation authority and a shared admission limit."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import replace
from threading import Condition, Lock, Timer, TIMEOUT_MAX
import time
from typing import TYPE_CHECKING, Any

from schemii.common.admin_config import AdminConfig
from schemii.common.backends.budgets import ReadCancellation
from schemii.common.backends.errors import (
    ConnectionCapacityError,
    ConnectionError,
    DriverUnavailableError,
)
from schemii.common.connections.access import check_admission
from schemii.common.connections.admission import Claims
from schemii.common.connections.models import (
    MAX_CONNECT_TIMEOUT_SECONDS,
    ResolvedPostgresConnection,
)
from schemii.common.connections.operations import OperationScope, TargetChangedError

if TYPE_CHECKING:
    from schemii.common.backends.registry import Reclaimer

    from .gateway import PsycopgPostgresGateway


def cancellation(scope: OperationScope) -> ReadCancellation:
    """Only a bound PostgreSQL operation supplies an interruptible lease."""
    if scope.cancel is None:
        raise TargetChangedError()
    return scope.cancel


@contextmanager
def operation(parent: OperationScope) -> Iterator[OperationScope]:
    """Expire each session separately, sharing the caller's registered stop."""
    scope = replace(parent, check=parent.recheck)
    try:
        scope.recheck()
        yield scope
    finally:
        scope.close()


class _ConnectionCapacity:
    """Process-local admission control; PostgreSQL remains the pool authority."""

    def __init__(self, maximum_total: int, maximum_per_identity: int) -> None:
        self._maximum_total = maximum_total
        self._maximum_per_identity = maximum_per_identity
        self._total = 0
        self._connected = 0
        self._by_identity: dict[str, int] = {}
        self._retained_total = 0
        self._retained_by_identity: dict[str, int] = {}
        self._condition = Condition()

    def acquire(
        self,
        identity: str,
        timeout: float,
        scope: OperationScope,
        *,
        retained: bool = False,
    ) -> tuple[str, int, int] | None:
        deadline = time.monotonic() + timeout
        with self._condition:
            while True:
                check_admission(scope.deadline, scope.cancel)
                identity_count = self._by_identity.get(identity, 0)
                retained_identity = self._retained_by_identity.get(identity, 0)
                # All long-lived session types share this quota. Keep one of
                # the existing slots for catalog, validation and ordinary work.
                retained_per_identity = max(1, self._maximum_per_identity - 1)
                retained_total = max(1, self._maximum_total - 1)
                reached = None
                if identity_count >= self._maximum_per_identity:
                    reached = (
                        "postgres.connections.maximum_per_identity",
                        self._maximum_per_identity,
                        identity_count,
                    )
                elif self._total >= self._maximum_total:
                    reached = (
                        "postgres.connections.maximum_total",
                        self._maximum_total,
                        self._total,
                    )
                elif retained and retained_identity >= retained_per_identity:
                    reached = (
                        "postgres.connections.maximum_per_identity",
                        retained_per_identity,
                        retained_identity,
                    )
                elif retained and self._retained_total >= retained_total:
                    reached = (
                        "postgres.connections.maximum_total",
                        retained_total,
                        self._retained_total,
                    )
                if reached is None:
                    self._total += 1
                    self._by_identity[identity] = identity_count + 1
                    if retained:
                        self._retained_total += 1
                        self._retained_by_identity[identity] = retained_identity + 1
                    return None
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return reached
                self._condition.wait(min(remaining, 0.05))

    def snapshot(self) -> dict[str, int]:
        """Count reservations separately from established native connections."""
        with self._condition:
            return {
                "permits": self._total,
                "retainedPermits": self._retained_total,
                "ordinaryPermits": self._total - self._retained_total,
                "connections": self._connected,
                "maximum": self._maximum_total,
                "maximumPerProfileRevision": self._maximum_per_identity,
            }

    def connected(self) -> None:
        with self._condition:
            self._connected += 1

    def release(
        self, identity: str, *, retained: bool = False, connected: bool = False
    ) -> None:
        with self._condition:
            count = self._by_identity.get(identity, 0)
            if count <= 0:
                return
            self._total -= 1
            if connected:
                self._connected -= 1
            if count == 1:
                self._by_identity.pop(identity, None)
            else:
                self._by_identity[identity] = count - 1
            if retained:
                self._retained_total -= 1
                retained_count = self._retained_by_identity.get(identity, 0)
                if retained_count <= 1:
                    self._retained_by_identity.pop(identity, None)
                else:
                    self._retained_by_identity[identity] = retained_count - 1
            self._condition.notify_all()


class Lease:
    """A native connection keeps capacity through detach, never request authority."""

    def __init__(
        self,
        connection: Any,
        runtime: PostgresRuntime,
        capacity: _ConnectionCapacity,
        identity: str,
        scope: OperationScope,
        retained: bool,
        claims: Claims | None,
    ) -> None:
        self._connection = connection
        self._claims = claims
        self._uncertain = False
        self._capacity = capacity
        self._identity = identity
        self._binding = scope.binding
        self._operation = scope.operation
        self._retained = retained
        self._runtime = runtime
        self._guard = Lock()
        self._closed = False
        self._scope: OperationScope | None = None
        self._hooks = ExitStack()

    def __getattr__(self, name: str) -> Any:
        return getattr(self._connection, name)

    def check_access(self) -> None:
        scope = self._scope
        if scope is None or self._closed:
            raise TargetChangedError()
        scope.recheck()

    def _interrupt(self) -> None:
        # ReadCancellation serializes this signal against detach and close.
        try:
            self._connection.cancel_safe(timeout=1.0)
        except Exception:
            # The sticky stop still fences dispatch, commit and delivery.
            self._uncertain = True
            if not self._connection.closed:
                self._connection.close()

    def bind(self, gateway: PsycopgPostgresGateway) -> None:
        scope = gateway.scope
        self._binding.require_current(scope.binding)
        if (
            scope.operation is not self._operation
            or gateway._runtime is not self._runtime
        ):
            raise TargetChangedError()
        with self._guard:
            if self._closed or self._scope is not None or gateway.active is not None:
                raise TargetChangedError()
            with ExitStack() as hooks:
                signal = cancellation(scope)
                hooks.enter_context(signal.attach(self._interrupt))
                if (
                    scope.deadline is not None
                    and scope.deadline - time.monotonic() < TIMEOUT_MAX
                ):
                    timer = Timer(
                        max(0, scope.deadline - time.monotonic()), signal.cancel
                    )
                    timer.daemon = True
                    timer.start()
                    # ExitStack cancels, joins an in-flight callback, then
                    # detaches the interrupt before this lease can be reused.
                    hooks.callback(timer.join)
                    hooks.callback(timer.cancel)
                gateway.active = self
                hooks.callback(setattr, gateway, "active", None)
                self._scope = scope
                self._hooks = hooks.pop_all()

    @contextmanager
    def attach(self, gateway: PsycopgPostgresGateway) -> Iterator[None]:
        """Rebind one retained action to a fresh, same-actor operation."""
        self.bind(gateway)
        try:
            self.check_access()
            yield
        finally:
            self.detach()

    def detach(self) -> None:
        with self._guard:
            self._scope = None
            self._hooks.close()

    def close(self) -> None:
        with self._guard:
            if self._closed:
                return
            self._closed = True
        confirmed = False
        try:
            try:
                self.detach()
            finally:
                # psycopg close discards any uncommitted transaction.
                broken = self._claims is not None and self._connection.broken
                self._connection.close()
                confirmed = not broken and not self._uncertain
        finally:
            self._capacity.release(
                self._identity, retained=self._retained, connected=True
            )
            self._runtime.remove(self)
            if self._claims is not None:
                self._claims.close(confirmed)


class PostgresRuntime:
    """Process-local admission and teardown shared by all bound gateways."""

    def __init__(self, config: AdminConfig) -> None:
        self.config = config
        limits = config.postgres_connections
        self._ordinary = _ConnectionCapacity(
            limits.maximum_total, limits.maximum_per_identity
        )
        self._monitor = _ConnectionCapacity(2, 1)
        self._reclaimers: list[Reclaimer] = []
        self._lock = Lock()
        self._leases: set[Lease] = set()
        self._closed = False

    def observation_snapshot(self) -> dict[str, dict[str, int]]:
        # Native cancellation uses the active connection, no control pool.
        return {
            "ordinary": self._ordinary.snapshot(),
            "monitoring": self._monitor.snapshot(),
            "control": dict.fromkeys(self._monitor.snapshot(), 0),
        }

    def register_retained_connection_reclaimer(self, reclaimer: Reclaimer) -> None:
        if reclaimer not in self._reclaimers:
            self._reclaimers.append(reclaimer)

    def remove(self, lease: Lease) -> None:
        with self._lock:
            self._leases.discard(lease)

    def close(self) -> None:
        with self._lock:
            self._closed = True
            leases = tuple(self._leases)
            self._reclaimers.clear()
        with ExitStack() as cleanup:
            for lease in leases:
                cleanup.callback(lease.close)

    def connect(
        self,
        gateway: PsycopgPostgresGateway,
        target: ResolvedPostgresConnection,
        *,
        monitoring: bool = False,
        retained: bool = False,
    ) -> Lease:
        scope = gateway.scope
        scope.recheck()
        if self._closed:
            raise ConnectionError()
        capacity = self._monitor if monitoring else self._ordinary
        identity = f"{target.id}:{target.revision}"
        reached = capacity.acquire(identity, 0, scope, retained=retained)
        # Only reclaim idle, replayable managed cursors, outside the capacity lock.
        while reached and retained and self._reclaimers:
            if not any(
                reclaimer(
                    target.id,
                    target.revision,
                    reached[0] == "postgres.connections.maximum_total",
                )
                for reclaimer in tuple(self._reclaimers)
            ):
                break
            reached = capacity.acquire(identity, 0, scope, retained=True)
        if reached:
            timeout = (
                0.05
                if monitoring
                else self.config.postgres_connections.acquire_timeout_seconds
            )
            reached = capacity.acquire(identity, timeout, scope, retained=retained)
        if reached:
            scope.recheck()
            raise ConnectionCapacityError(*reached)
        claims = None
        try:
            scope.recheck()
            if scope.permits is not None:
                lanes: tuple[str, ...] = ("monitor",) if monitoring else ("target",)
                if retained:
                    lanes += ("retained",)
                claims = Claims(scope.permits, scope.binding, *lanes)
                scope.recheck()
            connection = _open(target, monitoring)
        except BaseException:
            capacity.release(identity, retained=retained)
            if claims is not None:
                claims.close()
            raise
        capacity.connected()
        lease = Lease(connection, self, capacity, identity, scope, retained, claims)
        try:
            with self._lock:
                if self._closed:
                    raise ConnectionError()
                self._leases.add(lease)
            lease.bind(gateway)
            lease.check_access()
            return lease
        except BaseException:
            lease.close()
            raise


def _open(target: ResolvedPostgresConnection, monitoring: bool):
    try:
        import psycopg
        from psycopg.rows import dict_row
    except ImportError:
        raise DriverUnavailableError() from None

    timeout = min(
        2 if monitoring else MAX_CONNECT_TIMEOUT_SECONDS, target.connect_timeout
    )
    try:
        return psycopg.connect(
            host=target.host,
            port=target.port,
            dbname=target.database,
            user=target.username,
            sslmode=target.ssl_mode.value,
            connect_timeout=timeout,
            application_name="schemii",
            password=target.password.get_secret_value()
            if target.password is not None
            else None,
            row_factory=dict_row,
        )
    except Exception:
        raise ConnectionError() from None
