"""Read one current report decision. Never reuse it across access checks."""

from contextlib import nullcontext
from hashlib import sha256

from schemii.common.auth.store import authoring_order
from schemii.common.connections.models import SCHEMII_CONNECTION_OWNER_ID, is_file_id
from schemii.common.connections.postgres_store import PostgresConnectionRepository
from schemii.common.connections.store import ConnectionNotFoundError
from schemii.schemer.dashboard_store import (
    DashboardNotFoundError,
    PostgresDashboardRepository,
)


def _principal(actor, token):
    return dict(
        actor=actor, token=sha256(token.encode()).hexdigest() if token else None
    )


# Private authoring uses the union of the actor's product rights. A managed
# profile additionally requires both rights and allow_authoring on ONE role.
_AUTHOR = """
    WITH roles AS (
        SELECT r.id, r.capabilities, r.capabilities ? 'schemer:access' AS access,
               r.capabilities ? 'schemer:author' AS author
        FROM metadata.auth_sessions s
        JOIN metadata.auth_accounts a ON a.user_id = s.user_id
        JOIN metadata.auth_user_roles ur ON ur.user_id = a.user_id
        JOIN metadata.auth_roles r ON r.id = ur.role_id
        WHERE s.token_hash = %(token)s AND s.expires_at > extract(epoch FROM statement_timestamp())
          AND a.user_id = %(actor)s AND NOT a.disabled
    ), authorized AS (
        SELECT 1 FROM roles HAVING bool_or(access) AND bool_or(author)
    )
"""

# The outer join distinguishes a revoked session/product from a missing
# connection. Match ProductConnectionAccess.get's private-first resolution.
_SOURCE = f"""
    , to_jsonb(c) AS source_grant,
      metadata.grant_revision(%(actor)s, CASE WHEN p.owner_id = %(pool)s THEN p.id END) AS grant_revision
    FROM authorized
    LEFT JOIN LATERAL (
        SELECT g.* FROM roles r
        JOIN metadata.auth_role_connections g ON g.role_id = r.id
        WHERE r.access AND r.author AND g.allow_authoring
          AND g.owner_id = %(pool)s AND g.connection_id = %(connection)s
          AND (g.connection_id ~ '^pg_' OR g.allow_analytics)
        ORDER BY {authoring_order("schemer")} LIMIT 1
    ) c ON true
    LEFT JOIN metadata.postgres_connections p ON p.id = %(connection)s AND (
        p.owner_id = %(actor)s OR p.owner_id = c.owner_id
    )
    ORDER BY (p.owner_id = %(actor)s) DESC LIMIT 1
"""

_PROFILE = """
    SELECT p.*, EXISTS (
        SELECT 1 FROM metadata.postgres_connection_credentials c
        WHERE c.owner_id = p.owner_id AND c.connection_id = p.id
    ) AS credential_stored
"""
# Resolve the complete versioned profile even for delivery. No credential
# lookup or additional metadata transaction is needed for identity checks.
_IDENTITY = "SELECT p.*, false AS credential_stored"


def read_author(store, actor, token, connection_id=None, *, identity_only=False):
    params = _principal(actor, token)
    if connection_id is None:
        sql = _AUTHOR + "SELECT * FROM authorized"
    else:
        params.update(connection=connection_id, pool=SCHEMII_CONNECTION_OWNER_ID)
        sql = _AUTHOR + (_IDENTITY if identity_only else _PROFILE) + _SOURCE
    rows = store.query(sql, params)
    return rows[0] if rows else None


def read_owned_dashboard(store, actor, token, dashboard_id):
    rows = store.query(
        _AUTHOR
        + """
        SELECT d.* FROM authorized, schemer.dashboards d
        WHERE d.owner_id = %(actor)s AND d.id = %(dashboard)s
        """,
        dict(_principal(actor, token), dashboard=dashboard_id),
    )
    return rows[0] if rows else None


