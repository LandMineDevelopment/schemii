"""Current session authority and narrowly scoped sign-in transactions."""

from collections.abc import Callable, Iterator
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
from functools import partial
import hashlib
from itertools import islice
import re
from time import time
from typing import TYPE_CHECKING

from schemii.common.connections.models import SCHEMII_CONNECTION_OWNER_ID, is_working_id
from schemii.common.connections.store import ConnectionNotFoundError

from .store import WORKING_FLAGS, authoring_query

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

    def _handoff_reference(self, auth: "AuthService") -> str:
        """Internal metadata key only. The pinned session still needs a live check."""
        if auth is not self._auth or not auth.enabled or auth.store.factory is None or not self._token_hash:
            raise SessionEndedError()
        return self._token_hash

    @classmethod
    def _from_handoff(cls, auth: "AuthService", reference: str) -> "WriteSession":
        """Called only with the session key returned by durable permit consumption."""
        if type(reference) is not str or not re.fullmatch("[0-9a-f]{64}", reference):
            raise SessionEndedError()
        session = cls(auth, None)
        session._token_hash = reference
        return session

    def _require_memory(self, actor: str) -> None:
        user = _memory_user(self._auth.store, self._token_hash)
        if not user or user["id"] != actor:
            raise SessionEndedError()

    def actor_on_cursor(self, cursor, *, pin: bool) -> str:
        """Use the caller's control connection for a private handoff."""
        if not self._auth.enabled or self._auth.store.factory is None or not self._token_hash:
            raise SessionEndedError()
        lock = " FOR SHARE OF a NOWAIT" if pin else ""
        cursor.execute(
            """
            SELECT s.user_id FROM metadata.auth_sessions s
            JOIN metadata.auth_accounts a ON a.user_id = s.user_id
            WHERE s.token_hash = %s AND NOT a.disabled
              AND s.expires_at > extract(epoch FROM clock_timestamp())
            """ + lock,
            (self._token_hash,),
        )
        row = cursor.fetchone()
        if row is None:
            raise SessionEndedError()
        return row["user_id"]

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

    def _grants(self, auth, actor, product, *, connection_id=None, required=(), role_id=None, cursor=None):
        """Read one initiating session and its qualifying roles atomically."""
        if auth is not self._auth or auth is None or not auth.enabled or not self._token_hash:
            raise SessionEndedError()
        store = auth.store
        if cursor is not None:
            if store.factory is None or connection_id is None:
                raise SessionEndedError()
            grant = auth.lock_authoring_grant(
                cursor, actor, connection_id, product, required=required, role_id=role_id,
            )
            if grant is None:
                return []
            self.require_on_cursor(cursor, actor, pin=True)
            return [grant]
        filters = dict(connection_id=connection_id, required=required, role_id=role_id)
        if store.factory is None:
            with store.lock:
                self._require_memory(actor)
                return store.authoring_grants(actor, product, **filters)
        query, params = authoring_query(actor, product, **filters)
        if connection_id is not None:
            query += " LIMIT 1"
        # A valid session with no qualifying role returns one empty grant.
        rows = store.query(
            """
            SELECT grants.* FROM metadata.auth_sessions s
            JOIN metadata.auth_accounts active ON active.user_id = s.user_id
            LEFT JOIN (""" + query + """) grants ON true
            WHERE s.user_id = %s AND s.token_hash = %s AND NOT active.disabled
              AND s.expires_at > extract(epoch FROM clock_timestamp())
            """,
            (*params, actor, self._token_hash),
        )
        if not rows:
            raise SessionEndedError()
        return rows if rows[0]["connection_id"] is not None else []

    def connection_access(self, auth, actor, connection_id, product, *, required=(), role_id=None, cursor=None):
        if not connection_id:
            return None
        rows = self._grants(auth, actor, product, connection_id=connection_id,
                            required=required, role_id=role_id, cursor=cursor)
        return rows[0] if rows else None

    def working_grants(self, auth: "AuthService | None", actor: str) -> dict[str, bool]:
        grants: dict[str, bool] = {}
        for row in self._grants(auth, actor, "schemii"):
            key = row["connection_id"]
            if is_working_id(key):
                grants[key] = grants.get(key, False) or row.get("allow_row_updates") is True
        return grants

    @contextmanager
    def pin_working(
        self, auth: "AuthService | None", cursor, binding: "TargetBinding",
        *, required: tuple[str, ...], role_id: str, grant_revision: int | None = None,
    ) -> Iterator[Callable[[], None]]:
        """Fence the same role and session. Time can still expire before commit."""
        actor, profile = binding.actor_id, binding.identity.profile_id
        if (not role_id or binding.product != "schemii" or not is_working_id(profile)
                or binding.identity.owner_id != SCHEMII_CONNECTION_OWNER_ID
                or not set(required).intersection(WORKING_FLAGS)):
            raise ConnectionNotFoundError("Working copy was not found")
        if auth is None or (cursor is None) != (auth.store.factory is None):
            raise SessionEndedError()
        with auth.store.lock if cursor is None else nullcontext():
            grant = self.connection_access(
                auth, actor, profile, binding.product, required=required, role_id=role_id, cursor=cursor,
            )
            if grant is None or (grant_revision is not None and grant.get("grant_revision", 0) != grant_revision):
                raise ConnectionNotFoundError("Working copy was not found")
            yield (partial(self._require_memory, actor) if cursor is None
                   else partial(self.require_on_cursor, cursor, actor, pin=False))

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
            grant = self.connection_access(self._auth, actor, binding.identity.profile_id, binding.product)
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
        from schemii.common.api.errors import ApiProblem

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
