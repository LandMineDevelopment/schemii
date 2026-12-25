"""Current session authority and narrowly scoped sign-in transactions."""

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from functools import partial
import hashlib
from itertools import islice
from time import time
from typing import TYPE_CHECKING

from schemii.common.api.errors import ApiProblem
from schemii.common.connections.models import is_working_id
from schemii.common.connections.store import ConnectionNotFoundError

if TYPE_CHECKING:
    from schemii.common.connections.operations import TargetBinding
    from .service import AuthService

SESSION_SECONDS = 12 * 60 * 60
_ACCOUNT = "a.user_id AS id, a.username, a.is_admin, a.disabled, u.display_name"
_CAPABILITIES = """
    ARRAY(
        SELECT DISTINCT jsonb_array_elements_text(r.capabilities)
        FROM metadata.auth_user_roles ur
        JOIN metadata.auth_roles r ON r.id = ur.role_id
        WHERE ur.user_id = a.user_id
    ) AS capabilities
"""
_SESSION = """
    FROM metadata.auth_sessions s
    JOIN metadata.auth_accounts a ON a.user_id = s.user_id
    JOIN metadata.users u ON u.id = a.user_id
    WHERE s.token_hash = %s AND s.expires_at > extract(epoch FROM now()) AND NOT a.disabled
"""


def public_user(user):
    return {
        key: user[key]
        for key in ("id", "username", "display_name", "is_admin", "disabled")
    }


@dataclass(frozen=True)
class SessionIdentity:
    user: dict
    capabilities: list[str]


def _token_hash(token):
    return hashlib.sha256(token.encode()).hexdigest()


def _memory_user(store, token_hash):
    session = store.state["sessions"].get(token_hash)
    if not session or session["expires_at"] <= time():
        return None
    user = store.state["users"].get(session["user_id"])
    return user if user and not user["disabled"] else None


class SessionEndedError(RuntimeError):
    """The initiating session no longer belongs to an authenticated actor."""


