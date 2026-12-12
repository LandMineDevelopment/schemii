"""Read the current actor's installation AI grants for one security decision."""

from schemii.common.ai.instance_provider_store import (
    PostgresInstanceAiProviderStore,
    _public_grant,
    _public_role_grant,
)
from schemii.common.connections.models import SCHEMII_CONNECTION_OWNER_ID


# A direct grant needs product access through any current role. An inherited
# grant needs the product and managed source on the *granting* role, matching
# role_has_instance_scope. Never join dashboards into the result (one source
# can have many reports). Keep direct grants first when binding a running turn.
_GRANTS = """
    WITH actor_roles AS (
        SELECT r.id, r.capabilities
        FROM metadata.auth_accounts a
        JOIN metadata.auth_user_roles ur ON ur.user_id = a.user_id
        JOIN metadata.auth_roles r ON r.id = ur.role_id
        WHERE %(enabled)s AND a.user_id = %(owner)s AND NOT a.disabled
    ), eligible AS (
        SELECT g.provider_id, NULL::text AS role_id, g.product,
               g.connection_owner_id, g.connection_id, g.model_id, g.reasoning_effort, g.revision
        FROM metadata.ai_instance_provider_grants g
        WHERE g.user_id = %(owner)s AND (NOT %(enabled)s OR EXISTS (
            SELECT 1 FROM actor_roles r WHERE r.capabilities ? (g.product || ':access')
        ))
        UNION ALL
        SELECT g.provider_id, g.role_id, g.product,
               g.connection_owner_id, g.connection_id, g.model_id, g.reasoning_effort, g.revision
        FROM metadata.ai_instance_provider_role_grants g
        JOIN actor_roles r ON r.id = g.role_id
        LEFT JOIN metadata.auth_role_connections c
          ON c.role_id = g.role_id AND c.owner_id = g.connection_owner_id
         AND c.connection_id = g.connection_id AND c.allow_authoring
        WHERE r.capabilities ? (g.product || ':access')
          AND CASE
              WHEN g.connection_id IS NULL THEN g.product = 'schemii' AND g.connection_owner_id IS NULL
              WHEN g.connection_owner_id <> %(pool)s THEN false
              WHEN c.role_id IS NOT NULL THEN g.product <> 'schemer' OR r.capabilities ? 'schemer:author'
              ELSE g.product = 'schemer' AND EXISTS (
                  SELECT 1 FROM metadata.auth_role_dashboards d
                  WHERE d.role_id = g.role_id AND d.connection_owner_id = g.connection_owner_id
                    AND d.connection_id = g.connection_id
              )
          END
    )
    SELECT g.* FROM eligible g
    JOIN metadata.ai_instance_provider_credentials p ON p.provider_id = g.provider_id
    WHERE p.ciphertext IS NOT NULL AND g.provider_id = ANY(%(providers)s)
      AND (%(generation)s::bigint IS NULL OR p.generation = %(generation)s)
      AND (NOT %(scoped)s OR (
          g.product = %(product)s AND g.connection_owner_id IS NOT DISTINCT FROM %(source_owner)s
          AND g.connection_id IS NOT DISTINCT FROM %(source)s
      ))
    ORDER BY g.role_id NULLS FIRST
"""


def role_has_instance_scope(role, product, connection_owner_id, connection_id):
    """A role's AI permission must share its app and managed profile authority."""
    if f"{product}:access" not in role.get("capabilities", ()):
        return False
    if connection_id is None:
        return product == "schemii" and connection_owner_id is None
    if connection_owner_id != SCHEMII_CONNECTION_OWNER_ID:
        return False
    if any(
        grant["owner_id"] == connection_owner_id
        and grant["connection_id"] == connection_id
        and grant["allow_authoring"]
        for grant in role.get("connections", ())
    ):
        return product != "schemer" or "schemer:author" in role.get("capabilities", ())
    return product == "schemer" and any(
        grant["connection_owner_id"] == connection_owner_id
        and grant["connection_id"] == connection_id
        for grant in role.get("dashboards", ())
    )


def _memory_grants(store, auth, owner, providers, scope, generation):
    enabled = auth is not None and auth.enabled
    roles = auth.store.memory_actor_roles(owner) if enabled else {}
    capabilities = {cap for role in roles.values() for cap in role["capabilities"]}
    with store._lock:
        connected = {
            provider
            for provider in providers
            if store.status(provider)["connected"]
            and (generation is None or store.generation(provider) == generation)
        }

        def matches(key):
            return key[0] in connected and (scope is None or key[2:5] == scope)

        direct = [
            (key, value["revision"])
            for key, value in store._grants.items()
            if key[1] == owner
            and matches(key)
            and (not enabled or f"{key[2]}:access" in capabilities)
        ]
        inherited = [
            (key, revision)
            for key, revision in store._role_grants.items()
            if key[1] in roles
            and matches(key)
            and role_has_instance_scope(roles[key[1]], *key[2:5])
        ]
    return direct, sorted(inherited, key=lambda item: item[0][1])


def read_instance_grants(store, auth, owner, providers, scope=None, *, generation=None):
    """Resolve connected providers together. A detached scope is never a wildcard."""
    if isinstance(store, PostgresInstanceAiProviderStore):
        product, source_owner, source = (
            scope if scope is not None else (None, None, None)
        )
        params = dict(
            owner=owner,
            enabled=auth is not None and auth.enabled,
            pool=SCHEMII_CONNECTION_OWNER_ID,
            providers=list(providers),
            scoped=scope is not None,
            product=product,
            source_owner=source_owner,
            source=source,
            generation=generation,
        )
        with store._connection_factory() as connection, connection.cursor() as cursor:
            cursor.execute(_GRANTS, params)
            rows = cursor.fetchall()
        direct, inherited = [], []
        for row in rows:
            role_id = row["role_id"]
            key = (
                row["provider_id"],
                role_id or owner,
                row["product"],
                row["connection_owner_id"],
                row["connection_id"],
                row["model_id"],
                row["reasoning_effort"],
            )
            (direct if role_id is None else inherited).append((key, row["revision"]))
    else:
        direct, inherited = _memory_grants(
            store, auth, owner, providers, scope, generation
        )

    result = {}
    for key, revision in direct:
        grant = _public_grant(
            key[1:5],
            provider_id=key[0],
            model_id=key[5],
            reasoning_effort=key[6],
            revision=revision,
        )
        result.setdefault(key[0], []).append({**grant, "source": "user"})
    for key, revision in inherited:
        result.setdefault(key[0], []).append(
            {**_public_role_grant(key, revision), "source": "role"}
        )
    return result
