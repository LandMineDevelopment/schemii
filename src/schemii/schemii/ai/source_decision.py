"""One delivery-time decision for the profiles disclosed by a Schemii response."""

from collections.abc import Iterable
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import datetime

from schemii.common.api.errors import ApiProblem
from schemii.common.connections.models import SCHEMII_CONNECTION_OWNER_ID as POOL
from schemii.common.connections.operations import TargetBinding, TargetOperation
from schemii.common.connections.postgres_store import PostgresConnectionRepository
from schemii.common.connections.routes import discovery_errors
from schemii.common.connections.service import ConnectionService
from schemii.common.connections.store import InMemoryConnectionRepository


DIRECT_OPERATIONS = {
    "schemii_query_activity": TargetOperation.CONSOLE_READ,
    "schemii_list_relations": TargetOperation.INSPECT_CATALOG,
    "schemii_get_migration_plan": TargetOperation.MIGRATION_REVIEW,
    "schemii_migration_status": TargetOperation.MIGRATION_REVIEW,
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


def _profiles(connections, actor, ids):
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
    if store:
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
    expected = set(bindings)
    ids = {binding.identity.profile_id for binding in expected}
    if not ids:
        return {}
    current = {}
    for profile in _profiles(connections, actor, ids):
        try:
            with discovery_errors():
                binding = connections.check_profile_operation(
                    actor, "schemii", profile, TargetOperation.AI_READ
                )
        except ApiProblem:
            continue
        if binding in expected:
            current[binding] = profile.created_at
    return current
