"""Lifecycle shared by detached PostgreSQL results and transaction handles."""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime
from threading import Event, Lock, RLock
from typing import TYPE_CHECKING

from psycopg import Error

from schemii.common.backends.errors import (
    ConsoleCancelledError,
    ConsoleQueryError,
    QueryError,
)
from schemii.common.connections.access import check_admission
from schemii.common.connections.operations import TargetChangedError

from ..admission import Lease

if TYPE_CHECKING:
    from .session import ConsoleSession


class RetainedLease:
    """Keep native state and binding evidence, never an authorized scope."""

    def __init__(
        self, lease: Lease, session: ConsoleSession, *, reentrant: bool = False
    ):
        self._lease = lease
        self._binding = session._scope.binding
        self._permissions = session._scope.permissions
        self._operation = session._scope.operation
        self._namespace = session._namespace
        self._closed = False
        self._cancelled = Event()
        # Streams can resume on a different worker. Only managed transactions
        # need to reenter for rollback during an authorization failure.
        self._lock = RLock() if reentrant else Lock()
        self._dispatch_lock = Lock()

    def _authorize(self, session: ConsoleSession) -> None:
        # The caller may have waited for another page on this handle. Authorize
        # only the exact original operation on the same namespace and identity.
        if self._closed:
            raise QueryError()
        if self._namespace != session._namespace or self._permissions != session._scope.permissions:
            raise TargetChangedError()
        self._binding.require_current(session._scope.require(self._operation))
        self._check_cancelled(session)

    def _check_cancelled(self, session: ConsoleSession) -> None:
        if self._cancelled.is_set():
            raise ConsoleCancelledError()
        check_admission(session._scope.deadline, session._scope.cancel)

    @contextmanager
    def _using(self, session: ConsoleSession):
        with self._lock:
            self._authorize(session)
            with self._lease.attach(session._gateway):
                self._check_cancelled(session)
                try:
                    yield
                except ConsoleQueryError:
                    self._check_cancelled(session)
                    raise

    def activity(self, *, session: ConsoleSession, started_before: datetime) -> dict:
        # Activity has its own monitoring permit and cannot take the blocked
        # fetch lock. A terminal or revoked handle delivers no observation.
        self._authorize(session)
        state = session._gateway.console_activity(
            session._target,
            self._lease.info.backend_pid,
            started_before=started_before,
        )
        self._authorize(session)
        return state

    def cancel(self) -> None:
        # Native cancellation is independent of the query lock. No other
        # process can become the target between a metadata lookup and a signal.
        with self._dispatch_lock:
            if self._closed or self._cancelled.is_set():
                return
            self._cancelled.set()
            try:
                self._lease.cancel_safe(timeout=1.0)
            except Error:
                self._lease.close()

    def _release(self) -> None:
        with self._dispatch_lock:
            if not self._closed:
                self._closed = True
                self._lease.close()  # PostgreSQL rolls back uncommitted work.

    def close(self) -> None:
        with self._lock:
            self._release()
