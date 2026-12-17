"""Current model, target and authoring evidence for a single delivery."""

from contextlib import nullcontext

from schemii.common.connections.models import SCHEMII_CONNECTION_OWNER_ID as POOL
from schemii.common.connections.postgres_store import PostgresConnectionRepository
from schemii.common.connections.store import ConnectionNotFoundError
from schemii.schemoo.models import ModelSummary
from schemii.schemoo.store import PostgresModelRepository

# A single metadata statement, without credential, layout or definition reads.
# A matching private profile wins over a managed profile with the same ID.
_DECISION = f"""
    WITH roles AS (
        SELECT r.id FROM metadata.auth_roles r
        JOIN metadata.auth_user_roles ur ON ur.role_id = r.id
        JOIN metadata.auth_accounts a ON a.user_id = ur.user_id
        WHERE %(enabled)s AND a.user_id = %(actor)s AND NOT a.disabled
          AND r.capabilities ? 'schemoo:access'
    ), models AS (
        SELECT {", ".join(ModelSummary.model_fields)} FROM schemoo.models
        WHERE owner_id = %(actor)s AND id = ANY(%(models)s::text[])
    ), profiles AS (
        SELECT DISTINCT ON (p.id) p.* FROM metadata.postgres_connections p
        WHERE (p.id = ANY(%(profiles)s::text[]) OR p.id IN (SELECT connection_id FROM models))
          AND (NOT %(enabled)s OR EXISTS (SELECT 1 FROM roles))
          AND (p.owner_id = %(actor)s OR (p.owner_id = %(pool)s AND EXISTS (
              SELECT 1 FROM roles r JOIN metadata.auth_role_connections g ON g.role_id = r.id
              WHERE g.owner_id = p.owner_id AND g.connection_id = p.id AND g.allow_authoring
          )))
        ORDER BY p.id, (p.owner_id = %(actor)s) DESC
    )
    SELECT ARRAY(SELECT to_jsonb(m) FROM models m) AS models,
           ARRAY(SELECT to_jsonb(p) FROM profiles p) AS profiles
"""


def _managed(store, owner):
    return {
        grant["connection_id"]
        for _, role in store._memory_roles_for(owner)
        if "schemoo:access" in role["capabilities"]
        for grant in role["connections"]
        if grant["owner_id"] == POOL and grant["allow_authoring"]
    }


def delivery_inventory(services, owner, keys, *, cursor=None):
    """Resolve only previously disclosed IDs, never a replacement selection."""
    models = services.models
    connections = services.connections
    enabled = connections.for_product("schemoo").requires_account
    model_ids = {key for key in keys if key.startswith("model_")}
    profile_ids = set(keys) - model_ids
    if cursor is not None or isinstance(models, PostgresModelRepository):
        # After a destination lock wait, use the writer's fresh statement
        # snapshot. Do not lock other profiles behind the locked model or
        # borrow another metadata connection from a capacity-one pool.
        with (
            nullcontext(cursor) if cursor is not None else models._transaction()
        ) as reader:
            reader.execute(
                _DECISION,
                dict(
                    actor=owner,
                    pool=POOL,
                    enabled=enabled,
                    models=list(model_ids),
                    profiles=list(profile_ids),
                ),
            )
            row = reader.fetchone()
        return (
            [ModelSummary.model_validate(m) for m in row["models"]],
            [
                PostgresConnectionRepository.profile_from_row(
                    dict(p, credential_stored=False)
                )
                for p in row["profiles"]
            ],
        )

    # The memory picker and library can wait independently. Resolve the
    # selected pairs again together after those reads, without target I/O.
    repository = connections._repository
    auth = connections._auth.store if enabled else None
    library = models.list(owner, model_ids) if model_ids else []
    needed = profile_ids | {m.connection_id for m in library}
    if auth:
        with auth.lock:
            managed = needed & _managed(auth, owner)
        candidates = repository.list_for_picker(owner, managed)
    else:
        candidates = repository.list(owner)
    selected = needed.intersection(item.id for item in candidates)
    with models._lock, repository._lock, auth.lock if auth else nullcontext():
        if auth and "schemoo:access" not in auth.memory_capabilities(owner):
            return [], []
        managed = _managed(auth, owner) if auth else set()
        current = models.summaries_for((owner, m.id) for m in library)
        visible = []
        for key in selected:
            try:
                profile = repository.get(owner, key)
            except ConnectionNotFoundError:
                if key not in managed:
                    continue
                try:
                    profile = repository.get(POOL, key)
                except ConnectionNotFoundError:
                    continue
            visible.append(profile)
        return current.values(), visible
