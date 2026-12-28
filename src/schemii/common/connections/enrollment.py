"""Enroll an operator publication only on its live, revalidated owner."""

from __future__ import annotations

from dataclasses import dataclass
from hashlib import sha256
from typing import Any
from uuid import UUID

from schemii.common.auth.service import PROVISION_CAPABILITY
from schemii.common.backends import TargetOperation as Op, TargetResource
from schemii.common.backends.files import WritableInfo
from schemii.common.backends.placement import Locality, PlacementRequirement
from schemii.common.metadata.membership import MemberRef, MembershipLost
from schemii.common.metadata.publications import Edition

from .directory import Directory
from .models import ManagedSnapshotProfile


def working(
    directory: Directory, actor: str, key: str | None = None, *, cursor: Any = None
) -> list[dict]:
    if cursor is None:
        with directory.routes.transaction() as db:
            return working(directory, actor, key, cursor=db)
    directory.routes.local.guard(cursor, role="api")
    directory.connections._require_admin(actor, cursor=cursor)
    ref = directory.files.publications.member
    cursor.execute(
        """
        SELECT f.writable_id,f.public_label,c.generation,c.backend,c.profile_version
          FROM metadata.store_resources f
          JOIN metadata.store_custody c USING(authority)
          JOIN metadata.app_members m ON (m.route_id,m.incarnation,m.epoch)
            = (c.route_id,c.incarnation,c.epoch)
         WHERE c.deployment_id=%s AND c.epoch=%s AND c.state='serving'
           AND m.state='ready' AND m.expires_at>clock_timestamp()
           AND m.roles @> ARRAY['api','custody']::text[]
           AND (%s::text IS NULL OR f.writable_id=%s)
         ORDER BY f.public_label,f.writable_id
    """,
        (ref.deployment_id, ref.epoch, key, key),
    )
    return cursor.fetchall()


def approved_working(directory: Directory, actor: str) -> list[WritableInfo]:
    return [
        WritableInfo(row["writable_id"], row["public_label"])
        for row in working(directory, actor)
    ]


def approved_snapshots(directory: Directory, actor: str):
    providers = {
        p.backend
        for p in directory.connections.backends.for_locality(Locality.IMMUTABLE)
        if p.profile_type is ManagedSnapshotProfile
    }
    after = None
    while True:
        page = directory.files.available(actor, after=after)
        for after, entry in page:
            if entry.backend in providers:
                yield entry.info
        if len(page) < 128:
            return


@dataclass(frozen=True)
class Enrollment:
    backend: str
    version: int
    key: str
    generation: int
    revision: int
    writable: bool

    @property
    def path(self) -> str:
        return (
            "/api/v1/admin/schemii-working-copies"
            if self.writable
            else "/api/v1/admin/schemii-snapshots"
        )

    def evidence(self) -> bytes:
        return sha256(
            repr(
                (
                    self.backend,
                    self.version,
                    self.key,
                    self.generation,
                    self.revision,
                    self.writable,
                )
            ).encode()
        ).digest()

    def select(
        self, directory: Directory, cursor: Any, operation: UUID, *, locked: bool
    ) -> tuple[MemberRef, int]:
        if self.writable:
            need = PlacementRequirement(
                TargetResource(self.backend, (self.key,)),
                self.version,
                Locality.EXCLUSIVE,
                frozenset({Op.ASSIGN_ROLE}),
                frozenset(),
            )
            row, node = directory.stores.owner(cursor, need, locked=locked)
            if row["generation"] != self.generation:
                raise MembershipLost("Working copy changed")
            return node, self.generation
        row = directory.files.select(
            cursor,
            operation,
            self.backend,
            self.version,
            self.key,
            self.generation,
            locked=locked,
        )
        member = directory.files.publications.member
        return MemberRef(
            member.deployment_id, member.epoch, row["route_id"], row["incarnation"]
        ), row["publication"]


def enroll(
    directory: Directory, cursor: Any, actor: str, key: str, reference: str | None
) -> Enrollment:
    auth = directory.connections._auth
    if not auth:
        raise PermissionError
    revision = auth.capability_revision(actor, (PROVISION_CAPABILITY,), cursor=cursor)
    if revision is None:
        raise PermissionError
    if reference is None:
        rows = working(directory, actor, key, cursor=cursor)
        if len(rows) != 1:
            raise MembershipLost("Missing working copy")
        row = rows[0]
        return Enrollment(
            row["backend"],
            row["profile_version"],
            key,
            row["generation"],
            revision,
            True,
        )
    backend, _, generation = reference.partition(":")
    providers = [
        p
        for p in directory.connections.backends.for_locality(Locality.IMMUTABLE)
        if (
            p.backend == backend
            if backend
            else p.profile_type is ManagedSnapshotProfile
        )
    ]
    if (
        len(providers) != 1
        or not generation.isascii()
        or not generation.isdecimal()
        or not 0 < int(generation) < 2**63
    ):
        raise PermissionError
    provider = providers[0]
    return Enrollment(
        provider.backend,
        provider.profile_version,
        key,
        int(generation),
        revision,
        False,
    )


def register(request, actor, service, key, generation, options):
    sources = request.app.state.services.connections
    directory = sources.directory
    if directory is None:
        return service.register(actor, key, generation, **options)
    handoff = getattr(request.state, "enrollment", None)
    if not handoff:
        raise MembershipLost("Select the publication again")
    record, dispatch, session = handoff
    if (
        dispatch.selection.actor != actor
        or record.key != key
        or record.writable != (generation is None)
        or (generation is not None and generation != record.generation)
    ):
        raise MembershipLost("Publication changed")

    def check(cursor, result):
        session.require_on_cursor(cursor, actor, pin=True)
        directory.routes.local.guard(cursor, role="api")
        metadata = result.metadata
        if (
            metadata.backend != record.backend
            or metadata.profile_version != record.version
        ):
            raise MembershipLost("Publication changed")
        revision = sources._auth.capability_revision(
            actor, (PROVISION_CAPABILITY,), cursor=cursor
        )
        if revision != record.revision:
            raise MembershipLost("Authorization changed")
        node, number = record.select(directory, cursor, dispatch.operation, locked=True)
        if (
            node != directory.routes.local.ref
            or number != dispatch.selection.publication
        ):
            raise MembershipLost("Owner changed")
        if record.writable:
            custody.pin(cursor, custody.file, existing=False)
        else:
            provider = next(
                p
                for p in sources.backends.for_locality(Locality.IMMUTABLE)
                if p.backend == metadata.backend
                and p.profile_version == metadata.profile_version
            )
            cursor.execute(
                """
                SELECT proof FROM metadata.immutable_sources f JOIN metadata.immutable_offers p USING(source)
                WHERE p.publication=%s AND f.generation=p.generation
            """,
                (number,),
            )
            row = cursor.fetchone()
            if (
                not row
                or bytes(row["proof"])
                != Edition.from_registration(provider, result).proof
            ):
                raise MembershipLost("Publication changed")

    if record.writable:
        resource = TargetResource(record.backend, (record.key,))
        for holder in sources.custodians:
            if (
                holder.stamp.generation == record.generation
                and holder.stamp.owner == dispatch.selection.ticket.owner
                and any(item.resource == record.key for item in holder.image.files)
            ):
                with holder.use(resource) as custody:
                    return service.register(actor, key, pin=check, **options)
        raise MembershipLost("No live working copy")
    return service.register(actor, key, generation, pin=check, **options)