class WriteSession:
    """Request-local session evidence. Never retain the cookie or a cached decision."""

    __slots__ = ("_auth", "_token_hash")

    def __init__(self, auth: "AuthService", token: str | None) -> None:
        self._auth = auth
        self._token_hash = _token_hash(token) if token else None

    def _require_memory(self, actor: str) -> None:
        user = _memory_user(self._auth.store, self._token_hash)
        if not user or user["id"] != actor:
            raise SessionEndedError()

    def require_on_cursor(self, cursor, actor: str, *, pin: bool) -> None:
        # The writer already holds the account and grant locks. Do not block
        # logout while the data UPDATE waits. At commit, pin the exact session
        # and fail closed if a concurrent revocation already owns the row.
        lock = " FOR SHARE SKIP LOCKED" if pin else ""
        cursor.execute(
            """
            SELECT 1 FROM metadata.auth_sessions
            WHERE token_hash = %s AND user_id = %s
              AND expires_at > extract(epoch FROM clock_timestamp())
            """
            + lock,
            (self._token_hash, actor),
        )
        if cursor.fetchone() is None:
            raise SessionEndedError()

    def working_grants(self, auth: "AuthService | None", actor: str) -> dict[str, bool]:
        """Read the active session and qualifying roles together, including direct access."""
        if auth is not self._auth or auth is None or not auth.enabled:
            raise SessionEndedError()
        store = auth.store
        if store.factory is None:
            with store.lock:
                self._require_memory(actor)
                rows = [
                    grant for _, grant in auth.read_snapshot().authoring_grants(actor, "schemii")
                    if is_working_id(grant["connection_id"])
                ]
        else:
            query, params = auth._authoring_grant_query(actor, "schemii")
            # LEFT JOIN distinguishes an ended session from a signed-in
            # account with no working-copy grants, in a single statement.
            rows = store.query(
                """
                SELECT grants.connection_id, grants.allow_row_updates
                FROM metadata.auth_sessions s
                JOIN metadata.auth_accounts active ON active.user_id = s.user_id
                LEFT JOIN (SELECT g.connection_id, g.allow_row_updates
                """ + query + """
                    AND g.connection_id ~ '^work_'
                ) grants ON true
                WHERE s.user_id = %s AND s.token_hash = %s AND NOT active.disabled
                  AND s.expires_at > extract(epoch FROM clock_timestamp())
                """,
                (*params, actor, self._token_hash),
            )
            if not rows:
                raise SessionEndedError()
        grants: dict[str, bool] = {}
        for row in rows:
            key = row["connection_id"]
            if key is not None:
                grants[key] = grants.get(key, False) or row.get("allow_row_updates") is True
        return grants

    @contextmanager
    def pin_working(
        self, auth: "AuthService | None", cursor, binding: "TargetBinding",
    ) -> Iterator[Callable[[], None]]:
        """Pin grant and session. Time can still expire, so check again before commit."""
        if auth is not self._auth or auth is None or not auth.enabled:
            raise SessionEndedError()
        actor, profile = binding.actor_id, binding.identity.profile_id
        if cursor is None:
            if auth.store.factory is not None:
                raise SessionEndedError()
            with auth.store.lock:
                if not self.working_grants(auth, actor).get(profile):
                    raise ConnectionNotFoundError("Working copy was not found")
                yield partial(self._require_memory, actor)
            return
        if auth.store.factory is None or not auth.lock_authoring_grant(
            cursor, actor, profile, binding.product, row_updates=True,
        ):
            raise ConnectionNotFoundError("Working copy was not found")
        self.require_on_cursor(cursor, actor, pin=True)
        yield partial(self.require_on_cursor, cursor, actor, pin=False)

    @contextmanager
    def memory_write(self, binding: "TargetBinding"):
        """Serialize publication with in-memory logout and grant revocation."""
        store = self._auth.store
        if store.factory is not None:
            raise SessionEndedError()
        with store.lock:
            # Only the in-memory authority may be reentered here. Do not look
            # up the profile under this lock or check out a metadata connection.
            actor = binding.actor_id
            grant = self._auth.connection_access(
                actor, binding.identity.profile_id, binding.product
            )
            self._require_memory(actor)
            if grant is None:
                raise ConnectionNotFoundError("Managed snapshot was not found")
            yield


def _memory_identity(store, user):
    return SessionIdentity(public_user(user), store.memory_capabilities(user["id"]))


def _identity(row):
    return SessionIdentity(public_user(row), sorted(row["capabilities"]))


def resolve_session(store, token, *, with_capabilities):
    if not token:
        return None
    token_hash = _token_hash(token)
    if store.factory:
        fields = f"{_ACCOUNT}, {_CAPABILITIES}" if with_capabilities else _ACCOUNT
        rows = store.query(f"SELECT {fields} {_SESSION}", (token_hash,))
        if not rows:
            return None
        return _identity(rows[0]) if with_capabilities else public_user(rows[0])
    with store.lock:
        user = _memory_user(store, token_hash)
        if not user:
            return None
        return _memory_identity(store, user) if with_capabilities else public_user(user)


def session_status(store, token):
    token_hash = _token_hash(token)
    if store.factory:
        return store.query(
            f"""
            SELECT NOT EXISTS (SELECT 1 FROM metadata.auth_accounts) AS setup_required,
                   EXISTS (SELECT 1 {_SESSION}) AS authenticated
        """,
            (token_hash,),
        )[0]
    with store.lock:
        return dict(
            setup_required=not store.state["users"],
            authenticated=bool(_memory_user(store, token_hash)),
        )


def _next_attempt(previous, now):
    if not previous or previous["expires_at"] <= now:
        return dict(attempts=1, expires_at=now + 900)
    if previous["attempts"] >= 10:
        raise ApiProblem(
            429,
            "sign_in_rate_limited",
            "Too many sign-in attempts. Try again in 15 minutes.",
        )
    return dict(attempts=previous["attempts"] + 1, expires_at=previous["expires_at"])