# One statement after all per-dashboard reads. Include competing assignments
# for the requested dashboards, but no other accounts, reports or profiles.
_INVENTORY = (
    _AUTHOR
    + """
    , rights AS (
    SELECT r.id, r.capabilities,
           ARRAY(SELECT to_jsonb(g) - 'role_id'
                 FROM metadata.auth_role_dashboards g
                 WHERE g.role_id = r.id AND g.connection_owner_id = %(pool)s
                   AND g.dashboard_id = ANY(%(dashboards)s::text[])) AS dashboards,
           ARRAY(SELECT to_jsonb(c) - 'role_id'
                 FROM metadata.auth_role_connections c
                 WHERE c.role_id = r.id AND c.owner_id = %(pool)s
                   AND c.connection_id = ANY(%(connections)s::text[])) AS connections
    FROM roles r
    ), resources AS (
        SELECT d.id, d.revision, m.id AS model_id, m.revision AS model_revision,
               m.database, to_jsonb(p) AS profile, to_jsonb(source) AS source,
               metadata.grant_revision(%(actor)s, CASE WHEN p.owner_id = %(pool)s THEN p.id END,
                   CASE WHEN d.id = ANY(%(dashboards)s::text[]) THEN d.id END) AS grant_revision
        FROM unnest(%(ids)s::text[], %(owners)s::text[], %(profile_owners)s::text[],
                    %(profile_ids)s::text[]) w(id, owner_id, profile_owner, profile_id)
        JOIN schemer.dashboards d ON d.id = w.id AND d.owner_id = w.owner_id
        JOIN schemoo.models m ON m.id = d.model_id AND m.owner_id = d.owner_id
        JOIN metadata.postgres_connections p
          ON p.owner_id = w.profile_owner AND p.id = w.profile_id
        JOIN metadata.postgres_connections source
          ON source.owner_id = COALESCE(m.connection_owner_id, m.owner_id)
         AND source.id = m.connection_id
    )
    SELECT ARRAY(SELECT to_jsonb(r) FROM rights r) AS roles,
           ARRAY(SELECT to_jsonb(s) FROM resources s) AS resources
"""
)


def _memory_resources(services, requested):
    dashboards = {}
    for key, (owner, _, _) in requested.items():
        try:
            dashboards[key] = services.dashboards._record(owner, key)
        except DashboardNotFoundError:
            continue
    models = services.models.summaries_for(
        (d.owner_id, d.model_id) for d in dashboards.values()
    )
    rows = []
    for key, dashboard in dashboards.items():
        owner, profile_owner, profile_id = requested[key]
        model = models.get((owner, dashboard.model_id))
        if model is None:
            continue
        try:
            profile = services.connections.get(profile_owner, profile_id)
            source = services.connections.get(
                model.connection_owner_id or owner, model.connection_id
            )
        except ConnectionNotFoundError:
            continue
        rows.append(
            dict(
                id=key,
                revision=dashboard.revision,
                model_id=model.id,
                model_revision=model.revision,
                database=model.database,
                profile=profile,
                source=source,
            )
        )
    return rows


def inventory_decision(services, auth, actor, token, owned, shared, *, cursor=None, listing=False):
    """Read current permissions and report versions at the same point in time."""
    pool = SCHEMII_CONNECTION_OWNER_ID
    requested = {key: (actor, *pair) for key, pair in owned.items()}
    requested.update(
        {
            key: (g["owner_id"], g["connection_owner_id"], g["connection_id"])
            for key, g in shared.items()
        }
    )
    enabled = auth is not None and auth.enabled
    if isinstance(services.dashboards, PostgresDashboardRepository):
        owners, profile_owners, profiles = zip(*requested.values())
        params = dict(
            _principal(actor, token),
            pool=pool,
            dashboards=list(shared),
            connections=list(set(profiles)),
            ids=list(requested),
            owners=list(owners),
            profile_owners=list(profile_owners),
            profile_ids=list(profiles),
        )
        if cursor is not None:
            # The dashboard writer already holds its row lock. Take a fresh
            # statement snapshot after the wait, without locking contributors
            # or borrowing another connection from the metadata pool.
            cursor.execute(_INVENTORY, params)
            row = cursor.fetchone()
        elif enabled:
            (row,) = auth.store.query(_INVENTORY, params)
        else:
            with services.dashboards._transaction() as cursor:
                cursor.execute(_INVENTORY, params)
                row = cursor.fetchone()
        roles = {r["id"]: r for r in row["roles"]}
        resources = row["resources"]
        for item in resources:
            for field in ("profile", "source"):
                item[field] = PostgresConnectionRepository.profile_from_row(
                    dict(item[field], credential_stored=False)
                )
    else:
        # Composed memory dashboards share the model lock. Take no database
        # checkout or target operation while copying this bounded projection.
        with (
            services.models._lock,
            services.dashboards._lock,
            services.connections._repository._lock,
            auth.store.lock if enabled else nullcontext(),
        ):
            resources = _memory_resources(services, requested)
            roles = {}
            if enabled:
                user = auth.resolve(token)
                if not user or user["id"] != actor or user.get("disabled"):
                    return set(), {}
                roles = auth.store.memory_actor_roles(actor)
    allowed = (_dashboard_grants(actor, owned, shared, roles, listing)
               if enabled else dict.fromkeys(owned))
    return set(allowed), {
        r["id"]: dict(r, source_grant=dict(allowed[r["id"]] or {}, grant_revision=r.get("grant_revision", 0)))
        for r in resources if r["id"] in allowed
    }


