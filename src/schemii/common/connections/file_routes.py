"""Short immutable file handoffs. The body stays at ingress until one owner accepts."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any
from uuid import UUID, uuid4

from schemii.common.auth.service import PROVISION_CAPABILITY
from schemii.common.auth.sessions import WriteSession
from schemii.common.backends import (
    BackendUnavailableError,
    TargetOperation as Op,
    TargetResource,
)
from schemii.common.backends.files import FileRegistration, SnapshotInfo
from schemii.common.backends.placement import Locality, ResourceOffer, SessionTrait
from schemii.common.metadata.membership import MemberRef, MembershipLost
from schemii.common.metadata.permits import Ticket
from schemii.common.metadata.publications import Edition, LIVE, Publications, values
from schemii.common.metadata.routing import (
    Dispatch,
    ReservationConflict,
    Routes,
    Selection,
)

from .models import ManagedProfile
from .operations import AuthorizedTarget, OperationPlacement
from .policy import ConnectionTargetForbiddenError
from .service import ConnectionService, LockedConnection
from .snapshots import ManagedFileService
from .store import ConnectionNotFoundError


@dataclass(frozen=True)
class Available:
    backend: str
    version: int
    info: SnapshotInfo


def _offer(row: dict) -> ResourceOffer:
    return ResourceOffer(
        TargetResource(row["backend"], (row["resource_id"],), row["generation"]),
        row["profile_version"],
        Locality.IMMUTABLE,
        frozenset(Op(op) for op in row["operations"]),
        frozenset(SessionTrait(trait) for trait in row["traits"]),
    )


def _edition(row: dict) -> Edition:
    offer = _offer(row)
    return Edition(offer.resource, offer.profile_version, bytes(row["proof"]))


class FileRoutes:
    """Opt in only with authenticated durable metadata and trusted owner ingress."""

    def __init__(self, routes: Routes, connections: ConnectionService):
        self.routes, self.connections = routes, connections
        self.publications = Publications(routes, connections.backends)

    def _admin(self, cursor: Any, actor: str) -> int:
        auth = self.connections._auth
        if auth is None or not auth.enabled:
            raise PermissionError
        revision = auth.capability_revision(
            actor, (PROVISION_CAPABILITY,), cursor=cursor
        )
        if revision is None:
            raise PermissionError
        return revision

    def available(
        self, actor: str, *, after: UUID | None = None
    ) -> list[tuple[UUID, Available]]:
        """Provisioner-only public labels and opaque references. Never expose owner addresses."""
        with self.routes.transaction() as cursor:
            self.routes.local.guard(cursor, role="api")
            self._admin(cursor, actor)
            member = self.publications.member
            cursor.execute(
                """
                SELECT DISTINCT f.source, f.backend, f.profile_version, f.resource_id,
                                f.generation, f.label, f.refreshed_at
            """
                + LIVE
                + """
                WHERE f.deployment_id=%s AND p.epoch=%s AND (%s::uuid IS NULL OR f.source>%s)
                ORDER BY f.source LIMIT 128
            """,
                (member.deployment_id, member.epoch, after, after),
            )
            return [
                (
                    row["source"],
                    Available(
                        row["backend"],
                        row["profile_version"],
                        SnapshotInfo(
                            row["resource_id"],
                            row["generation"],
                            row["label"],
                            row["refreshed_at"],
                        ),
                    ),
                )
                for row in cursor.fetchall()
            ]

    def _read_plan(
        self,
        cursor: Any,
        actor: str,
        product: str,
        key: str,
        actions: tuple[Op, ...],
        traits: frozenset[SessionTrait],
    ) -> tuple[Edition, OperationPlacement]:
        # This authoring path cannot satisfy a report-only or assistant approval.
        if (
            product not in ("schemii", "schemoo", "schemer")
            or not actions
            or Op.AI_READ in actions
        ):
            raise PermissionError
        target = self.connections._repository.resolve_file(key, cursor=cursor)
        profile = target.public_profile()
        access = self.connections.for_product(product)
        plan = access.plan_operation(
            actor,
            key,
            actions[0],
            also=actions[1:],
            traits=traits,
            locked=LockedConnection(cursor, profile),
        )
        provider = self.connections.backends.saved_registration(profile)
        return Edition.from_target(provider, target), plan

    def issue_read(
        self,
        actor: str,
        product: str,
        profile_id: str,
        action: Op,
        *,
        also: tuple[Op, ...] = (),
        traits: frozenset[SessionTrait] = frozenset(),
    ) -> UUID:
        """Product code chooses the full operation, before accepting its data."""
        actions = (action, *also)
        with self.routes.transaction() as cursor:
            self.routes.local.guard(cursor, role="api")
            edition, plan = self._read_plan(
                cursor, actor, product, profile_id, actions, traits
            )
            target = edition.resource
            return self._issue(
                cursor,
                actor,
                target.backend,
                edition.version,
                target.parts[0],
                target.generation,
                plan.grant_revision,
                plan,
                actions,
                edition,
            )

    def issue_registration(self, actor: str, selected: Available) -> UUID:
        """Bind the exact generation seen in the provisioner's listing."""
        with self.routes.transaction() as cursor:
            self.routes.local.guard(cursor, role="api")
            revision = self._admin(cursor, actor)
            return self._issue(
                cursor,
                actor,
                selected.backend,
                selected.version,
                selected.info.snapshot_id,
                selected.info.generation,
                revision,
            )

    def select(
        self,
        cursor: Any,
        operation: UUID,
        backend: str,
        version: int,
        key: str | int,
        generation: int | None,
        *,
        locked: bool,
        plan: OperationPlacement | None = None,
        edition: Edition | None = None,
    ) -> dict:
        member = self.publications.member
        if (
            type(key) is not str
            or type(generation) is not int
            or type(version) is not int
        ):
            raise BackendUnavailableError()
        operations = values(plan.requirement.operations) if plan else []
        traits = values(plan.requirement.traits) if plan else []
        # Start at a fresh point on the route index. A single compatible offer
        # must implement the entire request. Live capacity is still checked at open.
        cursor.execute(
            """
            SELECT f.*, p.operations, p.traits, p.publication,p.route_id,p.incarnation
        """
            + LIVE
            + """
            WHERE f.deployment_id=%s AND p.epoch=%s AND f.backend=%s
              AND f.profile_version=%s AND f.resource_id=%s AND f.generation=%s
              AND p.operations @> %s::text[] AND p.traits @> %s::text[]
            ORDER BY p.route_id < %s, p.route_id LIMIT 1
        """ + (" FOR SHARE OF f,p" if locked else ""),
            (
                member.deployment_id,
                member.epoch,
                backend,
                version,
                key,
                generation,
                operations,
                traits,
                operation,
            ),
        )
        row = cursor.fetchone()
        if not row or (edition and _edition(row) != edition):
            raise MembershipLost("No eligible publication")
        return row

    def _issue(
        self,
        cursor: Any,
        actor: str,
        backend: str,
        version: int,
        key: str | int,
        generation: int | None,
        revision: int,
        plan: OperationPlacement | None = None,
        actions: tuple[Op, ...] = (),
        edition: Edition | None = None,
    ) -> UUID:
        operation = uuid4()
        row=self.select(cursor,operation,backend,version,key,generation,plan=plan,edition=edition,locked=True)
        binding = plan.binding if plan else None
        cursor.execute(
            """
            INSERT INTO metadata.immutable_requests (
                operation,publication,actor,product,profile_id,role_id,grant_revision,
                binding_revision,actions,traits
            ) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
        """,
            (
                operation,
                row["publication"],
                actor,
                binding.product if binding else "admin",
                binding.identity.profile_id if binding else None,
                plan.role_id if plan else None,
                revision,
                binding.identity.revision if binding else generation,
                [op.value for op in actions],
                values(plan.requirement.traits) if plan else [],
            ),
        )
        cursor.execute("""
            DELETE FROM metadata.immutable_requests WHERE operation IN (
                SELECT operation FROM metadata.immutable_requests
                WHERE expires_at < statement_timestamp() - interval '10 minutes'
                ORDER BY expires_at LIMIT 8 FOR UPDATE SKIP LOCKED
            )
        """)
        self.routes.local.guard(cursor, role="api")
        return operation

    def _checked(
        self, cursor: Any, actor: str, operation: UUID, *, locked: bool
    ) -> tuple[Selection, dict, OperationPlacement | None]:
        member = self.publications.member
        cursor.execute(
            """
            SELECT f.*, p.route_id,p.incarnation,p.publication,p.operations,p.traits,
                   r.product,r.profile_id,r.role_id,r.grant_revision,r.binding_revision,
                   r.actions,r.traits AS required_traits,r.generation AS request_generation
        """
            + LIVE
            + """
            JOIN metadata.immutable_requests r ON p.publication=r.publication
            WHERE r.operation=%s AND r.actor=%s AND r.expires_at > clock_timestamp()
              AND f.deployment_id=%s AND p.epoch=%s
        """
            + (" FOR SHARE OF f,p,r" if locked else ""),
            (operation, actor, member.deployment_id, member.epoch),
        )
        row = cursor.fetchone()
        if not row:
            raise MembershipLost("Publication unavailable")
        plan = None
        if row["product"] == "admin":
            revision = self._admin(cursor, actor)
            binding_revision = row["generation"]
        else:
            try:
                edition, plan = self._read_plan(
                    cursor,
                    actor,
                    row["product"],
                    row["profile_id"],
                    tuple(Op(op) for op in row["actions"]),
                    frozenset(SessionTrait(t) for t in row["required_traits"]),
                )
            except (ConnectionNotFoundError, ConnectionTargetForbiddenError):
                raise PermissionError from None
            if edition != _edition(row) or not plan.requirement.accepts(_offer(row)):
                raise MembershipLost("Publication changed")
            if plan.role_id != row["role_id"]:
                raise PermissionError
            revision = plan.grant_revision
            binding_revision = plan.binding.identity.revision
        if (revision, binding_revision) != (
            row["grant_revision"],
            row["binding_revision"],
        ):
            raise PermissionError
        owner = MemberRef(
            member.deployment_id, member.epoch, row["route_id"], row["incarnation"]
        )
        ticket = Ticket(owner, operation, row["request_generation"])
        return (
            Selection(actor, ticket, row["publication"], revision, binding_revision),
            row,
            plan,
        )

    def place(
        self, cursor: Any, actor: str, operation: UUID, *, locked: bool,
        session: WriteSession | None = None,
    ) -> Selection:
        """Pass to trusted Ingress. It pins the original session on this cursor."""
        return self._checked(cursor, actor, operation, locked=locked)[0]

    def _check_dispatch(
        self, cursor: Any, dispatch: Dispatch, session: WriteSession
    ) -> tuple[dict, OperationPlacement | None]:
        self.routes.local.guard(cursor, role="api")
        actor = dispatch.selection.actor
        session.require_on_cursor(cursor, actor, pin=True)
        selected, row, plan = self._checked(
            cursor, actor, dispatch.operation, locked=True
        )
        if (
            selected != dispatch.selection
            or selected.ticket.owner != self.publications.member
        ):
            raise PermissionError
        return row, plan

    def _begin(
        self, dispatch: Dispatch, session: WriteSession
    ) -> tuple[dict, OperationPlacement | None]:
        with self.routes.transaction() as cursor:
            result = self._check_dispatch(cursor, dispatch, session)
            cursor.execute(
                """
                UPDATE metadata.immutable_requests r SET dispatched_at=clock_timestamp()
                WHERE r.operation=%s AND dispatched_at IS NULL AND EXISTS (
                    SELECT FROM metadata.owner_routes a
                    WHERE a.operation=r.operation AND a.consumed_at IS NOT NULL
                )
            """,
                (dispatch.operation,),
            )
            if cursor.rowcount != 1:
                raise ReservationConflict
            return result

    @contextmanager
    def read(
        self,
        dispatch: Dispatch,
        session: WriteSession,
        *,
        check_access: Callable[[], None] | None = None,
    ) -> Iterator[AuthorizedTarget]:
        row, plan = self._begin(dispatch, session)
        if not plan:
            raise PermissionError

        def check() -> None:
            if check_access:
                check_access()
            with self.routes.transaction() as cursor:
                self._check_dispatch(cursor, dispatch, session)

        access = self.connections.for_product(plan.binding.product)
        with access.use_operation(
            dispatch.selection.actor,
            row["profile_id"],
            plan.primary,
            also=tuple(Op(op) for op in row["actions"][1:]),
            expected=plan.binding,
            placement=plan,
            check_access=check,
        ) as target:
            yield target

    def register(self, dispatch: Dispatch, session: WriteSession) -> ManagedProfile:
        row, plan = self._begin(dispatch, session)
        if plan is not None:
            raise PermissionError
        candidates = [
            item
            for item in self.connections.backends.for_locality(Locality.IMMUTABLE)
            if item.backend == row["backend"]
            and item.profile_version == row["profile_version"]
        ]
        if len(candidates) != 1 or not issubclass(
            candidates[0].profile_type, ManagedProfile
        ):
            raise BackendUnavailableError()
        provider = candidates[0]

        def pin(cursor: Any, result: FileRegistration) -> None:
            current, _ = self._check_dispatch(cursor, dispatch, session)
            if Edition.from_registration(provider, result) != _edition(current):
                raise MembershipLost("Registration changed")

        service = ManagedFileService(
            candidates[0].profile_type,
            backend=provider.backend,
            **self.connections._file_services(),
        )
        return service.register(
            dispatch.selection.actor, row["resource_id"], row["generation"], pin=pin
        )
