"""Read one shared report decision. Never reuse it across access checks."""

from hashlib import sha256

from schemii.common.connections.models import SCHEMII_CONNECTION_OWNER_ID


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
    SELECT EXISTS (SELECT 1 FROM matching) AS granted,
           (SELECT count(DISTINCT connection_id) > 1 FROM matching) AS ambiguous,
           g.*, c.role_id IS NOT NULL AS connected,
           p.ownership, p.revision AS profile_revision, d.revision AS dashboard_revision
    FROM metadata.auth_accounts a
    JOIN metadata.auth_sessions s ON s.user_id = a.user_id
    LEFT JOIN selected g ON true
    LEFT JOIN metadata.auth_role_connections c
      ON c.role_id = g.role_id AND c.owner_id = g.connection_owner_id
     AND c.connection_id = g.connection_id
    LEFT JOIN metadata.postgres_connections p
      ON p.owner_id = g.connection_owner_id AND p.id = g.connection_id
    LEFT JOIN schemer.dashboards d ON d.owner_id = g.owner_id AND d.id = g.dashboard_id
    WHERE a.user_id = %(actor)s AND NOT a.disabled
      AND s.token_hash = %(token)s AND s.expires_at > extract(epoch FROM now())
"""


def read_decision(
    store, actor, token, dashboard_id, *, role=None, export=False, drill=False
):
    """Prefer a single grant covering more actions for the same profile.

    A bound check never switches roles, even to an equally privileged one.
    """
    if store.factory:
        token_hash = sha256(token.encode()).hexdigest() if token else None
        rows = store.query(
            _DECISION,
            dict(
                actor=actor,
                dashboard=dashboard_id,
                role=role,
                pool=SCHEMII_CONNECTION_OWNER_ID,
                export=export,
                drill=drill,
                token=token_hash,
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
