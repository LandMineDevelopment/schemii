"""Turn-scoped cancellation. Only the provider touches a native connection."""

from contextlib import contextmanager
from contextvars import ContextVar
import logging
import threading
from collections.abc import Callable, Iterator

from fastapi import Request

from schemii.common.auth.service import COOKIE, AuthService
from schemii.common.auth.sessions import WriteSession
from schemii.common.backends.errors import ConsoleCancelledError

from .errors import ConsoleServiceError

_current: ContextVar["_Scope | None"] = ContextVar("query_cancellation", default=None)
_authorizing: ContextVar["_Scope | None"] = ContextVar("query_approval", default=None)
_log = logging.getLogger(__name__)


class WorkerSession:
    """Request-local only. Working copies require the same login on the grant query."""

    __slots__ = ("_auth", "_owner", "_token", "write_session")

    def __init__(self, auth: AuthService, owner_id: str, token: str | None) -> None:
        self._auth = auth
        self._owner = owner_id
        self._token = token
        self.write_session = WriteSession(auth, token)

    def __call__(self) -> None:
        user = self._auth.resolve(self._token)
        if not user or user.get("disabled") or user.get("id") != self._owner:
            raise ConsoleServiceError(403, "console_session_revoked", "Your sign-in session ended. Sign in again.")


def worker_session_check(request: Request, owner_id: str) -> WorkerSession | None:
    """Bind only this request's work to its login, never a retained receipt."""
    auth = request.app.state.auth
    return WorkerSession(auth, owner_id, request.cookies.get(COOKIE)) if auth.enabled else None


class _Registration:
    def __init__(self, cancel: Callable[[], None]) -> None:
        self.signal: Callable[[], None] | None = cancel
        self.lock = threading.Lock()
        self.users = 0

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
        self.registrations: dict[Callable[[], None], _Registration] = {}

    def check_stop(self) -> None:
        if self.stopped.is_set():
            raise ConsoleCancelledError()

    def check(self) -> None:
        self.check_stop()
        if _authorizing.get() is self:
            raise ConsoleCancelledError()
        current = _current.set(self)
        token = _authorizing.set(self)
        try:
            if not self.authorized():
                raise ConsoleCancelledError()
            self.check_stop()
        finally:
            _authorizing.reset(token)
            _current.reset(current)

    def cancel(self) -> None:
        self.stopped.set()
        with self.lock:
            registrations = tuple(self.registrations.values())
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


def check_query_stop() -> None:
    """A caller already holding the metadata cursor must not check out another."""
    scope = _current.get()
    if scope is not None:
        scope.check_stop()


@contextmanager
def cancellable_query(
    cancel: Callable[[], None], *, validation: bool = False,
) -> Iterator[Callable[[], None]]:
    """Register before the first lookup. Carry the exact turn check to any worker."""
    scope = _current.get()
    if scope is None:
        yield check_query_authority
        return
    # An approval may itself verify target grants. Only that nested validation
    # can omit a recursive call to the same approval. It still observes Stop.
    check = scope.check_stop if validation and _authorizing.get() is scope else scope.check
    with scope.lock:
        registration = scope.registrations.get(cancel)
        if registration is None:
            registration = scope.registrations[cancel] = _Registration(cancel)
        registration.users += 1
    try:
        # Stop can precede registration (or connection acquisition).
        check()
        # Only the provider knows whether COMMIT was dispatched. A late stop
        # cannot overwrite either an acknowledgement or an uncertain outcome.
        yield check
    finally:
        with scope.lock:
            registration.users -= 1
            last = registration.users == 0
            if last:
                del scope.registrations[cancel]
        if last:
            registration.detach()
