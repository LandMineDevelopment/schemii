"""Read one current report decision. Never reuse it across access checks."""

from hashlib import sha256

from schemii.common.connections.models import SCHEMII_CONNECTION_OWNER_ID


def _principal(actor, token):
    return dict(
        actor=actor, token=sha256(token.encode()).hexdigest() if token else None
    )


# Private authoring uses the union of the actor's product rights. A managed
# profile additionally requires both rights and allow_authoring on ONE role.
_AUTHOR = """
    WITH roles AS (
        SELECT r.id, r.capabilities ? 'schemer:access' AS access,
               r.capabilities ? 'schemer:author' AS author
        FROM metadata.auth_sessions s
        JOIN metadata.auth_accounts a ON a.user_id = s.user_id
        JOIN metadata.auth_user_roles ur ON ur.user_id = a.user_id
        JOIN metadata.auth_roles r ON r.id = ur.role_id
        WHERE s.token_hash = %(token)s AND s.expires_at > extract(epoch FROM now())
          AND a.user_id = %(actor)s AND NOT a.disabled
    ), authorized AS (
        SELECT 1 FROM roles HAVING bool_or(access) AND bool_or(author)
    )
"""

# The outer join distinguishes a revoked session/product from a missing
# connection. Match ProductConnectionAccess.get's private-first resolution.
_SOURCE = """
    FROM authorized
    LEFT JOIN metadata.postgres_connections p ON p.id = %(connection)s AND (
        p.owner_id = %(actor)s OR (
            p.owner_id = %(pool)s AND EXISTS (
                SELECT 1 FROM roles r
                JOIN metadata.auth_role_connections g ON g.role_id = r.id
                WHERE r.access AND r.author AND g.allow_authoring
                  AND g.owner_id = %(pool)s AND g.connection_id = %(connection)s
            )
        )
    )
    ORDER BY (p.owner_id = %(actor)s) DESC LIMIT 1
"""

_PROFILE = """
    SELECT p.*, EXISTS (
        SELECT 1 FROM metadata.postgres_connection_credentials c
        WHERE c.owner_id = p.owner_id AND c.connection_id = p.id
    ) AS credential_stored
"""
_IDENTITY = "SELECT p.id, p.owner_id, p.ownership, p.database_name, p.revision"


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


# The same metadata database owns accounts, grants, profiles and dashboards.
# Keep every matching role in scope for ambiguity, even on a bound recheck.
# Only the selected role can supply the action flags and connection grant.
_DECISION = """
    WITH matching AS (
        SELECT g.role_id, g.owner_id, g.dashboard_id, g.connection_owner_id,
               g.connection_id, g.can_export, g.can_drill,
               r.capabilities ? 'schemer:access' AS has_access
        FROM metadata.auth_user_roles ur
        JOIN metadata.auth_roles r ON r.id = ur.role_id
        JOIN metadata.auth_role_dashboards g ON g.role_id = ur.role_id
        WHERE ur.user_id = %(actor)s AND g.dashboard_id = %(dashboard)s
          AND g.connection_owner_id = %(pool)s
    ), selected AS (
        SELECT * FROM matching
        WHERE (%(role)s::text IS NULL OR role_id = %(role)s)
          AND (NOT %(export)s OR can_export) AND (NOT %(drill)s OR can_drill)
        ORDER BY (can_export::int + can_drill::int) DESC, role_id LIMIT 1
    )
    SELECT flags.*,
           g.*, c.role_id IS NOT NULL AS connected,
           p.ownership, p.revision AS profile_revision, d.revision AS dashboard_revision
           {opening_columns}
    FROM metadata.auth_accounts a
    JOIN metadata.auth_sessions s ON s.user_id = a.user_id
    CROSS JOIN (
        SELECT count(*) > 0 AS granted,
               min(connection_id) IS DISTINCT FROM max(connection_id) AS ambiguous
        FROM matching
    ) flags
    LEFT JOIN selected g ON true
    LEFT JOIN metadata.auth_role_connections c
      ON c.role_id = g.role_id AND c.owner_id = g.connection_owner_id
     AND c.connection_id = g.connection_id
    LEFT JOIN metadata.postgres_connections p
      ON p.owner_id = g.connection_owner_id AND p.id = g.connection_id
    LEFT JOIN schemer.dashboards d ON d.owner_id = g.owner_id AND d.id = g.dashboard_id
    {opening_joins}
    WHERE a.user_id = %(actor)s AND NOT a.disabled
      AND s.token_hash = %(token)s AND s.expires_at > extract(epoch FROM now())
"""


# Only opening needs the dashboard document and public connection metadata.
# Bind the model's actual database endpoint in the same snapshot as the grant.
_OPEN = _DECISION.format(
    opening_columns="""
        , to_jsonb(d) AS dashboard, m.id AS model_id,
          source.host, source.port, source.database_name,
          to_jsonb(p) AS profile, EXISTS (
              SELECT 1 FROM metadata.postgres_connection_credentials cred
              WHERE cred.owner_id = p.owner_id AND cred.connection_id = p.id
          ) AS credential_stored
    """,
    opening_joins="""
        LEFT JOIN schemoo.models m ON m.owner_id = d.owner_id AND m.id = d.model_id
        LEFT JOIN metadata.postgres_connections source
          ON source.owner_id = m.connection_owner_id AND source.id = m.connection_id
    """,
)
_CHECK = _DECISION.format(opening_columns="", opening_joins="")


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
    identities = {(g["connection_owner_id"], g["connection_id"]) for g in grants}
    eligible = (
        g
        for g in grants
        if (role is None or g["role_id"] == role)
        and (not export or g["can_export"])
        and (not drill or g["can_drill"])
    )
    selected = min(
        eligible,
        key=lambda g: (-(g["can_export"] + g["can_drill"]), g["role_id"]),
        default={"role_id": None},
    )
    return dict(selected, granted=bool(grants), ambiguous=len(identities) > 1)
