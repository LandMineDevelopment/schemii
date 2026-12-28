"""On-demand, transactionally acquired resource slots for one deployment."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from hashlib import sha256
from typing import Any, Literal, Protocol
from uuid import UUID, uuid4

from psycopg.errors import LockNotAvailable

from schemii.common.errors import MetadataCapacityError, MetadataStorageUnavailableError

from .database import METADATA_FAILURES, MetadataConnectionFactory
from .membership import MemberRef, MembershipLost
from .locations import publish


class Owner(Protocol):
    @property
    def live(self) -> bool: ...

    @property
    def ref(self) -> MemberRef | None: ...

    def guard(
        self, cursor: Any, *, role: str | None = None, existing: bool = False
    ) -> None: ...


class PermitBusy(MetadataCapacityError):
    def __init__(self, lane: str, kind: str, limit: int):
        self.lane, self.kind, self.limit = lane, kind, limit
        super().__init__("Shared capacity is busy. Try again shortly.")


@dataclass(frozen=True)
class Limits:
    deployment: int | None = None
    actor: int | None = None
    resource: int | None = None

    def __post_init__(self) -> None:
        configured = [v for v in vars(self).values() if v is not None]
        if not configured or any(type(n) is not int or n < 0 for n in configured):
            raise ValueError("Expected at least one nonnegative limit")

    def subjects(
        self, actor: str | None, resource: str | None
    ) -> Iterator[tuple[str, bytes, int]]:
        # Every consumer takes dimensions in this same order.
        for kind, key in (
            ("deployment", "all"),
            ("actor", actor),
            ("resource", resource),
        ):
            limit = getattr(self, kind)
            if limit is not None:
                if not key:
                    raise MetadataStorageUnavailableError("Missing capacity subject")
                yield kind, sha256(key.encode()).digest(), limit


@dataclass(frozen=True)
class Ticket:
    owner: MemberRef
    operation: UUID
    generation: UUID

    def key(self) -> tuple[UUID, UUID, UUID, int, UUID, UUID]:
        m = self.owner
        return (
            self.operation,
            self.generation,
            m.deployment_id,
            m.epoch,
            m.route_id,
            m.incarnation,
        )


@dataclass(frozen=True)
class Termination:
    ticket: Ticket
    reason: Literal["terminated", "fenced", "reconciled"]


_MATCH = """
    g.operation = %s AND g.generation = %s AND g.deployment_id = %s
    AND g.epoch = %s AND g.route_id = %s AND g.incarnation = %s
"""
_STRANDED = """
    (g.blocked OR NOT EXISTS (
        SELECT FROM metadata.app_members m
         WHERE m.route_id = g.route_id AND m.epoch = g.epoch
           AND m.incarnation = g.incarnation AND m.state IN ('ready','draining')
           AND m.expires_at > clock_timestamp()
    ))
