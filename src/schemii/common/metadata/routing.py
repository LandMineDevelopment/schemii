"""One-use handoffs. No target body, credential, control handle or address is stored."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, Protocol
from uuid import UUID, uuid4

from schemii.common.errors import MetadataStorageUnavailableError

from .database import METADATA_FAILURES
from .membership import MemberRef, Membership, MembershipLost
from .permits import Owner, Ticket, require_ticket


class ReservationConflict(Exception):
    """A handoff already exists, expired or was consumed. Never replay it."""


@dataclass(frozen=True)
class Selection:
    actor: str
    ticket: Ticket
    publication: int
    grant_revision: int
    binding_revision: int
    # Existing operations alone can hold an exact permit through drain.
    lane: str | None = None


class Authorize(Protocol):
    """Resolve a server-issued operation under the request's current session.

    With locked=True pin identity, original binding and grants, operation
    generation and offer in this transaction. Raise PermissionError on denial.
    Never access the target or read a body during placement.
    """

    def __call__(self, cursor: Any, operation: UUID, *, locked: bool) -> Selection: ...


@dataclass(frozen=True)
class Dispatch:
    operation: UUID
    selection: Selection


class Routes:
    """Keep control routing independent of ordinary target work."""

    def __init__(self, membership: Membership, local: Owner):
        self.membership, self.local = membership, local

    @contextmanager
    def transaction(self, *, delivery: bool = False) -> Iterator[Any]:
        """Repeated data checks must leave room for Stop and control polling."""
        factory = self.membership.ordinary if delivery else self.membership.connections
        try:
            with factory() as db, db.cursor() as cursor:
                cursor.execute("SET LOCAL lock_timeout = '200ms'")
                cursor.execute("SET LOCAL statement_timeout = '1s'")
                yield cursor
        except MetadataStorageUnavailableError:
            raise
        except METADATA_FAILURES as error:
            raise MetadataStorageUnavailableError("Routing unavailable") from error

    def _check(
        self, cursor: Any, item: Dispatch, authorize: Authorize, *, receiving: bool
    ) -> None:
        expected = item.selection
        owner = expected.ticket.owner
        continuing = expected.lane is not None

        def guard() -> None:
            if receiving and self.local.ref != owner:
                raise MembershipLost("Not the assigned owner")
            self.local.guard(cursor, role="api", existing=receiving and continuing)
            if not receiving:
                self.membership.guard(cursor, owner, role="api", existing=continuing)

        guard()
        if authorize(cursor, item.operation, locked=True) != expected:
            raise PermissionError("Placement changed")
        if continuing:
            require_ticket(cursor, expected.ticket, lane=expected.lane)
        # A lease can expire while waiting for the grant or operation locks.
        guard()

    def reserve(self, operation: UUID, authorize: Authorize) -> UUID:
        with self.transaction() as cursor:
            choice = authorize(cursor, operation, locked=False)
            self._check(cursor, Dispatch(operation, choice), authorize, receiving=False)
            reservation = uuid4()
            cursor.execute(
                """
                INSERT INTO metadata.owner_routes (
                    reservation, operation, actor, resource_operation, generation,
                    deployment_id, epoch, route_id, incarnation,
                    publication, grant_revision, binding_revision, lane
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT DO NOTHING
                """,
                (
                    reservation,
                    operation,
                    choice.actor,
                    *choice.ticket.key(),
                    choice.publication,
                    choice.grant_revision,
                    choice.binding_revision,
                    choice.lane,
                ),
            )
            if cursor.rowcount != 1:
                raise ReservationConflict
            # Amortize retention without waiting on a peer. Expired IDs cannot
            # route. Durable operation outcomes belong to the issuing service.
            cursor.execute("""
                DELETE FROM metadata.owner_routes WHERE reservation IN (
                    SELECT reservation FROM metadata.owner_routes
                     WHERE expires_at < statement_timestamp() - interval '10 minutes'
                     ORDER BY expires_at LIMIT 8 FOR UPDATE SKIP LOCKED
                )
            """)
            return reservation

    def _load(
        self, reservation: UUID, authorize: Authorize, *, receiving: bool
    ) -> Dispatch:
        with self.transaction() as cursor:
            cursor.execute(
                "SELECT * FROM metadata.owner_routes WHERE reservation = %s",
                (reservation,),
            )
            row = cursor.fetchone()
            if row is None:
                raise ReservationConflict
            owner = MemberRef(
                row["deployment_id"], row["epoch"], row["route_id"], row["incarnation"]
            )
            choice = Selection(
                row["actor"],
                Ticket(owner, row["resource_operation"], row["generation"]),
                row["publication"],
                row["grant_revision"],
                row["binding_revision"],
                row["lane"],
            )
            item = Dispatch(row["operation"], choice)
            self._check(cursor, item, authorize, receiving=receiving)
            if receiving:
                cursor.execute(
                    "SELECT 1 FROM metadata.owner_routes WHERE reservation = %s FOR UPDATE SKIP LOCKED",
                    (reservation,),
                )
                if not cursor.fetchone():
                    raise ReservationConflict
            action = (
                "UPDATE metadata.owner_routes SET consumed_at = clock_timestamp()"
                if receiving
                else "SELECT 1 FROM metadata.owner_routes"
            )
            cursor.execute(
                action
                + """
                 WHERE reservation = %s AND consumed_at IS NULL
                   AND expires_at > clock_timestamp()
                """,
                (reservation,),
            )
            if cursor.rowcount != 1:
                raise ReservationConflict
            return item

    def resolve(self, reservation: UUID, authorize: Authorize) -> MemberRef:
        return self._load(
            reservation, authorize, receiving=False
        ).selection.ticket.owner

    def consume(self, reservation: UUID, authorize: Authorize) -> Dispatch:
        return self._load(reservation, authorize, receiving=True)
