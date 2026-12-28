"""One product request, one endpoint and one complete provider operation group."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from hashlib import sha256
import json
from typing import Any
from uuid import UUID

from schemii.common.auth.sessions import WriteSession
from schemii.common.backends import BackendUnavailableError, TargetOperation as Op
from schemii.common.backends.placement import Locality
from schemii.common.metadata.membership import MembershipLost
from schemii.common.metadata.permits import Ticket
from schemii.common.metadata.routing import Dispatch, ReservationConflict, Selection

from .directory import Directory
from .enrollment import Enrollment
from .operations import (
    OperationPlacement,
    TargetBinding,
    TargetChangedError,
    TargetPermissions,
)
from .policy import ConnectionTargetForbiddenError
from .store import ConnectionNotFoundError


@dataclass(frozen=True)
class Intent:
    purpose: str
    resource: str
    item: str | None = None


@dataclass(frozen=True)
class Action:
    plan: OperationPlacement
    path: str
    revisions: tuple[str | int, ...] = ()
    method: str = "POST"
    query: bytes = b""

    def evidence(self) -> bytes:
        p = self.plan
        i = p.binding.identity
        need = p.requirement
        # Include the operator's target revision and every authorization version,
        # never the submitted document, SQL, mount, host or browser credentials.
        return sha256(
            json.dumps(
                [
                    self.method,
                    self.path,
                    self.query.hex(),
                    self.revisions,
                    p.binding.actor_id,
                    p.binding.product,
                    i.profile_id,
                    i.owner_id,
                    i.revision,
                    p.role_id,
                    p.grant_revision,
                    p.primary.value,
                    need.resource.backend,
                    need.resource.parts,
                    need.resource.generation,
                    need.profile_version,
                    need.locality.value,
                    sorted(x.value for x in need.operations),
                    sorted(x.value for x in need.traits),
                ],
                separators=(",", ":"),
            ).encode()
        ).digest()


@dataclass(frozen=True)
class Pinned:
    path: str
    method: str
    selection: Selection

    def evidence(self) -> bytes:
        ticket = self.selection.ticket
        return sha256(json.dumps([self.method, self.path, *ticket.key(),
                                  self.selection.binding_revision, self.selection.grant_revision],
                                 default=str).encode()).digest()


Resolve = Callable[[Any, str, WriteSession, Intent], Action | Enrollment | Pinned | None]


class Handoffs:
    def __init__(self, directory: Directory, resolve: Resolve):
        self.directory, self.resolve = directory, resolve

    def issue(self, actor: str, session: WriteSession, intent: Intent) -> UUID | None:
        routes = self.directory.routes
        with routes.transaction() as cursor:
            routes.local.guard(cursor, role="api")
            session.require_on_cursor(cursor, actor, pin=True)
            action = self.resolve(cursor, actor, session, intent)
            if action is None or (
                isinstance(action, Action)
                and action.plan.requirement.locality is Locality.NETWORK
            ):
                # Stateless network sessions keep the original balanced endpoint.
                return None
            cursor.execute("""
                DELETE FROM metadata.owner_intents WHERE operation IN (
                    SELECT operation FROM metadata.owner_intents
                    WHERE expires_at<statement_timestamp()-interval '10 minutes'
                    ORDER BY expires_at LIMIT 16 FOR UPDATE SKIP LOCKED
                )
            """)
            cursor.execute(
                """
                INSERT INTO metadata.owner_intents(actor,purpose,resource_id,item_id,evidence)
                VALUES (%s,%s,%s,%s,%s) RETURNING operation
            """,
                (
                    actor,
                    intent.purpose,
                    intent.resource,
                    intent.item,
                    action.evidence(),
                ),
            )
            operation = cursor.fetchone()["operation"]
            routes.local.guard(cursor, role="api")
            return operation

    def _resolve(
        self,
        cursor: Any,
        actor: str,
        session: WriteSession,
        operation: UUID,
        *,
        locked: bool,
    ) -> tuple[Action | Enrollment | Pinned, Selection]:
        cursor.execute(
            """
            SELECT purpose,resource_id,item_id,evidence FROM metadata.owner_intents
             WHERE operation=%s AND actor=%s AND dispatched_at IS NULL
               AND expires_at>clock_timestamp()
        """
            + (" FOR SHARE" if locked else ""),
            (operation, actor),
        )
        row = cursor.fetchone()
        if not row:
            raise ReservationConflict
        intent = Intent(row["purpose"], row["resource_id"], row["item_id"])
        action = self.resolve(cursor, actor, session, intent)
        if action is None or bytes(row["evidence"]) != action.evidence():
            raise PermissionError
        if isinstance(action, Pinned):
            return action, action.selection
        if isinstance(action, Enrollment):
            node, publication = action.select(
                self.directory, cursor, operation, locked=locked
            )
            return action, Selection(
                actor,
                Ticket(node, operation, operation),
                publication,
                action.revision,
                action.generation,
            )
        plan = action.plan
        owner, publication = self.directory.select(
            cursor, plan, operation, locked=locked
        )
        return action, Selection(
            actor,
            Ticket(owner, operation, operation),
            publication,
            plan.grant_revision,
            plan.binding.identity.revision,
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
        try:
            return self._resolve(cursor, actor, session, operation, locked=locked)[1]
        except ConnectionNotFoundError:
            raise PermissionError from None
        except (BackendUnavailableError, ConnectionTargetForbiddenError):
            raise MembershipLost("Source changed") from None

    def receive(self, session: WriteSession, dispatch: Dispatch) -> Action | Enrollment | Pinned:
        routes = self.directory.routes
        with routes.transaction() as cursor:
            continuing = dispatch.selection.lane is not None
            routes.local.guard(cursor, role="api", existing=continuing)
            actor = dispatch.selection.actor
            session.require_on_cursor(cursor, actor, pin=True)
            try:
                action, chosen = self._resolve(
                    cursor, actor, session, dispatch.operation, locked=True
                )
            except ConnectionNotFoundError:
                raise PermissionError from None
            if chosen != dispatch.selection or routes.local.ref != chosen.ticket.owner:
                raise PermissionError
            cursor.execute(
                """
                UPDATE metadata.owner_intents SET dispatched_at=clock_timestamp()
                WHERE operation=%s AND dispatched_at IS NULL AND expires_at>clock_timestamp()
                  AND EXISTS (SELECT FROM metadata.owner_routes r
                              WHERE r.operation=owner_intents.operation AND r.consumed_at IS NOT NULL)
            """,
                (dispatch.operation,),
            )
            if cursor.rowcount != 1:
                raise ReservationConflict
            routes.local.guard(cursor, role="api", existing=continuing)
            return action

    @contextmanager
    def deliver(self, action: Action, dispatch: Dispatch) -> Iterator[None]:
        def check(
            binding: TargetBinding, permissions: TargetPermissions, operation: Op
        ) -> None:
            plan = action.plan
            evidence = (
                permissions.lifetime
                if isinstance(permissions.lifetime, TargetPermissions)
                else permissions
            )
            if (
                operation not in plan.requirement.operations
                or binding.reference != plan.binding.reference
                or evidence.grant_revision != plan.grant_revision
                or evidence.role_id != plan.role_id
                or evidence.revoked
                or plan.revoked
            ):
                raise TargetChangedError()
            routes = self.directory.routes
            with routes.transaction(delivery=True) as cursor:
                routes.local.guard(cursor, role="api")
                node, publication = self.directory.select(
                    cursor, plan, dispatch.operation, locked=False
                )
                if (
                    node != dispatch.selection.ticket.owner
                    or publication != dispatch.selection.publication
                ):
                    raise MembershipLost("Owner changed")

        selected = _selected.set(action)
        token = _current.set(check)
        try:
            yield
        finally:
            _current.reset(token)
            _selected.reset(selected)


_selected: ContextVar[Action | None] = ContextVar("selected_action", default=None)


def selected_action() -> Action | None:
    """Return the checked owner request, never a client-supplied route."""
    action = _selected.get()
    check = delivery_check()
    if action and check:
        plan = action.plan
        check(plan.binding, plan._observed, plan.primary)
        return action
    return None


def selected_permissions(binding: TargetBinding) -> TargetPermissions | None:
    """Recheck a narrower probe against the role that authorized the complete request."""
    action = selected_action()
    if action and action.plan.binding.reference == binding.reference:
        return action.plan._observed
    return None


_current: ContextVar[Callable[[TargetBinding, TargetPermissions, Op], None] | None] = (
    ContextVar("selected_operation", default=None)
)


def delivery_check() -> Callable[[TargetBinding, TargetPermissions, Op], None] | None:
    return _current.get()
