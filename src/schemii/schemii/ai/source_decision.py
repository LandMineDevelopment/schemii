"""Decide Schemii source authority together at delivery and at approved writes."""

from __future__ import annotations

from collections.abc import Iterable
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import datetime, timezone
from hashlib import sha256
from typing import Any

from schemii.common.ai.targets import fingerprint
from schemii.common.api.errors import ApiProblem
from schemii.common.connections.models import SCHEMII_CONNECTION_OWNER_ID as POOL
from schemii.common.connections.operations import (
    TargetBinding,
    TargetChangedError,
    TargetOperation,
)
from schemii.common.connections.postgres_store import PostgresConnectionRepository
from schemii.common.connections.routes import discovery_errors
from schemii.common.connections.service import (
    ConnectionService,
    LockedConnection,
    ProductConnectionAccess,
)
from schemii.common.connections.store import (
    ConnectionNotFoundError,
    InMemoryConnectionRepository,
)

CATALOG_OPERATIONS = (TargetOperation.INSPECT_CATALOG, TargetOperation.INSPECT_READABLE)
DIRECT_OPERATIONS = {
    "schemii_query_activity": (TargetOperation.CONSOLE_READ,),
    "schemii_list_relations": CATALOG_OPERATIONS,
    "schemii_get_migration_plan": (TargetOperation.MIGRATION_REVIEW,),
    "schemii_migration_status": (TargetOperation.MIGRATION_REVIEW,),
}


@dataclass(frozen=True)
class LiveSource:
    """A catalog, direct tool or result with its delivery-time authority."""

    digest: str
    tool: str | None = None
    result: TargetOperation | None = None


# Use the same private-first resolution and same-role authoring rule as
# ProductConnectionAccess. Read only the requested profiles, never credentials.
# A background assistant turn has an actor, not a browser session token.
_PROFILES = """
    WITH roles AS (
        SELECT r.id
        FROM metadata.auth_accounts a
        JOIN metadata.auth_user_roles ur ON ur.user_id = a.user_id
        JOIN metadata.auth_roles r ON r.id = ur.role_id
        WHERE a.user_id = %(actor)s AND NOT a.disabled
          AND r.capabilities ? 'schemii:access'
    )
    SELECT DISTINCT ON (p.id) p.*, false AS credential_stored
    FROM metadata.postgres_connections p
    WHERE p.id = ANY(%(ids)s::text[]) AND (
        (p.owner_id = %(actor)s AND (NOT %(authenticated)s OR EXISTS (SELECT 1 FROM roles)))
        OR (p.owner_id = %(pool)s AND %(authenticated)s AND EXISTS (
            SELECT 1 FROM roles r
            JOIN metadata.auth_role_connections g ON g.role_id = r.id
            WHERE g.owner_id = %(pool)s AND g.connection_id = p.id AND g.allow_authoring
        ))
    )
    ORDER BY p.id, (p.owner_id = %(actor)s) DESC
"""


def _profiles(connections, actor, ids, *, cursor=None):
    repository = connections._repository
    auth = connections._auth
    store = auth.store if auth is not None and auth.enabled else None
    if isinstance(repository, InMemoryConnectionRepository):
        # All products lock profiles before auth. Copy only this actor's
        # evidence here and apply backend policy after releasing both locks.
        with repository._lock, store.lock if store else nullcontext():
            managed = set()
            if store:
                roles = [
                    role
                    for role in store.memory_actor_roles(actor).values()
                    if "schemii:access" in role["capabilities"]
                ]
                if not roles:
                    return []
                managed = {
                    g["connection_id"]
                    for role in roles
                    for g in role["connections"]
                    if g["owner_id"] == POOL and g["allow_authoring"]
                }
            personal = repository._records.get(actor, {})
            pool = repository._records.get(POOL, {})
            profiles = []
            for key in ids:
                record = personal.get(key)
                if record is None and key in managed:
                    record = pool.get(key)
                if record is not None:
                    profiles.append(record.profile.model_copy())
            return profiles

    params = dict(
        actor=actor, ids=list(ids), pool=POOL, authenticated=store is not None
    )
    if cursor is not None:
        cursor.execute(_PROFILES, params)
        rows = cursor.fetchall()
    elif store:
        rows = store.query(_PROFILES, params)
    else:
        with repository._transaction() as db, db.cursor() as cursor:
            cursor.execute(_PROFILES, params)
            rows = cursor.fetchall()
    return [PostgresConnectionRepository.profile_from_row(row) for row in rows]


def current_targets(
    connections: ConnectionService, actor: str, bindings: Iterable[TargetBinding]
) -> dict[TargetBinding, datetime]:
    """Intersect the last metadata snapshot with current backend and product policy."""
    return source_snapshot(connections, actor, bindings, ())[0]