"""


def require_ticket(cursor: Any, ticket: Ticket, *, lane: str | None = None) -> None:
    """After guarding the owner, pin a generation for this short transaction."""
    cursor.execute(
        "SELECT 1 FROM metadata.permit_grants g WHERE "
        + _MATCH
        + " AND NOT g.blocked AND (%s::text IS NULL OR g.lane=%s) FOR SHARE",
        (*ticket.key(), lane, lane),
    )
    if not cursor.fetchone():
        raise MembershipLost("Resource permit ended")


def _take(
    cursor: Any, lane: str, kind: str, key: bytes, limit: int, generation: UUID
) -> None:
    if not limit:
        raise PermitBusy(lane, kind, 0)
    args = dict(lane=lane, kind=kind, key=key, limit=limit, generation=generation)
    cursor.execute(
        """
        SELECT (
            SELECT slot FROM metadata.permit_slots
             WHERE lane=%(lane)s AND kind=%(kind)s AND subject=%(key)s
             ORDER BY slot DESC LIMIT 1
        ) AS size, EXISTS (
            SELECT FROM metadata.permit_slots
             WHERE lane=%(lane)s AND kind=%(kind)s AND subject=%(key)s
               AND slot>%(limit)s AND generation IS NOT NULL
        ) AS overflow
    """,
        args,
    )
    row = cursor.fetchone()
    if (row["size"] or 0) < limit:
        cursor.execute(
            """
            INSERT INTO metadata.permit_slots(lane,kind,subject,slot)
            SELECT %(lane)s, %(kind)s, %(key)s, i
              FROM generate_series(%(first)s::integer, %(limit)s::integer) AS slots(i)
            ON CONFLICT DO NOTHING
        """,
            dict(args, first=(row["size"] or 0) + 1),
        )
    elif row["overflow"]:
        # A reduction never revokes a holder. Fill holes from above the new
        # ceiling before admitting anybody, even if a low slot freed first.
        cursor.execute(
            """
            SELECT slot FROM metadata.permit_slots
             WHERE lane=%(lane)s AND kind=%(kind)s AND subject=%(key)s
             ORDER BY slot FOR UPDATE NOWAIT
        """,
            args,
        )
        cursor.execute(
            """
            WITH packed AS MATERIALIZED (
                SELECT generation, row_number() OVER (ORDER BY generation IS NULL, slot) AS slot
                  FROM metadata.permit_slots
                 WHERE lane=%(lane)s AND kind=%(kind)s AND subject=%(key)s
            )
            UPDATE metadata.permit_slots s SET generation=p.generation FROM packed p
             WHERE s.lane=%(lane)s AND s.kind=%(kind)s AND s.subject=%(key)s
               AND s.slot=p.slot AND s.generation IS DISTINCT FROM p.generation
        """,
            args,
        )
    cursor.execute(
        """
        WITH available AS (
            SELECT slot FROM metadata.permit_slots
             WHERE lane=%(lane)s AND kind=%(kind)s AND subject=%(key)s
               AND slot <= %(limit)s AND generation IS NULL
             ORDER BY slot LIMIT 1 FOR UPDATE SKIP LOCKED
        )
        UPDATE metadata.permit_slots SET generation=%(generation)s
         WHERE lane=%(lane)s AND kind=%(kind)s AND subject=%(key)s
           AND slot=(SELECT slot FROM available) AND generation IS NULL
    """,
        args,
    )
    if cursor.rowcount != 1:
        raise PermitBusy(lane, kind, limit)


class PermitLedger:
    """Use ordinary connections for admission, reserved ones for cleanup.

    The member heartbeat renews all its generations together. Expiry only
    strands those generations. It never frees a slot.
    """

    def __init__(
        self,
        owner: Owner,
        ordinary: MetadataConnectionFactory,
        control: MetadataConnectionFactory,
        *,
        role: str = "api",
    ):
        if owner.ref is None:
            raise MembershipLost("No serving incarnation")
        self.owner, self.ref, self.role = owner, owner.ref, role
        self.ordinary, self.control = ordinary, control

    @contextmanager
    def _transaction(
        self, *, existing: bool = False, admin: bool = False, control: bool = False
    ) -> Iterator[Any]:
        factory = self.control if existing or admin or control else self.ordinary
        role = "capacity" if admin else self.role
        try:
            with factory() as db, db.cursor() as cursor:
                if self.owner.ref != self.ref:
                    raise MembershipLost("Permit owner changed")
                cursor.execute("SET LOCAL lock_timeout = '200ms'")
                if existing or admin:
                    self.owner.guard(cursor, role=role, existing=existing)
                yield cursor
                if existing or admin:
                    self.owner.guard(cursor, role=role, existing=existing)
        except LockNotAvailable as error:
            raise MetadataCapacityError("Shared capacity is busy") from error
        except MetadataStorageUnavailableError:
            raise
        except METADATA_FAILURES as error:
            raise MetadataStorageUnavailableError(
                "Shared capacity unavailable"
            ) from error

    def require_live(self) -> None:
        """A local fence for hot checkpoints. Admission always pins membership."""
        if self.owner.ref != self.ref or not self.owner.live:
            raise MembershipLost("Permit owner changed")

    def configure(self, lane: str, limits: Limits, *, expected_revision: int) -> None:
        """Only a trusted capacity role can provision or resize a class."""
        with self._transaction(admin=True) as cursor:
            params = (lane, limits.deployment, limits.actor, limits.resource)
            if expected_revision == 0:
                cursor.execute(
                    """
                    INSERT INTO metadata.permit_policy(lane,revision,deployment,actor,resource)
                    VALUES (%s,1,%s,%s,%s) ON CONFLICT DO NOTHING
                """,
                    params,
                )
            else:
                # Changing which dimensions are enabled requires a drained
                # operation class. Existing tickets may not have those slots.
                cursor.execute(
                    """
                    SELECT deployment,actor,resource FROM metadata.permit_policy
                     WHERE lane=%s AND revision=%s FOR UPDATE
                """,
                    (lane, expected_revision),
                )
                prior = cursor.fetchone()
                if not prior:
                    raise MembershipLost("Capacity policy changed")
                if any(
                    (value is None) != (prior[key] is None)
                    for key, value in vars(limits).items()
                ):
                    cursor.execute(
                        "SELECT 1 FROM metadata.permit_grants WHERE lane=%s LIMIT 1",
                        (lane,),
                    )
                    if cursor.fetchone():
                        raise MetadataCapacityError("Drain the resource class first")
                cursor.execute(
                    """
                    UPDATE metadata.permit_policy SET revision=revision+1,
                      deployment=%s,actor=%s,resource=%s WHERE lane=%s AND revision=%s
                """,
                    (*params[1:], lane, expected_revision),
                )
            if cursor.rowcount != 1:
                raise MembershipLost("Capacity policy changed")

    def acquire(
        self,
        lane: str,
        *,
        actor: str | None = None,
        resource: str | None = None,
        operation: UUID | None = None,
    ) -> Ticket:
        with self._transaction(control=lane == "monitor") as cursor:
            ticket = self.reserve(
                cursor, lane, actor=actor, resource=resource, operation=operation
            )
            if lane == "retained":
                publish(cursor, actor, ticket.generation)
            return ticket

    def reserve(
        self,
        cursor: Any,
        lane: str,
        *,
        actor: str | None = None,
        resource: str | None = None,
        operation: UUID | None = None,
    ) -> Ticket:
        """Participate in an enclosing claim. Roll back the claim on any refusal."""
        if self.owner.ref != self.ref:
            raise MembershipLost("Permit owner changed")
        self.owner.guard(cursor, role=self.role)
        ticket = Ticket(self.ref, operation or uuid4(), uuid4())
        cursor.execute(
            """
            SELECT deployment,actor,resource FROM metadata.permit_policy
             WHERE lane=%s FOR SHARE
        """,
            (lane,),
        )
        policy = cursor.fetchone()
        if not policy:
            raise MetadataStorageUnavailableError("Shared capacity is not configured")
        cursor.execute(
            """
            INSERT INTO metadata.permit_grants(operation,generation,deployment_id,epoch,route_id,incarnation,lane)
            VALUES (%s,%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING
        """,
            (*ticket.key(), lane),
        )
        if cursor.rowcount != 1:
            raise MembershipLost("Operation already admitted")
        for kind, key, limit in Limits(**policy).subjects(actor, resource):
            _take(cursor, lane, kind, key, limit, ticket.generation)
        self.owner.guard(cursor, role=self.role)
        return ticket

    def check(self, ticket: Ticket) -> None:
        if ticket.owner != self.ref:
            raise MembershipLost("Permit owner changed")
        with self._transaction(existing=True) as cursor:
            require_ticket(cursor, ticket)

    def finish(self, ticket: Ticket, *, confirmed: bool) -> bool:
        """Call once native work has joined. An ambiguous close keeps all slots."""
        if ticket.owner != self.ref:
            raise MembershipLost("Permit owner changed")
        with self._transaction(existing=True) as cursor:
            return self.finish_in(cursor, ticket, confirmed=confirmed)

    def finish_in(self, cursor: Any, ticket: Ticket, *, confirmed: bool) -> bool:
        """Close the exact permit atomically with a durable result publication."""
        if ticket.owner != self.ref:
            raise MembershipLost("Permit owner changed")
        self.owner.guard(cursor, role=self.role, existing=True)
        if confirmed is True:
            cursor.execute(
                "DELETE FROM metadata.permit_grants g WHERE "
                + _MATCH
                + " AND NOT blocked",
                ticket.key(),
            )
        else:
            cursor.execute(
                "UPDATE metadata.permit_grants g SET blocked=true WHERE "
                + _MATCH
                + " AND NOT blocked",
                ticket.key(),
            )
        return cursor.rowcount == 1

    def settle_in(
        self,
        cursor: Any,
        lane: str,
        operation: UUID,
        generation: UUID,
        *,
        disposition: Literal["fenced", "uncertain", "reconciled"],
    ) -> None:
        """Settle a durable application's exact operation inside its fenced receipt transaction.

        The caller must have won the pre-dispatch CAS or supplied matching
        provider evidence. An unresolved dispatch retains every slot.
        """
        self.require_live()
        if lane != self.role:
            raise MembershipLost("Wrong permit class")
        role = "api" if disposition == "reconciled" else self.role
        self.owner.guard(cursor, role=role, existing=role == "api")
        predicate = """ WHERE lane=%s AND operation=%s AND generation=%s
                         AND deployment_id=%s AND epoch<=%s"""
        params = (lane, operation, generation, self.ref.deployment_id, self.ref.epoch)
        if disposition == "uncertain":
            cursor.execute(
                "UPDATE metadata.permit_grants SET blocked=true" + predicate, params
            )
        elif disposition in ("fenced", "reconciled"):
            cursor.execute(
                "DELETE FROM metadata.permit_grants" + predicate + " AND blocked=%s",
                (*params, disposition == "reconciled"),
            )
        else:
            raise ValueError("Invalid permit disposition")
        if cursor.rowcount != 1:
            raise MembershipLost("Operation generation changed")
        self.owner.guard(cursor, role=role, existing=role == "api")

    def stranded(
        self, lane: str, *, after: UUID | None = None, limit: int = 64
    ) -> list[Ticket]:
        if not 1 <= limit <= 256:
            raise ValueError("Use a bounded page")
        with self._transaction(admin=True) as cursor:
            cursor.execute(
                """
                SELECT g.* FROM metadata.permit_grants g
                 WHERE g.lane=%s AND (%s::uuid IS NULL OR g.operation>%s)
                   AND """
                + _STRANDED
                + " ORDER BY g.operation LIMIT %s",
                (lane, after, after, limit),
            )
            return [
                Ticket(
                    MemberRef(
                        r["deployment_id"], r["epoch"], r["route_id"], r["incarnation"]
                    ),
                    r["operation"],
                    r["generation"],
                )
                for r in cursor.fetchall()
            ]

    def reconcile(
        self, ticket: Ticket, verify: Callable[[Ticket], Termination | None]
    ) -> bool:
        """Verify outside PostgreSQL, then consume only this stranded generation."""
        with self._transaction(admin=True) as cursor:
            cursor.execute(
                "SELECT 1 FROM metadata.permit_grants g WHERE "
                + _MATCH
                + " AND "
                + _STRANDED,
                ticket.key(),
            )
            if not cursor.fetchone():
                return False
        proof = verify(ticket)
        if (
            not isinstance(proof, Termination)
            or proof.ticket != ticket
            or proof.reason not in ("terminated", "fenced", "reconciled")
        ):
            return False
        with self._transaction(admin=True) as cursor:
            cursor.execute(
                "DELETE FROM metadata.permit_grants g WHERE "
                + _MATCH
                + " AND "
                + _STRANDED,
                ticket.key(),
            )
            return cursor.rowcount == 1