def _dashboard_grants(actor, owned, shared, roles, listing):
    pool = SCHEMII_CONNECTION_OWNER_ID
    capabilities, managed = set(), {}
    allowed, ambiguous = {}, set()
    author = {"schemer:access", "schemer:author"}
    for role_id, role in roles.items():
        rights = role["capabilities"]
        capabilities.update(rights)
        sources = {
            c["connection_id"]: dict(c, role_id=role_id) for c in role["connections"]
            if c["owner_id"] == pool and (
                not is_file_id(c["connection_id"]) or c.get("allow_analytics") is True
            )
        }
        if author.issubset(rights):
            managed.update(
                (key, c) for key, c in sources.items()
                if c.get("allow_authoring") and (not is_file_id(key) or c.get("allow_ai") is True)
            )
        for grant in role["dashboards"]:
            key = grant["dashboard_id"]
            if key not in shared or grant["connection_owner_id"] != pool:
                continue
            bound = shared[key]
            if (grant["owner_id"] != bound["owner_id"]
                    or grant["connection_id"] != bound["connection_id"]):
                ambiguous.add(key)
            elif (
                (listing or dict(grant, role_id=role_id) == bound)
                and "schemer:access" in rights
                and grant["connection_id"] in sources
            ):
                allowed[key] = sources[grant["connection_id"]]
    if author.issubset(capabilities):
        allowed.update(
            (key, managed.get(profile))
            for key, (owner, profile) in owned.items()
            if owner == actor or (owner == pool and profile in managed)
        )
    return {key: grant for key, grant in allowed.items() if key not in ambiguous}


# The same metadata database owns accounts, grants, profiles and dashboards.
# Keep every matching role in scope for ambiguity, even on a bound recheck.
# Only the selected role can supply the action flags and connection grant.
_DECISION = """
    WITH matching AS (
        SELECT g.role_id, g.owner_id, g.dashboard_id, g.connection_owner_id,
               g.connection_id, g.can_export, g.can_drill,
               r.capabilities ? 'schemer:access' AS has_access,
               to_jsonb(c) AS source_grant, c.role_id IS NOT NULL AS connected
        FROM metadata.auth_user_roles ur
        JOIN metadata.auth_roles r ON r.id = ur.role_id
        JOIN metadata.auth_role_dashboards g ON g.role_id = ur.role_id
        LEFT JOIN metadata.auth_role_connections c
          ON c.role_id = g.role_id AND c.owner_id = g.connection_owner_id
         AND c.connection_id = g.connection_id AND (c.connection_id ~ '^pg_' OR c.allow_analytics)
        WHERE ur.user_id = %(actor)s AND g.dashboard_id = %(dashboard)s
          AND g.connection_owner_id = %(pool)s
    ), selected AS (
        SELECT * FROM matching
        WHERE (%(role)s::text IS NULL OR role_id = %(role)s)
          AND (NOT %(export)s OR can_export) AND (NOT %(drill)s OR can_drill)
        ORDER BY (has_access AND connected) DESC,
                 (can_export::int + can_drill::int) DESC, role_id LIMIT 1
    )
    SELECT flags.*,
           g.*, metadata.grant_revision(%(actor)s, g.connection_id, %(dashboard)s) AS grant_revision,
           d.revision AS dashboard_revision, m.id AS model_id, m.revision AS model_revision,
           m.database AS model_database,
           to_jsonb(p) AS profile, to_jsonb(source) AS source
           {opening_columns}
    FROM metadata.auth_accounts a
    CROSS JOIN (
        SELECT count(*) > 0 AS granted,
               count(DISTINCT (owner_id, connection_id)) > 1 AS ambiguous
        FROM matching
    ) flags
    LEFT JOIN selected g ON true
    LEFT JOIN metadata.postgres_connections p
      ON p.owner_id = g.connection_owner_id AND p.id = g.connection_id
    LEFT JOIN schemer.dashboards d ON d.owner_id = g.owner_id AND d.id = g.dashboard_id
    LEFT JOIN schemoo.models m ON m.owner_id = d.owner_id AND m.id = d.model_id
    LEFT JOIN metadata.postgres_connections source
      ON source.owner_id = COALESCE(m.connection_owner_id, m.owner_id) AND source.id = m.connection_id
    WHERE a.user_id = %(actor)s AND NOT a.disabled
      {session}
"""