def _prune_memory(records, now):
    # Fixed lifetimes put the oldest expiry first in insertion order.
    for oldest in list(islice(records, 16)):
        if records[oldest]["expires_at"] > now:
            break
        del records[oldest]


def begin_login(store, username):
    """Commit the attempt and its audit even when password verification fails."""
    if store.factory:
        with store.session_writer() as cursor:
            cursor.execute(
                """
                SELECT attempts, expires_at FROM metadata.auth_login_attempts WHERE username = %s
            """,
                (username,),
            )
            attempt = _next_attempt(cursor.fetchone(), time())
            cursor.execute(
                """
                INSERT INTO metadata.auth_login_attempts (username, attempts, expires_at)
                VALUES (%s, %s, %s) ON CONFLICT (username) DO UPDATE
                SET attempts = excluded.attempts, expires_at = excluded.expires_at
            """,
                (username, attempt["attempts"], attempt["expires_at"]),
            )
            cursor.execute(
                "INSERT INTO metadata.auth_audit(action) VALUES ('session.attempt')"
            )
            store.prune_expired(cursor)
            cursor.execute(
                """
                SELECT user_id AS id, password_hash FROM metadata.auth_accounts WHERE username = %s
            """,
                (username,),
            )
            return cursor.fetchone()
    with store.lock:
        state = store.state
        now = time()
        _prune_memory(state["attempts"], now)
        _prune_memory(state["sessions"], now)
        attempts = state["attempts"]
        previous = attempts.get(username)
        if previous and previous["expires_at"] <= now:
            del attempts[username]
        attempts[username] = _next_attempt(previous, now)
        state["audit"].append((None, "session.attempt", None))
        user = state["users"].get(store.user_ids_by_name.get(username))
        return (
            dict(id=user["id"], password_hash=user["password_hash"]) if user else None
        )


def finish_login(store, username, candidate, token):
    """Revalidate the exact account and password under the account writer lock."""
    token_hash = _token_hash(token)
    user_id = candidate["id"]
    if store.factory:
        with store.session_writer() as cursor:
            cursor.execute(
                f"""
                SELECT {_ACCOUNT}, {_CAPABILITIES}, a.password_hash
                FROM metadata.auth_accounts a JOIN metadata.users u ON u.id = a.user_id
                WHERE a.user_id = %s AND a.username = %s AND NOT a.disabled
                FOR UPDATE OF a
            """,
                (user_id, username),
            )
            row = cursor.fetchone()
            if not row or row["password_hash"] != candidate["password_hash"]:
                return None
            cursor.execute(
                "DELETE FROM metadata.auth_login_attempts WHERE username = %s",
                (username,),
            )
            cursor.execute(
                """
                INSERT INTO metadata.auth_sessions (token_hash, user_id, expires_at)
                VALUES (%s, %s, %s)
            """,
                (token_hash, user_id, time() + SESSION_SECONDS),
            )
            cursor.execute(
                """
                INSERT INTO metadata.auth_audit(actor_id, action, target_id) VALUES (%s, 'session.login', %s)
            """,
                (user_id, user_id),
            )
            return _identity(row)
    with store.lock:
        state = store.state
        user = state["users"].get(user_id)
        if (
            not user
            or user["disabled"]
            or user["username"] != username
            or user["password_hash"] != candidate["password_hash"]
        ):
            return None
        identity = _memory_identity(store, user)
        state["attempts"].pop(username, None)
        state["sessions"][token_hash] = dict(
            user_id=user_id, expires_at=time() + SESSION_SECONDS
        )
        state["audit"].append((user_id, "session.login", user_id))
        return identity


def logout(store, token):
    token_hash = _token_hash(token or "")
    if store.factory:
        with store.session_writer() as cursor:
            cursor.execute(
                "DELETE FROM metadata.auth_sessions WHERE token_hash = %s",
                (token_hash,),
            )
    else:
        with store.lock:
            store.state["sessions"].pop(token_hash, None)
