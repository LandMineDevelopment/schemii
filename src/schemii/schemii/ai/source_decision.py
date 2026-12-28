"""Decide Schemii source authority together at delivery and at approved writes."""

from __future__ import annotations

from collections.abc import Iterable
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import datetime, timezone
from hashlib import sha256
from typing import Any

from schemii.common.ai.authorization import memory_profiles, profile_query, profile_rows
from schemii.common.ai.targets import assistant_session, fingerprint, needs_working_session
from schemii.common.api.errors import ApiProblem
from schemii.common.connections.models import is_file_id
from schemii.common.connections.operations import (
    TargetBinding,
    TargetChangedError,
    TargetOperation,
    required_grants,
)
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


def _profiles(connections, actor, ids, *, cursor=None):
    repository = connections._repository
    auth = connections._auth
    store = auth.store if auth is not None and auth.enabled else None
    if isinstance(repository, InMemoryConnectionRepository):
        with repository._lock, store.lock if store else nullcontext():
            return memory_profiles(repository, store, actor, "schemii", ids)

    profiles, params = profile_query(actor, "schemii", store is not None)
    sql = f"WITH requested(id) AS (SELECT unnest(%s::text[])), sources AS ({profiles}) SELECT * FROM sources"
    params = (list(ids), *params)
    if cursor is not None:
        cursor.execute(sql, params)
        rows = cursor.fetchall()
    elif store:
        rows = store.query(sql, params)
    else:
        with repository._transaction() as db, db.cursor() as cursor:
            cursor.execute(sql, params)
            rows = cursor.fetchall()
    return profile_rows(rows)


def _check(connections, actor, profile, grants, operations=(), *, expected=None, cursor=None):
    # Recheck all operations on one role, even when the assistant retained
    # multiple observations of the same profile across different actions.
    working = needs_working_session("schemii", profile.id)
    also = (*operations, *CATALOG_OPERATIONS) if working else tuple(operations)
    flags = required_grants("schemii", (TargetOperation.AI_READ, *also))
    grant = (next((g for g in grants if all(g.get(flag) is True for flag in flags)), None)
             if is_file_id(profile.id) else next(iter(grants), None))
    if working:
        session = assistant_session.get()
        if not session or not grant:
            raise TargetChangedError()
        grant = session.connection_access(
            connections._auth, actor, profile.id, "schemii", required=flags,
            role_id=grant["role_id"], cursor=cursor,
        )
    return connections.check_profile_operation(
        actor, "schemii", profile, TargetOperation.AI_READ, also=also,
        grant=grant, expected=expected,
    )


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
    for profile, rights in _profiles(connections, actor, ids):
        try:
            with discovery_errors():
                binding = _check(connections, actor, profile, rights)
                live = grants.get(binding, set()) if grants else set()
                if live:
                    _check(connections, actor, profile, rights, live, expected=binding)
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
                    _check(connections, actor, profile, rights, operations | live, expected=binding)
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
    for profile, rights in profiles:
        source = expected.get(profile.id)
        required = {TargetOperation(key) for key in source.operations} if source else set()
        destination = target if target and profile.id == target.identity.profile_id else None
        binding = _check(connections, actor, profile, rights,
                         required.union(operations) if destination else required, expected=destination, cursor=cursor)
        if source and ApprovedSource.capture(binding, profile.created_at, required) != source:
            raise TargetChangedError()