def source_snapshot(
    connections: ConnectionService,
    actor: str,
    bindings: Iterable[TargetBinding],
    retained: Iterable[ApprovedSource],
    *, grants: dict[TargetBinding, set[TargetOperation]] | None = None,
) -> tuple[dict[TargetBinding, datetime], dict[ApprovedSource, TargetBinding]]:
    """Resolve retained inputs and this chat's own sources in one final read."""
    expected = set(bindings)
    ids = {binding.identity.profile_id for binding in expected}
    by_profile: dict[str, list[ApprovedSource]] = {}
    for source in retained:
        by_profile.setdefault(source.profile_id, []).append(source)
    ids.update(by_profile)
    if not ids:
        return {}, {}
    current = {}
    matched = {}
    for profile in _profiles(connections, actor, ids):
        try:
            with discovery_errors():
                binding = connections.check_profile_operation(
                    actor, "schemii", profile, TargetOperation.AI_READ
                )
                if grants:
                    for operation in grants.get(binding, ()):
                        connections.check_profile_operation(actor, "schemii", profile, operation, expected=binding)
        except ApiProblem:
            continue
        if binding in expected:
            current[binding] = profile.created_at
        for source in by_profile.get(profile.id, ()):
            try:
                operations = {TargetOperation(key) for key in source.operations}
                if (
                    ApprovedSource.capture(binding, profile.created_at, operations)
                    != source
                ):
                    continue
                with discovery_errors():
                    for operation in operations:
                        connections.check_profile_operation(
                            actor, "schemii", profile, operation, expected=binding
                        )
            except (ApiProblem, ValueError):
                continue
            current[binding] = profile.created_at
            matched[source] = binding
    return current, matched


@dataclass(frozen=True)
class ApprovedSource:
    """Only the lookup key and opaque comparison evidence travel with the job."""

    profile_id: str
    digest: str
    operations: tuple[str, ...]

    @classmethod
    def capture(
        cls,
        binding: TargetBinding,
        created_at: datetime,
        operations: Iterable[TargetOperation],
    ):
        keys = tuple(sorted(op.value for op in operations))
        version = "|".join(
            (
                fingerprint(binding),
                created_at.astimezone(timezone.utc).isoformat(),
                *keys,
            )
        )
        return cls(
            binding.identity.profile_id, sha256(version.encode()).hexdigest(), keys
        )


def check_retained_sources(
    access: ProductConnectionAccess,
    binding: TargetBinding,
    sources: tuple[ApprovedSource, ...],
) -> None:
    """Every assistant receipt includes its destination, even for a single source."""
    if (
        not isinstance(sources, tuple)
        or not all(isinstance(source, ApprovedSource) for source in sources)
        or not any(
            source.profile_id == binding.identity.profile_id for source in sources
        )
    ):
        raise TargetChangedError()
    try:
        check_mutation_sources(
            access._connections, binding.actor_id, sources, cursor=None, target=binding
        )
    except ValueError as error:
        raise TargetChangedError() from error


def check_approved_sources(
    access: ProductConnectionAccess,
    actor: str,
    sources: tuple[ApprovedSource, ...],
    *,
    locked: LockedConnection | None = None,
) -> None:
    """Recheck exactly the contributing profiles, including the destination,
    in one snapshot after any queue or writer wait. No AI history lookup.
    """
    if not sources:
        return
    check_mutation_sources(
        access._connections, actor, sources, cursor=locked.cursor if locked else None
    )


def check_mutation_sources(
    connections: ConnectionService,
    actor: str,
    sources: tuple[ApprovedSource, ...],
    *,
    cursor: Any | None,
    target: TargetBinding | None = None,
    operations: tuple[TargetOperation, ...] = (),
) -> None:
    """Use the writer's snapshot for actor, selected target and all other inputs."""
    expected = {source.profile_id: source for source in sources}
    ids = set(expected)
    if target is not None:
        ids.add(target.identity.profile_id)
    if not ids:
        # Creating a profile or detached design can have no previous sources.
        auth = connections._auth
        if auth is not None and auth.enabled:
            allowed = (
                auth.lock_capability(cursor, actor, "schemii:access")
                if cursor is not None
                else "schemii:access" in auth.capabilities(actor)
            )
            if not allowed:
                raise ConnectionNotFoundError("PostgreSQL connection was not found")
        return

    profiles = _profiles(connections, actor, ids, cursor=cursor)
    if len(expected) != len(sources) or len(profiles) != len(ids):
        raise TargetChangedError()
    for profile in profiles:
        binding = connections.check_profile_operation(
            actor, "schemii", profile, TargetOperation.AI_READ
        )
        required = set()
        source = expected.get(profile.id)
        if source is not None:
            required.update(TargetOperation(key) for key in source.operations)
            if ApprovedSource.capture(binding, profile.created_at, required) != source:
                raise TargetChangedError()
        if target is not None and profile.id == target.identity.profile_id:
            target.require_current(binding)
            required.update(operations)
        for operation in required:
            connections.check_profile_operation(
                actor, "schemii", profile, operation, expected=binding
            )
