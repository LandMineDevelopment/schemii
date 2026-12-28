"""An immutable generation can have several independently verified API owners."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from threading import Lock
from typing import Any

from schemii.common.backends import BackendUnavailableError, TargetResource
from schemii.common.backends.budgets import ReadBudget
from schemii.common.backends.files import (
    FileRegistration,
    SnapshotError,
    SnapshotInfo,
    SnapshotReadError,
)
from schemii.common.backends.placement import Locality, ResourceOffer
from schemii.common.backends.registry import BackendRegistry, Registration
from schemii.common.connections.models import ManagedMetadata, ResolvedFile
from schemii.common.connections.store import new_file

from .membership import MemberRef, MembershipLost
from .routing import Routes


@dataclass(frozen=True)
class Edition:
    resource: TargetResource
    version: int
    proof: bytes = field(repr=False)

    @classmethod
    def from_target(cls, provider: Registration, target: ResolvedFile) -> Edition:
        if (
            provider.placement.locality is not Locality.IMMUTABLE
            or provider.immutable_proof is None
        ):
            raise BackendUnavailableError()
        identity = provider.identity_for(target)
        provider.check_file_identity(target, identity)
        proof = provider.immutable_proof(target)
        if type(proof) is not bytes or len(proof) != 32:
            raise BackendUnavailableError()
        return cls(identity.resource, provider.profile_version, proof)

    @classmethod
    def from_registration(
        cls, provider: Registration, evidence: FileRegistration
    ) -> Edition:
        if type(evidence) is not FileRegistration or not isinstance(
            evidence.metadata, ManagedMetadata
        ):
            raise BackendUnavailableError()
        target = new_file(evidence.metadata, sha256=evidence.sha256)
        if type(target) is not provider.resolved_type:
            raise BackendUnavailableError()
        return cls.from_target(provider, target)


@dataclass(frozen=True)
class Publication:
    edition: Edition
    info: SnapshotInfo
    offer: ResourceOffer

    @classmethod
    def inspect(cls, provider: Registration, info: SnapshotInfo) -> Publication:
        """Run provider verification before opening a metadata transaction."""
        if provider.files is None or type(info) is not SnapshotInfo:
            raise BackendUnavailableError()
        result = provider.files.register(
            "publication",
            info.snapshot_id,
            ReadBudget.start(),
            generation=info.generation,
        )
        edition = Edition.from_registration(provider, result)
        expected = TargetResource(
            provider.backend, (info.snapshot_id,), info.generation
        )
        if (
            edition.resource != expected
            or getattr(result.metadata, "name", None) != info.label
        ):
            raise BackendUnavailableError()
        return cls(edition, info, provider.offer(expected))


def values(items: Any) -> list[str]:
    return sorted(item.value for item in items)


# An offer only exists while the same admitted incarnation serves the same
# generation. All reads also scope by deployment and epoch.
LIVE = """
    FROM metadata.immutable_sources f
    JOIN metadata.immutable_offers p
      ON p.source = f.source AND p.generation = f.generation
    JOIN metadata.app_members m
      ON m.route_id = p.route_id AND m.incarnation = p.incarnation
     AND m.epoch = p.epoch AND m.state = 'ready'
     AND 'api' = ANY(m.roles) AND m.expires_at > clock_timestamp()
