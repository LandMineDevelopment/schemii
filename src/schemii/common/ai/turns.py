"""One admission per assistant invocation, including its automatic tools."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from threading import Lock
from typing import Any
from uuid import UUID, uuid4

from schemii.common.admin_config import AiPolicy
from schemii.common.metadata.membership import MembershipLost
from schemii.common.metadata.permits import (
    PermitBusy,
    PermitLedger,
    Ticket,
    require_ticket,
)

LANE = "ai-turn"


@dataclass(frozen=True)
class Attempt:
    product: str
    actor: str
    chat: str
    turn: str
    approval: str | None = None
    id: UUID = field(default_factory=uuid4)

    def match(self, product: str, actor: str, chat: str, turn: str) -> None:
        if (self.product, self.actor, self.chat, self.turn) != (
            product,
            actor,
            chat,
            turn,
        ):
            raise MembershipLost("Assistant operation changed")

    @classmethod
    def message(cls, product: str, actor: str, chat: str, turn: str) -> Attempt:
        # Product chat documents allocate a new turn ID even for continuations.
        # Schemii reuses its logical turn and always supplies a fresh UUID.
        return cls(product, actor, chat, turn, id=UUID(hex=turn.removeprefix("turn_")))


current_attempt: ContextVar[Attempt | None] = ContextVar("ai_attempt", default=None)


class TurnOwners:
    """All products in one app share this instance. Durable admission joins the
    chat transaction. Queued work already counts. Cancellation does not free
    a slot until the local invocation has actually joined.
    """

    def __init__(self, policy: AiPolicy, factory: Callable[[], Any] | None = None):
        self.policy, self.factory = policy, factory
        self.permits: PermitLedger | None = None
        self._lock = Lock()
        self._local: dict[Attempt, UUID | None] = {}
        self._callbacks: set[UUID] = set()
        self._pending: dict[tuple[Attempt, UUID], Callable[[Any, Attempt], None]] = {}

    @contextmanager
    def _cursor(self, *, control: bool = False) -> Iterator[Any]:
        if self.factory is None:
            if self.permits:
                raise MembershipLost("Cluster turns require durable storage")
            yield None
        else:
            factory = self.permits.control if control and self.permits else self.factory
            with factory() as db, db.cursor() as cursor:
                yield cursor

    def _limit(self, total: int, personal: int) -> None:
        if total >= self.policy.maximum_concurrent_turns:
            raise PermitBusy(LANE, "deployment", self.policy.maximum_concurrent_turns)
        if personal >= self.policy.maximum_concurrent_turns_per_user:
            raise PermitBusy(
                LANE, "actor", self.policy.maximum_concurrent_turns_per_user
            )

    def reserve(self, cursor: Any, key: Attempt, provider: str) -> None:
        if cursor is None:
            if self.factory is not None or self.permits:
                raise MembershipLost("Expected the metadata writer")
            with self._lock:
                if key in self._local:
                    raise MembershipLost("Turn already admitted")
                self._limit(
                    len(self._local), sum(i.actor == key.actor for i in self._local)
                )
                self._local[key] = None
            return

        generation = None
        if self.permits:
            generation = self.permits.reserve(
                cursor, LANE, actor=key.actor, resource=provider, operation=key.id
            ).generation
        else:
            # Same lock as pre-upgrade single-server admission. No cluster
            # fallback if an app is missing its provisioned permit ledger.
            self._single(cursor)
            cursor.execute(
                "SELECT pg_advisory_xact_lock(hashtextextended('ai-turn-capacity',0))"
            )
            cursor.execute(
                """SELECT count(*) AS total, count(*) FILTER (WHERE actor=%s) AS own
                   FROM metadata.ai_attempts""",
                (key.actor,),
            )
            row = cursor.fetchone()
            self._limit(row["total"], row["own"])
        cursor.execute(
            """INSERT INTO metadata.ai_attempts(attempt,product,actor,chat_id,turn_id,approval,generation)
               VALUES (%s,%s,%s,%s,%s,%s,%s)""",
            (
                key.id,
                key.product,
                key.actor,
                key.chat,
                key.turn,
                key.approval,
                generation,
            ),
        )

    @staticmethod
    def _single(cursor: Any) -> None:
        cursor.execute(
            "SELECT 1 FROM metadata.deployment WHERE profile='single' AND phase='open' FOR SHARE"
        )
        if not cursor.fetchone():
            raise MembershipLost("Expected a single-server deployment")

    def check(self, cursor: Any, key: Attempt, *, start: UUID | None = None) -> None:
        if cursor is None:
            with self._lock:
                if key not in self._local or (self._local[key] is None) != bool(start):
                    raise MembershipLost("Turn admission ended")
                if start:
                    self._local[key] = start
            return
        if self.permits:
            if self.permits.owner.ref != self.permits.ref:
                raise MembershipLost("Assistant permit owner changed")
            self.permits.owner.guard(cursor, role="api", existing=True)
        if start:
            query = "UPDATE metadata.ai_attempts SET dispatch=%s WHERE dispatch IS NULL AND "
            tail = " RETURNING generation"
        else:
            query = "SELECT generation FROM metadata.ai_attempts WHERE dispatch IS NOT NULL AND "
            tail = " FOR SHARE"
        cursor.execute(
            query
            + """attempt=%s AND product=%s AND actor=%s AND chat_id=%s AND turn_id=%s
                   AND approval IS NOT DISTINCT FROM %s"""
            + tail,
            ((start,) if start else ())
            + (key.id, key.product, key.actor, key.chat, key.turn, key.approval),
        )
        row = cursor.fetchone()
        if not row:
            raise MembershipLost("Assistant attempt ended")
        if self.permits:
            require_ticket(
                cursor, Ticket(self.permits.ref, key.id, row["generation"]), lane=LANE
            )
        elif row["generation"] is not None:
            raise MembershipLost("Turn owner changed")

    def require(
        self, cursor: Any, product: str, actor: str, chat: str, turn: str
    ) -> Attempt:
        key = current_attempt.get()
        if key is None:
            raise MembershipLost("No assistant attempt")
        key.match(product, actor, chat, turn)
        self.check(cursor, key)
        return key

    def verify(self, key: Attempt) -> None:
        with self._cursor() as cursor:
            self.check(cursor, key)

    def active(self, key: Attempt | None) -> bool:
        if key is None:
            return False
        try:
            self.verify(key)
        except MembershipLost:
            return False
        return True

    @contextmanager
    def callback(self, key: Attempt) -> Iterator[None]:
        """Own local state through checkout, execution and cleanup, even on failure."""
        with self._lock:
            if key.id in self._callbacks:
                raise MembershipLost("Duplicate assistant callback")
            self._callbacks.add(key.id)
        try:
            yield
        finally:
            with self._lock:
                self._callbacks.remove(key.id)

    @contextmanager
    def run(
        self,
        key: Attempt,
        settle: Callable[[Any, Attempt], None],
        *,
        provider: str | None = None,
    ) -> Iterator[None]:
        # Only explicit human approval gets a new standalone invocation.
        # Automatic tools must consume the currently running turn.
        parent = current_attempt.get()
        if parent:
            parent.match(key.product, key.actor, key.chat, key.turn)
            if not key.approval or parent.approval:
                raise MembershipLost("Invalid nested invocation")
            self.verify(parent)
            yield
            return
        dispatch = uuid4()
        try:
            with self._cursor() as cursor:
                if key.approval:
                    if not provider:
                        raise MembershipLost("Approval provider required")
                    self.reserve(cursor, key, provider)
                self.check(cursor, key, start=dispatch)
            token = current_attempt.set(key)
            try:
                yield
            finally:
                current_attempt.reset(token)
        finally:
            try:
                self._joined(key, dispatch, settle)
            except MembershipLost:
                raise
            except Exception:
                # The call ended, but its cleanup transaction did not acknowledge.
                # Keep only the local proof of completion, never the invocation.
                with self._lock:
                    self._pending[key, dispatch] = settle
                raise

    def settle_pending(self) -> None:
        with self._lock:
            pending = self._pending.copy()
        for (key, dispatch), settle in pending.items():
            try:
                self._joined(key, dispatch, settle)
            except MembershipLost:
                # Recovery belongs to the new owner.
                pass
            with self._lock:
                self._pending.pop((key, dispatch), None)

    def _joined(
        self, key: Attempt, dispatch: UUID, settle: Callable[[Any, Attempt], None]
    ) -> None:
        with self._cursor(control=True) as cursor:
            if cursor is None:
                with self._lock:
                    if self._local.get(key) != dispatch:
                        return
                settle(None, key)
                with self._lock:
                    self._local.pop(key, None)
                return
            # A failed checkout can only retire an undispatched attempt. A lost
            # acknowledgement can also retire this invocation's own dispatch.
            if self.permits:
                self.permits.owner.guard(cursor, role="api", existing=True)
            else:
                self._single(cursor)
            cursor.execute(
                """DELETE FROM metadata.ai_attempts
                   WHERE attempt=%s AND product=%s AND actor=%s AND chat_id=%s AND turn_id=%s
                     AND approval IS NOT DISTINCT FROM %s AND (dispatch IS NULL OR dispatch=%s)
                   RETURNING generation""",
                (
                    key.id,
                    key.product,
                    key.actor,
                    key.chat,
                    key.turn,
                    key.approval,
                    dispatch,
                ),
            )
            row = cursor.fetchone()
            if not row:
                return
            generation = row["generation"]
            if self.permits:
                require_ticket(
                    cursor, Ticket(self.permits.ref, key.id, generation), lane=LANE
                )
            elif generation is not None:
                raise MembershipLost("Turn owner changed")
            settle(cursor, key)
            if self.permits:
                # An interrupted transport never proves native termination.
                cursor.execute(
                    """UPDATE metadata.pi_calls SET stopping=true,next_probe=clock_timestamp()
                         WHERE parent=%s AND NOT joined""",
                    (key.id,),
                )
                confirmed = cursor.rowcount == 0
                if not self.permits.finish_in(
                    cursor,
                    Ticket(self.permits.ref, key.id, generation),
                    confirmed=confirmed,
                ):
                    raise MembershipLost("Assistant capacity owner changed")

    def interrupted(self, cursor: Any, product: str) -> list[Attempt]:
        """Remove only expired dispatch identities in the same repair transaction.
        Stranded provider capacity still needs positive termination evidence.
        """
        if not self.permits:
            self._single(cursor)
            cursor.execute(
                "DELETE FROM metadata.ai_attempts WHERE product=%s", (product,)
            )
            return []
        self.permits.owner.guard(cursor, role="api")
        cursor.execute(
            """
            SELECT x.*,g.incarnation FROM metadata.ai_attempts x
              LEFT JOIN metadata.permit_grants g
                ON g.operation=x.attempt AND g.generation=x.generation
             WHERE x.product=%s AND x.generation IS NOT NULL AND NOT EXISTS (
                SELECT 1 FROM metadata.app_members m
                 WHERE m.incarnation=g.incarnation AND m.state IN ('ready','draining')
                   AND m.expires_at>clock_timestamp()
            ) ORDER BY x.attempt LIMIT 64 FOR UPDATE OF x SKIP LOCKED
            """,
            (product,),
        )
        result = []
        for row in cursor.fetchall():
            # A renewal may have held the row when the first statement observed
            # an old expiry. Lock it before relying on the final database time.
            cursor.execute(
                """
                SELECT expires_at>clock_timestamp() AND state IN ('ready','draining') AS live
                  FROM metadata.app_members WHERE incarnation=%s FOR SHARE
            """,
                (row["incarnation"],),
            )
            member = cursor.fetchone()
            if member and member["live"]:
                continue
            cursor.execute(
                "DELETE FROM metadata.ai_attempts WHERE attempt=%s", (row["attempt"],)
            )
            cursor.execute(
                """UPDATE metadata.pi_calls SET stopping=true,next_probe=clock_timestamp()
                     WHERE parent=%s AND NOT joined""",
                (row["attempt"],),
            )
            result.append(
                Attempt(
                    product,
                    row["actor"],
                    row["chat_id"],
                    row["turn_id"],
                    row["approval"],
                    row["attempt"],
                )
            )
        return result
