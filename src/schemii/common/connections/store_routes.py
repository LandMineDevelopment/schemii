"""Route one authorized operation to the exact locked mutable store."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any
from uuid import UUID

from schemii.common.auth.sessions import WriteSession
from schemii.common.backends import TargetOperation as Op, TargetResource
from schemii.common.backends.budgets import ReadCancellation
from schemii.common.backends.placement import (
    Locality,
    PlacementRequirement,
    ResourceOffer,
    SessionTrait,
)
from schemii.common.backends.working import WorkingWrite
from schemii.common.metadata.custody import Assignment
from schemii.common.metadata.membership import MemberRef, MembershipLost
from schemii.common.metadata.permits import Ticket
from schemii.common.metadata.routing import (
    Dispatch,
    ReservationConflict,
    Routes,
    Selection,
)

from .operations import FILE_WRITES, AuthorizedTarget, OperationPlacement
from .policy import ConnectionTargetForbiddenError
from .service import ConnectionService, LockedConnection
from .store import ConnectionNotFoundError


class StoreRoutes:
    """No local inventory or SQL body is needed to choose a custodian."""

    def __init__(self, routes: Routes, connections: ConnectionService):
        self.routes, self.connections = routes, connections

    def _plan(
        self,
        cursor: Any,
        actor: str,
        session: WriteSession,
        product: str,
        key: str,
        actions: tuple[Op, ...],
        traits: frozenset[SessionTrait],
        require_schema: bool,
    ) -> OperationPlacement:
        if product not in ("schemii", "schemoo", "schemer") or not actions:
            raise PermissionError
        session.require_on_cursor(cursor, actor, pin=True)
        try:
            target = self.connections._repository.resolve_file(key, cursor=cursor)
            access = self.connections.for_product(product)
            plan = access.plan_operation(
                actor,
                key,
                actions[0],
                also=actions[1:],
                traits=traits,
                write_session=session,
                require_schema=require_schema,
                locked=LockedConnection(cursor, target.public_profile()),
            )
        except (ConnectionNotFoundError, ConnectionTargetForbiddenError):
            raise PermissionError from None
        if (
            plan.revoked
            or not plan.role_id
            or plan.requirement.locality is not Locality.EXCLUSIVE
        ):
            raise PermissionError
        return plan

    def owner(
        self, cursor: Any, requirement: PlacementRequirement, *, locked: bool
    ) -> tuple[dict, MemberRef]:
        """Call after product authorization, on its own pinned metadata cursor."""
        local = self.routes.local.ref
        if not local or requirement.locality is not Locality.EXCLUSIVE:
            raise MembershipLost("Missing exclusive storage assignment")
        self.routes.local.guard(cursor, role="api")
        cursor.execute(
            """
            SELECT c.authority,c.generation,c.route_id,c.incarnation,c.backend,
                   c.profile_version,c.operations,c.traits,f.writable_id
              FROM metadata.store_resources f
              JOIN metadata.store_custody c USING (authority)
              JOIN metadata.app_members m ON (m.route_id,m.incarnation,m.epoch)
                 = (c.route_id,c.incarnation,c.epoch)
             WHERE f.writable_id=%s AND c.deployment_id=%s AND c.epoch=%s
               AND c.state='serving' AND m.state='ready' AND m.expires_at>clock_timestamp()
               AND m.roles @> ARRAY['api','custody']::text[]
        """
            + (" FOR SHARE OF f,c,m" if locked else ""),
            (requirement.resource.parts[0], local.deployment_id, local.epoch),
        )
        row = cursor.fetchone()
        if not row:
            raise MembershipLost("Mutable storage unavailable")
        requirement.require(
            ResourceOffer(
                TargetResource(row["backend"], (row["writable_id"],)),
                row["profile_version"],
                Locality.EXCLUSIVE,
                frozenset(Op(op) for op in row["operations"]),
                frozenset(SessionTrait(t) for t in row["traits"]),
            )
        )
        return row, MemberRef(
            local.deployment_id, local.epoch, row["route_id"], row["incarnation"]
        )

    def issue(
        self,
        actor: str,
        session: WriteSession,
        product: str,
        profile_id: str,
        action: Op,
        *,
        also: tuple[Op, ...] = (),
        traits: frozenset[SessionTrait] = frozenset(),
        require_schema: bool = False,
    ) -> UUID:
        actions = (action, *also)
        with self.routes.transaction() as cursor:
            self.routes.local.guard(cursor, role="api")
            plan = self._plan(
                cursor,
                actor,
                session,
                product,
                profile_id,
                actions,
                traits,
                require_schema,
            )
            owner, _ = self.owner(cursor, plan.requirement, locked=True)
            cursor.execute("""
                DELETE FROM metadata.store_requests WHERE operation IN (
                    SELECT operation FROM metadata.store_requests
                     WHERE expires_at<=clock_timestamp() ORDER BY expires_at
                     LIMIT 16 FOR UPDATE SKIP LOCKED
                )
            """)
            cursor.execute(
                """
                INSERT INTO metadata.store_requests
                  (authority,generation,actor,product,profile_id,role_id,revision,
                   grant_revision,actions,traits,require_schema)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING operation
            """,
                (
                    owner["authority"],
                    owner["generation"],
                    actor,
                    product,
                    profile_id,
                    plan.role_id,
                    plan.binding.identity.revision,
                    plan.grant_revision,
                    [op.value for op in actions],
                    sorted(t.value for t in traits),
                    require_schema,
                ),
            )
            return cursor.fetchone()["operation"]

    def _checked(
        self,
        cursor: Any,
        actor: str,
        operation: UUID,
        *,
        locked: bool,
        session: WriteSession,
    ) -> tuple[Selection, dict, OperationPlacement]:
        cursor.execute(
            """
            SELECT * FROM metadata.store_requests WHERE operation=%s AND actor=%s
                AND expires_at>clock_timestamp() AND dispatched_at IS NULL
        """
            + (" FOR SHARE" if locked else ""),
            (operation, actor),
        )
        row = cursor.fetchone()
        if not row:
            raise ReservationConflict
        plan = self._plan(
            cursor,
            actor,
            session,
            row["product"],
            row["profile_id"],
            tuple(Op(op) for op in row["actions"]),
            frozenset(SessionTrait(t) for t in row["traits"]),
            row["require_schema"],
        )
        if (plan.role_id, plan.binding.identity.revision, plan.grant_revision) != (
            row["role_id"],
            row["revision"],
            row["grant_revision"],
        ):
            raise PermissionError
        current, owner = self.owner(cursor, plan.requirement, locked=locked)
        if (current["authority"], current["generation"]) != (
            row["authority"],
            row["generation"],
        ):
            raise MembershipLost("Store assignment changed")
        ticket = Ticket(owner, operation, row["attempt"])
        return (
            Selection(
                actor, ticket, row["generation"], row["grant_revision"], row["revision"]
            ),
            row,
            plan,
        )

    def place(
        self,
        cursor: Any,
        actor: str,
        operation: UUID,
        *,
        locked: bool,
        session: WriteSession,
    ) -> Selection:
        return self._checked(cursor, actor, operation, locked=locked, session=session)[
            0
        ]

    def _begin(
        self, dispatch: Dispatch, session: WriteSession
    ) -> tuple[dict, OperationPlacement]:
        with self.routes.transaction() as cursor:
            self.routes.local.guard(cursor, role="api")
            self.routes.local.guard(cursor, role="custody")
            selected, row, plan = self._checked(
                cursor,
                dispatch.selection.actor,
                dispatch.operation,
                locked=True,
                session=session,
            )
            ledger = self.connections.permits
            if (
                dispatch.selection != selected
                or selected.ticket.owner != self.routes.local.ref
                or ledger is None
                or ledger.ref != selected.ticket.owner
            ):
                raise PermissionError
            cursor.execute(
                """
                UPDATE metadata.store_requests r SET dispatched_at=clock_timestamp()
                 WHERE r.operation=%s AND r.dispatched_at IS NULL
                   AND r.expires_at>clock_timestamp() AND EXISTS (
                     SELECT FROM metadata.owner_routes a
                       WHERE a.operation=r.operation AND a.consumed_at IS NOT NULL
                   )
            """,
                (dispatch.operation,),
            )
            if cursor.rowcount != 1:
                raise ReservationConflict
            return row, plan

    @contextmanager
    def open(
        self,
        dispatch: Dispatch,
        session: WriteSession,
        *,
        write: WorkingWrite | None = None,
        check_access: Callable[[], None] | None = None,
        deadline: float | None = None,
        cancel: ReadCancellation | None = None,
    ) -> Iterator[AuthorizedTarget]:
        """Consume once. Product approvals and write receipts remain mandatory."""
        row, plan = self._begin(dispatch, session)
        if (plan.primary in FILE_WRITES) != (write is not None):
            raise PermissionError
        if {
            Op.AI_READ,
            Op.AI_WRITE,
        } & plan.requirement.operations and check_access is None:
            raise PermissionError
        access = self.connections.for_product(plan.binding.product)
        with access.use_operation(
            dispatch.selection.actor,
            row["profile_id"],
            plan.primary,
            also=tuple(Op(op) for op in row["actions"][1:]),
            expected=plan.binding,
            placement=plan,
            write_session=session,
            write=write,
            require_schema=plan.require_schema,
            check_access=check_access,
            deadline=deadline,
            cancel=cancel,
            custody=Assignment(
                row["authority"], row["generation"], dispatch.selection.ticket.owner
            ),
        ) as authorized:
            yield authorized