"""


class Publications:
    """Attach after activation, before exposing ingress readiness. No extra heartbeat."""

    def __init__(self, routes: Routes, registry: BackendRegistry):
        self.routes = routes
        self.registry = registry
        self._lock = Lock()

    @property
    def member(self) -> MemberRef:
        ref = self.routes.local.ref
        if ref is None:
            raise MembershipLost("Missing publisher")
        return ref

    def _publish(self, item: Publication) -> int | None:
        member = self.member
        resource = item.edition.resource
        with self.routes.transaction() as cursor:
            self.routes.local.guard(cursor, role="api")
            cursor.execute(
                """
                INSERT INTO metadata.immutable_sources AS f
                   (deployment_id, backend, profile_version, resource_id, generation, proof, label, refreshed_at)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s)
                ON CONFLICT (deployment_id, backend, profile_version, resource_id)
                DO UPDATE SET generation=EXCLUDED.generation, proof=EXCLUDED.proof,
                              label=EXCLUDED.label, refreshed_at=EXCLUDED.refreshed_at
                WHERE f.generation < EXCLUDED.generation
                   OR (f.generation = EXCLUDED.generation AND f.proof = EXCLUDED.proof
                       AND f.label = EXCLUDED.label AND f.refreshed_at = EXCLUDED.refreshed_at)
                RETURNING source
            """,
                (
                    member.deployment_id,
                    resource.backend,
                    item.edition.version,
                    resource.parts[0],
                    resource.generation,
                    item.edition.proof,
                    item.info.label,
                    item.info.refreshed_at,
                ),
            )
            record = cursor.fetchone()
            if record is None:
                return None
            cursor.execute(
                """
                INSERT INTO metadata.immutable_offers AS p
                   (source, generation, epoch, route_id, incarnation, operations, traits)
                VALUES (%s,%s,%s,%s,%s,%s,%s)
                ON CONFLICT (source,route_id)
                DO UPDATE SET publication=DEFAULT, generation=EXCLUDED.generation,
                      epoch=EXCLUDED.epoch, incarnation=EXCLUDED.incarnation,
                      operations=EXCLUDED.operations, traits=EXCLUDED.traits
                WHERE (p.epoch, p.incarnation, p.generation, p.operations, p.traits)
                  IS DISTINCT FROM (EXCLUDED.epoch, EXCLUDED.incarnation, EXCLUDED.generation,
                                    EXCLUDED.operations, EXCLUDED.traits)
                RETURNING publication
            """,
                (
                    record["source"],
                    resource.generation,
                    member.epoch,
                    member.route_id,
                    member.incarnation,
                    values(item.offer.operations),
                    values(item.offer.traits),
                ),
            )
            row = cursor.fetchone()
            if row is None:
                cursor.execute(
                    "SELECT publication FROM metadata.immutable_offers WHERE source=%s AND route_id=%s",
                    (record["source"], member.route_id),
                )
                row = cursor.fetchone()
            self.routes.local.guard(cursor, role="api")
            return row["publication"]

    def _withdraw(self, keep: list[int]) -> None:
        member = self.member
        with self.routes.transaction() as cursor:
            self.routes.local.guard(cursor, role="api", existing=True)
            cursor.execute(
                """
                DELETE FROM metadata.immutable_offers
                WHERE epoch=%s AND route_id=%s AND incarnation=%s
                  AND NOT (publication = ANY(%s::bigint[]))
            """,
                (member.epoch, member.route_id, member.incarnation, keep),
            )

    def refresh(self) -> tuple[int, ...]:
        """Retire failed or absent local resources independently of healthy siblings."""
        with self._lock:
            keep = []
            for provider in self.registry.for_locality(Locality.IMMUTABLE):
                if provider.files is None or provider.open is None:
                    continue
                try:
                    listings = provider.files.list_available(ReadBudget.start())
                except (SnapshotError, SnapshotReadError):
                    continue
                for info in listings:
                    if not isinstance(info, SnapshotInfo):
                        raise BackendUnavailableError()
                    try:
                        item = Publication.inspect(provider, info)
                    except (SnapshotError, SnapshotReadError):
                        continue
                    number = self._publish(item)
                    if number is not None:
                        keep.append(number)
            self._withdraw(keep)
            return tuple(keep)

    def withdraw(self) -> None:
        with self._lock:
            self._withdraw([])

    @contextmanager
    def serving(self) -> Iterator[tuple[int, ...]]:
        try:
            yield self.refresh()
        finally:
            if self.routes.local.live:
                self.withdraw()
