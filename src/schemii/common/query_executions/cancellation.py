"""Turn-scoped cancellation. Only the provider touches a native connection."""

from contextlib import contextmanager
from contextvars import ContextVar
import logging
import threading
from collections.abc import Callable, Iterator

from schemii.common.backends.errors import ConsoleCancelledError

_current: ContextVar["_Scope | None"] = ContextVar("query_cancellation", default=None)
_log = logging.getLogger(__name__)


class _Registration:
    def __init__(self, cancel: Callable[[], None]) -> None:
        self.signal: Callable[[], None] | None = cancel
        self.lock = threading.Lock()

    def cancel(self) -> None:
        # Unregistration waits for an already-started signal before the same
        # connection can be used by another turn. Never hold the registry lock
        # during network I/O.
        with self.lock:
            if self.signal is None:
                return
            try:
                self.signal()
            except Exception:
                _log.warning("Query cancellation signal failed")

    def detach(self) -> None:
        with self.lock:
            self.signal = None


class _Scope:
    def __init__(self, owner: str, chat_id: str, turn_id: str, authorized: Callable[[], bool]):
        self.key = (owner, chat_id, turn_id)
        self.authorized = authorized
        self.stopped = threading.Event()
        self.lock = threading.Lock()
        self.registrations: set[_Registration] = set()

    def check(self) -> None:
        if self.stopped.is_set() or not self.authorized():
            raise ConsoleCancelledError()

    def cancel(self) -> None:
        self.stopped.set()
        with self.lock:
            registrations = tuple(self.registrations)
        for registration in registrations:
            registration.cancel()


class QueryCancellationRegistry:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._scopes: set[_Scope] = set()

    @contextmanager
    def scope(
        self, owner: str, chat_id: str, turn_id: str,
        is_authorized: Callable[[], bool] = lambda: True,
    ) -> Iterator[None]:
        scope = _Scope(owner, chat_id, turn_id, is_authorized)
        with self._lock:
            self._scopes.add(scope)
        token = _current.set(scope)
        try:
            scope.check()
            yield
        finally:
            _current.reset(token)
            with self._lock:
                self._scopes.discard(scope)

    def cancel(self, owner: str, chat_id: str, turn_id: str | None = None) -> None:
        with self._lock:
            scopes = tuple(scope for scope in self._scopes
                           if scope.key[:2] == (owner, chat_id)
                           and (turn_id is None or scope.key[2] == turn_id))
        for scope in scopes:
            scope.cancel()


def check_query_authority() -> None:
    """Fence subsequent statements and commits after a turn was stopped."""
    scope = _current.get()
    if scope is not None:
        scope.check()


@contextmanager
def cancellable_query(cancel: Callable[[], None]) -> Iterator[None]:
    scope = _current.get()
    if scope is None:
        yield
        return
    scope.check()
    registration = _Registration(cancel)
    with scope.lock:
        scope.registrations.add(registration)
    try:
        # Stop can precede registration (or connection acquisition).
        scope.check()
        # Only the provider knows whether COMMIT was dispatched. A late stop
        # cannot overwrite either an acknowledgement or an uncertain outcome.
        yield
    finally:
        registration.detach()
        with scope.lock:
            scope.registrations.discard(registration)
