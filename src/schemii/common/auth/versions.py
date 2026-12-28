"""Transactional fences for retained authority across application processes."""

from .records import AuthState


def _grants(role):
    if role is None:
        return {}
    return {
        **{row["connection_id"]: row for row in role["connections"]},
        **{"dashboard:" + row["dashboard_id"]: row for row in role["dashboards"]},
    }


def affected_scopes(before: AuthState, after: AuthState) -> set[tuple[str, str]]:
    changed = set()
    for actor, prior in before["users"].items():
        current = after["users"].get(actor)
        if current is None or prior["disabled"] != current["disabled"]:
            changed.add((actor, "*"))
    for key in before["roles"].keys() | after["roles"].keys():
        old, new = before["roles"].get(key), after["roles"].get(key)
        if old == new:
            continue
        prior, grants = _grants(old), _grants(new)
        scopes = prior.keys() | grants.keys()
        left = set(old["user_ids"]) if old else set()
        right = set(new["user_ids"]) if new else set()
        # Switching roles matters even if the restored rights look identical.
        members = (
            left & right
            if old and new and set(old["capabilities"]) == set(new["capabilities"])
            else set()
        )
        for actor in (left | right) - members:
            changed.add((actor, ""))
            changed.update((actor, scope) for scope in scopes)
        for scope in scopes:
            if prior.get(scope) != grants.get(scope):
                changed.update((actor, scope) for actor in members)
    return changed


def advance_versions(cursor, before: AuthState, after: AuthState) -> None:
    changes = affected_scopes(before, after)
    if not changes:
        return
    actors, scopes = zip(*sorted(changes), strict=True)
    cursor.execute(
        """INSERT INTO metadata.grant_versions AS v(actor_id, scope, revision)
             SELECT actor, scope, 1 FROM unnest(%s::text[], %s::text[]) AS t(actor, scope)
           ON CONFLICT (actor_id, scope) DO UPDATE SET revision = v.revision + 1""",
        (list(actors), list(scopes)),
    )


CAPABILITIES_FROM = """
    FROM metadata.auth_roles r
    JOIN metadata.auth_user_roles ur ON ur.role_id=r.id
    JOIN metadata.auth_accounts a ON a.user_id=ur.user_id
    WHERE ur.user_id=%s AND NOT a.disabled
"""
_MEMBERSHIP = (
    "SELECT metadata.grant_revision(a.user_id, NULL) AS grant_revision "
    + CAPABILITIES_FROM
    + " AND r.capabilities ?& %s LIMIT 1"
)


def private_revision(store, user_id, required, cursor):
    if cursor is not None:
        cursor.execute(_MEMBERSHIP + " FOR SHARE", (user_id, list(required)))
        row = cursor.fetchone()
    elif store.factory:
        rows = store.query(_MEMBERSHIP, (user_id, list(required)))
        row = rows[0] if rows else None
    else:
        roles = store.memory_actor_roles(user_id).values()
        return (
            0 if any(set(required) <= set(r["capabilities"]) for r in roles) else None
        )
    return row["grant_revision"] if row else None
