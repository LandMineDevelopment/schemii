"""Authorized profile discovery and exact owner selection share provider evidence."""

from __future__ import annotations

from typing import Any
from uuid import UUID

from schemii.common.backends import BackendUnavailableError, TargetOperation as Op
from schemii.common.backends.budgets import ReadBudget
from schemii.common.backends.files import SnapshotError, SnapshotReadError, WorkingError
from schemii.common.backends.placement import Locality, ResourceOffer, SessionTrait
from schemii.common.metadata.membership import MemberRef, MembershipLost
from schemii.common.metadata.publications import Edition, LIVE
from schemii.common.metadata.routing import Routes

from .file_routes import FileRoutes
from .models import (
    SCHEMII_CONNECTION_OWNER_ID,
    ConnectionProfile,
    PostgresConnectionProfile,
    is_file_id,
)
from .policy import ConnectionTargetForbiddenError
from .store import ConnectionNotFoundError
from .operations import OperationPlacement, dependencies
from .postgres_store import PostgresConnectionRepository
from .service import ConnectionService
from .store_routes import StoreRoutes


def local_available(
    connections: ConnectionService,
    actor: str,
    profile: ConnectionProfile,
    budget: ReadBudget,
) -> bool:
    budget.check()
    try:
        provider = connections.backends.for_profile(profile)
        if isinstance(profile, PostgresConnectionProfile):
            connections._target_policy.validate(profile)
        else:
            target = connections._repository.resolve_file(profile.id)
            if target.public_profile() != profile or provider.files is None:
                return False
            connections.backends.for_target(target)
            provider.files.validate(target, actor, budget)
        return True
    except (
        BackendUnavailableError,
        ConnectionTargetForbiddenError,
        ConnectionNotFoundError,
        SnapshotError,
        SnapshotReadError,
        WorkingError,
    ):
        budget.check()
        return False


def supports(
    product: str, action: Op, provider: Any, offers: tuple[ResourceOffer, ...]
) -> bool:
    """One owner must offer every dependency, including the session trait."""
    operations = dependencies(product, action, True)
    requested = (
        frozenset({SessionTrait.TYPED_IMPORT})
        if action == Op.BULK_IMPORT
        else frozenset()
    )
    traits = provider.placement.required(operations, requested)
    return traits is not None and any(
        operations <= offer.operations and traits <= offer.traits for offer in offers
    )