_SESSION = """AND EXISTS (
    SELECT FROM metadata.auth_sessions s WHERE s.user_id = a.user_id
      AND s.token_hash = %(token)s AND s.expires_at > extract(epoch FROM clock_timestamp())
)"""


def report_placement(connections, actor, row, *, export, assistant=False):
    """A dashboard-only reader never borrows an author's profile or role."""
    from schemii.common.connections.operations import OperationPlacement, TargetOperation, TargetPermissions
    from .access import _decision_profiles, _match_source

    profile, source = _decision_profiles(row)
    grant = dict(row["source_grant"], can_export=row["can_export"], grant_revision=row["grant_revision"])
    if (profile.owner_id != SCHEMII_CONNECTION_OWNER_ID or profile.id != row["connection_id"]
            or grant["role_id"] != row["role_id"]):
        raise PermissionError
    rights = TargetPermissions.from_grant(profile.id, grant, report_only=True)
    extra: tuple[TargetOperation, ...] = (TargetOperation.REPORT_EXPORT,) if export else ()
    if assistant:
        extra += (TargetOperation.AI_READ,)
    binding = connections.check_profile_operation(
        actor, "schemer", profile, TargetOperation.REPORT_READ, grant=grant, report_only=True, also=extra)
    _match_source(connections, source, binding)
    provider = connections.backends.saved_registration(profile)
    return OperationPlacement.describe(provider, binding, rights, (TargetOperation.REPORT_READ, *extra),
                                       frozenset(), False)


def placed_report(cursor, actor, session, dashboard, *, export, drill):
    """Re-use the exact report choice on the session-pinned control cursor."""
    session.require_on_cursor(cursor, actor, pin=True)
    cursor.execute(_DECISION.format(opening_columns="", session=" FOR SHARE OF a"),
                   dict(actor=actor, dashboard=dashboard, role=None, pool=SCHEMII_CONNECTION_OWNER_ID,
                        export=export, drill=drill))
    row = cursor.fetchone()
    if (not row or not row["granted"] or row["ambiguous"] or not row["role_id"]
            or not row["has_access"] or not row["connected"] or row["dashboard_revision"] is None):
        raise PermissionError
    return row


# Only opening needs the dashboard document and credential presence. All checks
# compare both physical identities in the same snapshot as the role decision.
_OPEN = _DECISION.format(
    session=_SESSION,
    opening_columns="""
        , to_jsonb(d) AS dashboard, EXISTS (
              SELECT 1 FROM metadata.postgres_connection_credentials cred
              WHERE cred.owner_id = p.owner_id AND cred.connection_id = p.id
          ) AS credential_stored
    """,
)
_CHECK = _DECISION.format(opening_columns="", session=_SESSION)


def read_decision(
    store,
    actor,
    token,
    dashboard_id,
    *,
    role=None,
    export=False,
    drill=False,
    opening=False,
):
    """Prefer a single grant covering more actions for the same profile.

    A bound check never switches roles, even to an equally privileged one.
    """
    if store.factory:
        rows = store.query(
            _OPEN if opening else _CHECK,
            dict(
                _principal(actor, token),
                dashboard=dashboard_id,
                role=role,
                pool=SCHEMII_CONNECTION_OWNER_ID,
                export=export,
                drill=drill,
            ),
        )
        return rows[0] if rows else None

    grants = store.memory_report_grants(actor, token, dashboard_id)
    if grants is None:
        return None
    identities = {(g["owner_id"], g["connection_id"]) for g in grants}
    eligible = (
        g
        for g in grants
        if (role is None or g["role_id"] == role)
        and (not export or g["can_export"])
        and (not drill or g["can_drill"])
    )
    selected = min(
        eligible,
        key=lambda g: (not (g["has_access"] and g["connected"]),
                       -(g["can_export"] + g["can_drill"]), g["role_id"]),
        default={"role_id": None},
    )
    return dict(selected, granted=bool(grants), ambiguous=len(identities) > 1)
