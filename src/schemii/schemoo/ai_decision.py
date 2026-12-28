"""Current model, target and authoring evidence for a single delivery."""

from contextlib import nullcontext

from schemii.common.ai.authorization import memory_profiles, profile_query, profile_rows
from schemii.common.ai.targets import assistant_grants
from schemii.schemoo.models import ModelSummary
from schemii.schemoo.store import PostgresModelRepository


def _decision(services, owner, keys, cursor):
    """Revalidate only disclosed IDs after a destination lock wait."""
    models, connections = services.models, services.connections
    enabled = connections.for_product("schemoo").requires_account
    model_ids = {key for key in keys if key.startswith("model_")}
    profile_ids = set(keys) - model_ids
    if cursor is not None or isinstance(models, PostgresModelRepository):
        # No second checkout or locks on contributors behind a locked model.
        profiles, params = profile_query(owner, "schemoo", enabled)
        with (
            nullcontext(cursor) if cursor is not None else models._transaction()
        ) as reader:
            reader.execute(
                f"""
                WITH models AS (
                    SELECT {", ".join(ModelSummary.model_fields)} FROM schemoo.models
                    WHERE owner_id = %s AND id = ANY(%s::text[])
                ), requested(id) AS (
                    SELECT unnest(%s::text[]) UNION SELECT connection_id FROM models
                ), profiles AS ({profiles})
                SELECT ARRAY(SELECT to_jsonb(m) FROM models m) AS models,
                       ARRAY(SELECT to_jsonb(p) FROM profiles p) AS profiles
                """,
                (owner, list(model_ids), list(profile_ids), *params),
            )
            row = reader.fetchone()
        return [ModelSummary.model_validate(m) for m in row["models"]], profile_rows(row["profiles"])

    repository = connections._repository
    auth = connections._auth.store if enabled else None
    with models._lock, repository._lock, auth.lock if auth else nullcontext():
        library = models.summaries_for((owner, key) for key in model_ids).values()
        needed = profile_ids | {m.connection_id for m in library}
        return library, memory_profiles(repository, auth, owner, "schemoo", needed)


def delivery_inventory(services, owner, keys, *, models=True, cursor=None):
    if keys is None:
        library = services.models.list(owner) if models else ()
        visible = services.connections.for_product("schemoo").list(owner)
        grants = assistant_grants(services.connections._auth, owner, "schemoo", visible)
        return library, ((p, grants.get(p.id)) for p in visible)

    library, visible = _decision(services, owner, keys, cursor)
    # Schemoo needs the same analytics + AI rights for every assistant read.
    return library, ((p, next(iter(grants), None)) for p, grants in visible)