class Directory:
    """Trusted deployment only. Call discovery exclusively with visible metadata."""

    def __init__(self, routes: Routes, connections: ConnectionService):
        self.routes, self.connections = routes, connections
        self.files = FileRoutes(routes, connections)
        self.stores = StoreRoutes(routes, connections)

    def offers(
        self, profiles: list[ConnectionProfile]
    ) -> dict[str, tuple[ResourceOffer, ...]]:
        visible = {p.id: p for p in profiles if is_file_id(p.id)}
        if not visible:
            return {}
        result: dict[str, list[ResourceOffer]] = {}
        owner = self.files.publications.member
        # Join only actor-visible IDs. Replicas with identical capabilities
        # collapse into one row. Never union traits from different readers.
        with self.routes.transaction() as cursor:
            self.routes.local.guard(cursor, role="api")
            cursor.execute(
                """
                SELECT DISTINCT to_jsonb(a) AS profile, f.proof, p.operations, p.traits
            """
                + LIVE
                + """
                JOIN metadata.postgres_connections a ON a.backend=f.backend
                   AND a.profile_version=f.profile_version AND a.generation=f.generation
                   AND coalesce(a.snapshot_id,a.resource_id)=f.resource_id
                WHERE a.owner_id=%(owner)s AND a.id=ANY(%(ids)s)
                  AND f.deployment_id=%(deployment)s AND p.epoch=%(epoch)s
                UNION ALL
                SELECT to_jsonb(a), NULL::bytea,c.operations,c.traits
                FROM metadata.postgres_connections a
                JOIN metadata.store_resources r ON r.writable_id=a.writable_id
                JOIN metadata.store_custody c ON c.authority=r.authority
                   AND c.backend=a.backend AND c.profile_version=a.profile_version
                JOIN metadata.app_members m ON (m.route_id,m.incarnation,m.epoch)
                  = (c.route_id,c.incarnation,c.epoch)
                WHERE a.owner_id=%(owner)s AND a.id=ANY(%(ids)s)
                  AND c.deployment_id=%(deployment)s AND c.epoch=%(epoch)s
                  AND c.state='serving' AND m.state='ready' AND m.expires_at>clock_timestamp()
                  AND m.roles @> ARRAY['api','custody']::text[]
            """,
                dict(
                    owner=SCHEMII_CONNECTION_OWNER_ID,
                    ids=list(visible),
                    deployment=owner.deployment_id,
                    epoch=owner.epoch,
                ),
            )
            rows = cursor.fetchall()
        for row in rows:
            saved = PostgresConnectionRepository.file_from_row(
                dict(row["profile"], credential_stored=False)
            )
            profile = saved.public_profile()
            if visible.get(profile.id) != profile:
                continue
            provider = self.connections.backends.saved_registration(profile)
            locality = provider.placement.locality
            proof = row["proof"]
            if proof is not None:
                if locality is not Locality.IMMUTABLE or Edition.from_target(
                    provider, saved
                ).proof != bytes(proof):
                    continue
            elif locality is not Locality.EXCLUSIVE:
                continue
            offer = ResourceOffer(
                provider.identity_for(profile).resource,
                provider.profile_version,
                locality,
                frozenset(Op(x) for x in row["operations"]),
                frozenset(SessionTrait(x) for x in row["traits"]),
            )
            result.setdefault(profile.id, []).append(offer)
        return {key: tuple(values) for key, values in result.items()}

    def select(
        self, cursor: Any, plan: OperationPlacement, operation: UUID, *, locked: bool
    ) -> tuple[MemberRef, int]:
        """The product has already pinned the actor and authority on this cursor."""
        if plan.revoked:
            raise PermissionError
        need = plan.requirement
        if need.locality is Locality.EXCLUSIVE:
            row, node = self.stores.owner(cursor, need, locked=locked)
            return node, row["generation"]
        if need.locality is not Locality.IMMUTABLE:
            raise BackendUnavailableError()
        target = self.connections._repository.resolve_file(
            plan.binding.identity.profile_id, cursor=cursor
        )
        provider = self.connections.backends.saved_registration(target.public_profile())
        if provider.identity_for(target) != plan.binding.identity:
            raise MembershipLost("Source changed")
        edition = Edition.from_target(provider, target)
        row = self.files.select(
            cursor,
            operation,
            provider.backend,
            provider.profile_version,
            need.resource.parts[0],
            need.resource.generation,
            plan=plan,
            edition=edition,
            locked=locked,
        )
        member = self.files.publications.member
        return MemberRef(
            member.deployment_id, member.epoch, row["route_id"], row["incarnation"]
        ), row["publication"]

    def verified_grant(self, actor: str, key: str):
        """Consume one fresh proof for this provisioner, assignment and owner."""
        from schemii.common.auth.service import PROVISION_CAPABILITY
        from .handoff import Action
        from .service import LockedConnection

        auth = self.connections._auth
        if auth is None:
            raise ConnectionNotFoundError()
        with self.routes.transaction() as cursor:
            self.routes.local.guard(cursor, role="api")
            revision = auth.capability_revision(
                actor, (PROVISION_CAPABILITY,), cursor=cursor
            )
            if revision is None:
                raise ConnectionNotFoundError()
            target = self.connections._repository.resolve_file(key, cursor=cursor)
            plan = self.connections.for_product("admin").plan_operation(
                actor,
                key,
                Op.ASSIGN_ROLE,
                locked=LockedConnection(cursor, target.public_profile()),
            )
            evidence = Action(
                plan, "/api/v1/common/verify-grant", (revision,)
            ).evidence()
            cursor.execute(
                """
                SELECT r.operation,r.route_id,r.incarnation,r.epoch,r.deployment_id,r.publication
                  FROM metadata.owner_intents i JOIN metadata.owner_routes r USING(operation)
                 WHERE i.actor=%s AND i.resource_id=%s AND i.purpose='admin.verified'
                   AND i.evidence=%s AND i.expires_at>clock_timestamp() AND i.dispatched_at IS NOT NULL
                 ORDER BY i.expires_at DESC LIMIT 1 FOR UPDATE OF i SKIP LOCKED
            """,
                (actor, key, evidence),
            )
            row = cursor.fetchone()
            if not row:
                raise BackendUnavailableError()
            expected = MemberRef(
                row["deployment_id"], row["epoch"], row["route_id"], row["incarnation"]
            )
            if self.select(cursor, plan, row["operation"], locked=True) != (
                expected,
                row["publication"],
            ):
                raise MembershipLost("Assignment changed")
            cursor.execute(
                "DELETE FROM metadata.owner_intents WHERE operation=%s",
                (row["operation"],),
            )
            return plan.binding
