"""Compose product-owned selectors at the API boundary, with no target I/O."""

from __future__ import annotations

from contextlib import contextmanager
from urllib.parse import urlencode
import re

from schemii.common.api.errors import ApiProblem
from schemii.common.api.placements import OwnerRequests
from schemii.common.auth.service import PROVISION_CAPABILITY
from schemii.common.backends import TargetOperation as Op
from schemii.common.backends.placement import SessionTrait
from schemii.common.connections.directory import Directory
from schemii.common.connections.enrollment import Enrollment, enroll
from schemii.common.connections.handoff import Action, Intent, Pinned
from schemii.common.connections.models import SCHEMII_CONNECTION_OWNER_ID
from schemii.common.connections.postgres_store import PostgresConnectionRepository
from schemii.common.connections.service import LockedConnection
from schemii.retained_placement import retained
from schemii.schemer.report_decision import placed_report, report_placement

# Closed set of destinations. A client cannot choose a URL or supply an owner.
_MODEL = {
    "plan",
    "validate",
    "executions",
    "explain",
    "parameter-values",
    "domain-values",
}
_MODEL_DISCOVERY = {
    "model.measures": "measures",
    "model.manifest": "measures/manifest",
}
_MODEL_EDITS = {
    "model.replace": ("PUT", ""),
    "model.patch": ("PATCH", ""),
    "model.layout": ("PUT", "/layout"),
    "model.explore": ("PUT", "/explore"),
    "model.duplicate": ("POST", "/duplicate"),
}
_DASHBOARD = {
    "dashboard.context": "context",
    "dashboard.run": "executions/stream",
    "dashboard.values": "parameter-values",
    "tile.plan": "plan",
    "tile.run": "executions/stream",
    "tile.export": "export",
}
_QUERIES = {
    "query.plan": "plan",
    "query.run": "query",
    "query.stream": "query/stream",
    "query.export": "query/export",
}


def _id(key):
    if not isinstance(key, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", key):
        raise PermissionError
    return key


def _author(
    sources,
    cursor,
    actor,
    session,
    product,
    key,
    operations,
    *,
    owner=None,
    traits=frozenset(),
):
    # Compare only the public versioned profile on this cursor. The selected
    # owner resolves native credentials, mounting evidence and live grants.
    cursor.execute(
        """
        SELECT p.*, false AS credential_stored
        FROM metadata.postgres_connections p WHERE id=%s AND owner_id=ANY(%s)
        ORDER BY (owner_id=%s) DESC LIMIT 1 FOR SHARE
    """,
        (key, [owner] if owner else [actor, SCHEMII_CONNECTION_OWNER_ID], actor),
    )
    row = cursor.fetchone()
    if not row:
        raise PermissionError
    profile = PostgresConnectionRepository.profile_from_row(row)
    return sources.for_product(product).plan_operation(
        actor,
        key,
        operations[0],
        also=operations[1:],
        traits=traits,
        write_session=session,
        locked=LockedConnection(cursor, profile),
    )


def _model(
    sources,
    cursor,
    actor,
    session,
    key,
    product,
    *,
    explain=False,
    export=False,
    retained=False,
    assistant=False,
):
    cursor.execute(
        """
        SELECT id,revision,connection_id,coalesce(connection_owner_id,owner_id) AS source
        FROM schemoo.models WHERE owner_id=%s AND id=%s FOR SHARE
    """,
        (actor, key),
    )
    model = cursor.fetchone()
    if not model:
        raise PermissionError
    if product == "schemoo":
        actions = (Op.MODEL_READ, Op.EXPLAIN) if explain else (Op.MODEL_READ,)
    else:
        actions = (Op.REPORT_READ, Op.REPORT_EXPORT) if export else (Op.REPORT_READ,)
    if assistant:
        metadata = (Op.LIST_NAMESPACES,) if product == "schemoo" else ()
        actions = (Op.AI_READ, *actions, *metadata)
    plan = _author(
        sources,
        cursor,
        actor,
        session,
        product,
        model["connection_id"],
        actions,
        owner=model["source"],
        traits=frozenset({SessionTrait.RETAINED}) if retained else frozenset(),
    )
    return plan, (model["id"], model["revision"])


def resolve(sources, cursor, actor, session, intent: Intent) -> Action | Enrollment | Pinned | None:
    key = _id(intent.resource)
    task = intent.purpose
    if task.startswith("retained."):
        return retained(sources, cursor, actor, intent)
    item = intent.item
    if task.startswith("assistant."):
        from schemii.assistant_placement import resolve_assistant
        if task.count(".") != 2:
            raise PermissionError
        if item is not None:
            _id(item)
        return resolve_assistant(
            sources, cursor, actor, session, intent, author=_author, model=_model
        )
    if task in ("dashboard.create", "dashboard.update"):
        path = "/api/v1/schemer/dashboards"
        if task == "dashboard.update":
            dashboard_id = _id(item)
            cursor.execute(
                "SELECT revision FROM schemer.dashboards WHERE id=%s AND owner_id=%s FOR SHARE",
                (dashboard_id, actor),
            )
            dashboard = cursor.fetchone()
            if not dashboard:
                raise PermissionError
            plan, versions = _model(sources, cursor, actor, session, key, "schemer")
            return Action(
                plan, f"{path}/{dashboard_id}", (*versions, dashboard["revision"]), "PUT"
            )
        if item is not None:
            raise PermissionError
        plan, versions = _model(sources, cursor, actor, session, key, "schemer")
        return Action(plan, path, versions)
    if task in _MODEL_DISCOVERY:
        if (task == "model.manifest" and item is None) or (
            item is not None and not re.fullmatch(r"[1-9][0-9]*", item)
        ):
            raise ApiProblem(422, "invalid_revision", "Specify a positive model revision.")
        plan, versions = _model(sources, cursor, actor, session, key, "schemoo")
        revision = versions[1]
        if item is not None and item != str(revision):
            raise ApiProblem(
                409,
                "model_revision_conflict",
                "The model changed. Review and reselect the measure.",
                details={"currentRevision": revision},
            )
        # Pin even initial discovery across the gap between handoff and the owner read.
        return Action(
            plan,
            f"/api/v1/schemoo/models/{key}/{_MODEL_DISCOVERY[task]}",
            versions,
            method="GET",
            query=urlencode(dict(expected_revision=revision)).encode(),
        )
    if (
        item is not None
        and task not in {"admin.register", "model.catalog"}
        and not task.startswith("tile.")
    ):
        raise PermissionError
    if task == "dashboard.impact":
        plan, versions = _model(sources, cursor, actor, session, key, "schemer")
        return Action(plan, f"/api/v1/schemer/dashboards/models/{key}/impact", versions)
    if task in _MODEL_EDITS:
        method, suffix = _MODEL_EDITS[task]
        plan, versions = _model(sources, cursor, actor, session, key, "schemoo")
        return Action(plan, f"/api/v1/schemoo/models/{key}{suffix}", versions, method)
    if task.startswith("model.") and task[6:] in _MODEL:
        plan, versions = _model(
            sources,
            cursor,
            actor,
            session,
            key,
            "schemoo",
            explain=task == "model.explain",
            retained=task not in {"model.plan", "model.validate"},
        )
        return Action(plan, f"/api/v1/schemoo/models/{key}/{task[6:]}", versions)
    if task == "model.catalog":
        if not item or len(item) > 63 or not item.isprintable():
            raise PermissionError
        plan = _author(
            sources, cursor, actor, session, "schemoo", key, (Op.MODEL_READ,)
        )
        return Action(
            plan,
            "/api/v1/schemoo/catalog",
            method="GET",
            query=urlencode(dict(connection_id=key, namespace=item)).encode(),
        )
    if task == "model.create":
        return Action(
            _author(sources, cursor, actor, session, "schemoo", key, (Op.MODEL_READ,)),
            "/api/v1/schemoo/models",
        )
    if task in _QUERIES:
        plan, versions = _model(
            sources,
            cursor,
            actor,
            session,
            key,
            "schemer",
            export=task == "query.export",
        )
        return Action(plan, f"/api/v1/schemer/{_QUERIES[task]}", versions)
    drill = task.endswith(".drill")
    route = task.removesuffix(".drill")
    if route in _DASHBOARD:
        tile = route.startswith("tile.")
        if tile != bool(item) or (drill and not tile):
            raise PermissionError
        export = route == "tile.export"
        cursor.execute(
            """
            SELECT revision,model_id FROM schemer.dashboards
            WHERE id=%s AND owner_id=%s FOR SHARE
        """,
            (key, actor),
        )
        owned = cursor.fetchone()
        if owned:
            plan, versions = _model(
                sources,
                cursor,
                actor,
                session,
                owned["model_id"],
                "schemer",
                export=export,
            )
            versions = (*versions, owned["revision"])
        else:
            row = placed_report(cursor, actor, session, key, export=export, drill=drill)
            plan = report_placement(sources, actor, row, export=export)
            versions = (
                row["model_id"],
                row["model_revision"],
                row["dashboard_revision"],
            )
        path = f"/api/v1/schemer/dashboards/{key}"
        if tile:
            # Authored tile IDs are text. Forward one decoded ASGI path segment.
            if not item or len(item) > 100 or item in {".", ".."} or "/" in item or not item.isprintable():
                raise PermissionError
            path += f"/tiles/{item}"
        return Action(
            plan,
            path + "/" + _DASHBOARD[route],
            versions,
            "GET" if route == "dashboard.context" else "POST",
            query=b"includeDashboard=true" if route == "dashboard.context" else b"",
        )
    read = {
        "diagram.query": (Op.CONSOLE_READ,),
        "diagram.explain": (Op.CONSOLE_READ, Op.EXPLAIN),
        "diagram.browse": (Op.BROWSE_ROWS,),
    }.get(task)
    if read or task in ("diagram.open", "diagram.compare"):
        path = "/api/v1/schemii/snapshot-workspaces"
        compare = task == "diagram.compare"
        if compare or read:
            path += f"/{key}/" + ("comparison" if compare else "reads")
            cursor.execute(
                """
                SELECT connection_id FROM schemii.snapshot_workspaces
                WHERE id=%s AND owner_id=%s FOR SHARE
            """,
                (key, actor),
            )
            row = cursor.fetchone()
            if not row:
                raise PermissionError
            key = row["connection_id"]
        plan = _author(
            sources, cursor, actor, session, "schemii", key, read or (Op.INSPECT_CATALOG,)
        )
        return Action(plan, path, method="GET" if compare else "POST")
    if task == "admin.register":
        return enroll(sources.directory, cursor, actor, key, item)
    if task in ("admin.test", "admin.grant"):
        revision = sources._auth.capability_revision(
            actor, (PROVISION_CAPABILITY,), cursor=cursor
        )
        if revision is None:
            raise PermissionError
        if task == "admin.grant":
            plan = _author(
                sources, cursor, actor, session, "admin", key, (Op.ASSIGN_ROLE,)
            )
            return Action(plan, "/api/v1/common/verify-grant", (revision,))
        plan = _author(
            sources, cursor, actor, session, "admin", key, (Op.TEST_CONNECTION,)
        )
        return Action(
            plan, f"/api/v1/admin/schemii-connections/{key}/test", (revision,)
        )
    raise PermissionError


@contextmanager
def serving(app, routes, peers, *, concurrency):
    """Deployment wiring after admission, before readiness. Never enabled by default."""
    sources = app.state.services.connections
    if (
        sources.directory
        or getattr(app.state, "owner_ingress", None)
        or not sources.permits
    ):
        raise RuntimeError("Placement requires an admitted API owner")
    directory = Directory(routes, sources)
    from functools import partial

    requests = OwnerRequests(
        directory, partial(resolve, sources), peers, concurrency=concurrency
    )
    with directory.files.publications.serving():
        sources.directory = directory
        app.state.owner_ingress = requests
        try:
            yield requests
        finally:
            app.state.owner_ingress = None
            sources.directory = None
