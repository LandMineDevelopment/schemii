"""Authorize a saved dashboard without borrowing its author's execution identity.

An execution keeps the viewer as its owner. Only the explicitly granted source
profile is resolved as another owner, through a bounded internal capability.
"""
from contextlib import contextmanager
from types import SimpleNamespace

from schemii.common.api.errors import ApiProblem
from schemii.common.connections.models import SCHEMII_CONNECTION_OWNER_ID
from schemii.common.connections.store import ConnectionNotFoundError
from schemii.schemoo.store import ModelNotFoundError
from .dashboard_store import DashboardNotFoundError
from .report_decision import read_decision


def _enabled(request):
    auth = getattr(request.app.state, "auth", None)
    return auth if auth is not None and auth.enabled else None


def available_dashboards(request, actor):
    services = request.app.state.services
    auth = _enabled(request)
    author = auth is None or {"schemer:access", "schemer:author"}.issubset(auth.capabilities(actor))
    dashboards = {item.id: item for item in services.dashboards.list(actor)} if author else {}
    if auth:
        for grant in auth.dashboard_grants(actor):
            try:
                item = services.dashboards.get(grant["owner_id"], grant["dashboard_id"])
            except DashboardNotFoundError:
                continue
            dashboards.setdefault(item.id, item)
    return list(dashboards.values())


def report_grant(auth, actor, token, dashboard_id, *, export=False, drill=False, bound=None):
    row = read_decision(auth.store, actor, token, dashboard_id, role=bound["role_id"] if bound else None,
                        export=export, drill=drill)
    if not row:
        raise ApiProblem(403, "report_access_revoked", "Your report access has been removed.")
    if row["ambiguous"]:
        raise ApiProblem(409, "report_access_ambiguous", "Your roles assign different connections to this report. Ask an administrator to choose one.")
    if bound is None:
        if not row["granted"]:
            raise DashboardNotFoundError("The dashboard was not found")
        if row["role_id"] is None:
            raise ApiProblem(403, "report_action_forbidden", "Your role does not allow this report action.")
    elif row["role_id"] is None or any(row[key] != value for key, value in bound.items()):
        raise ApiProblem(403, "report_access_revoked", "Your report access changed. Reload the report.")
    if not row["has_access"]:
        raise ApiProblem(403, "report_access_revoked", "Your Schemer access has been removed.")
    if not row["connected"]:
        raise ApiProblem(403, "report_access_revoked", "The role no longer has access to this database.")
    return row


class ReportAccess:
    def __init__(self, services, auth, actor, grant, dashboard, model, profile, session_token=None):
        self.services, self.auth, self.actor = services, auth, actor
        self.grant = {key: grant[key] for key in ("role_id", "owner_id", "dashboard_id", "connection_owner_id",
                                                   "connection_id", "can_export", "can_drill")}
        self.dashboard, self.model, self.profile = dashboard, model, profile
        self.session_token = session_token
        self.resource_id = dashboard.id
        self.connection_owner_id = grant["connection_owner_id"]

    def check(self):
        row = report_grant(self.auth, self.actor, self.session_token, self.resource_id, bound=self.grant)
        if self.auth.store.factory:
            if row["profile_revision"] is None:
                raise ConnectionNotFoundError("PostgreSQL connection was not found")
            managed = row["ownership"] == "schemii"
            revision = row["profile_revision"]
        else:
            current = self.services.connections.get(self.connection_owner_id, self.grant["connection_id"])
            managed = (current.ownership == "schemii" and current.owner_id == self.connection_owner_id
                       and current.id == self.grant["connection_id"])
            revision = current.revision
        if not managed or self.connection_owner_id != SCHEMII_CONNECTION_OWNER_ID:
            raise ApiProblem(403, "report_access_revoked", "The role no longer has a Schemii-owned database connection.")
        if revision != self.profile.revision:
            raise ApiProblem(409, "report_connection_changed", "The report connection changed. Reload the report.")
        if self.auth.store.factory:
            dashboard_revision = row["dashboard_revision"]
            if dashboard_revision is None:
                raise DashboardNotFoundError("Dashboard was not found")
        else:
            dashboard_revision = self.services.dashboards.get(self.grant["owner_id"], self.resource_id).revision
        if dashboard_revision != self.dashboard.revision:
            raise ApiProblem(409, "dashboard_revision_conflict", "The dashboard changed. Reload the report.")

    def _validate(self, actor, connection_id):
        if actor != self.actor or connection_id != self.profile.id:
            raise ApiProblem(403, "report_source_forbidden", "This report cannot use that database connection.")
        self.check()

    def get(self, actor, connection_id):
        self._validate(actor, connection_id)
        return self.profile

    @contextmanager
    def use(self, actor, connection_id):
        self._validate(actor, connection_id)
        with self.services.connections.use(self.grant["connection_owner_id"], connection_id) as target:
            # Viewers use the report's same-role grants, independent of authoring.
            self._validate(actor, connection_id)
            if (target.id != connection_id or target.owner_id != self.connection_owner_id
                    or target.ownership != "schemii" or target.revision != self.profile.revision):
                raise ApiProblem(409, "report_connection_changed", "The report connection changed. Reload the report.")
            yield target


class ReportModels:
    def __init__(self, access):
        self.access = access

    def get(self, actor, model_id):
        access = self.access
        access.check()
        if actor != access.actor or model_id != access.model.id:
            raise ModelNotFoundError("The model was not found")
        current = access.services.models.get(access.grant["owner_id"], model_id)
        return current.model_copy(update={
            "connection_id": access.profile.id,
            "connection_owner_id": access.connection_owner_id,
        })


class ReportConsole:
    def __init__(self, console, access):
        self.console, self.access = console, access

    def reserve_read_target(self, owner, **kwargs):
        self.access.check()
        self.access.auth.audit(owner, "report.execute", f"{self.access.resource_id}:{kwargs.get('connection_id', '')}")
        return self.console.reserve_read_target(owner, connection_access=self.access, **kwargs)

    def run(self, owner, execution_id):
        try:
            self.access.check()
        except Exception:
            # A denial before the Console claims this reservation must retire it.
            self.console.cancel(owner, None, execution_id)
            raise
        return self.console.run(owner, execution_id, connection_access=self.access)

    def page(self, *args, **kwargs):
        self.access.check()
        result = self.console.page(*args, **kwargs)
        self.access.check()
        return result

    def __getattr__(self, name):
        # Cleanup remains possible even when a grant is revoked.
        return getattr(self.console, name)


class ReportCatalogs:
    def __init__(self, base, access):
        self.base, self.access = base, access

    def get(self, services, actor, connection_id, namespace, *, fresh=False):
        # Database GRANT changes do not change a saved profile's revision.
        # Always refresh shared catalogs and intersect with current privileges.
        catalog = self.base.get(services, actor, connection_id, namespace, fresh=True)
        with self.access.use(actor, connection_id) as target:
            readable = services.postgres.readable_columns(target, namespace)
        tables = []
        for table in catalog["tables"]:
            columns = [c for c in table["columns"] if (table["name"], c["name"]) in readable]
            if columns:
                table["columns"] = columns
                table["primaryKey"] = table.get("primaryKey", []) if all((table["name"], c) in readable for c in table.get("primaryKey", [])) else []
                table["uniqueKeys"] = [key for key in table.get("uniqueKeys", [])
                                       if all((table["name"], c) in readable for c in key)]
                tables.append(table)
        catalog["tables"] = tables
        catalog["relationships"] = [r for r in catalog["relationships"]
            if (r["sourceTable"], r["sourceColumn"]) in readable
            and (r["targetTable"], r["targetColumn"]) in readable]
        return catalog


def prepare_dashboard(request, actor, dashboard_id, *, export=False, drill=False):
    services, auth = request.app.state.services, _enabled(request)
    try:
        dashboard = services.dashboards.get(actor, dashboard_id)
    except DashboardNotFoundError:
        if auth is None:
            raise
    else:
        if auth is None or {"schemer:access", "schemer:author"}.issubset(auth.capabilities(actor)):
            return dashboard, owned_report_services(request, actor, dashboard.id), {"edit": True, "export": True, "drill": True}
    token = getattr(request, "cookies", {}).get("schemii_session")
    grant = report_grant(auth, actor, token, dashboard_id, export=export, drill=drill)
    dashboard = services.dashboards.get(grant["owner_id"], dashboard_id)
    model = services.models.get(grant["owner_id"], dashboard.model_id)
    source = services.connections.get(model.connection_owner_id or grant["owner_id"], model.connection_id)
    profile = services.connections.get(grant["connection_owner_id"], grant["connection_id"])
    if (profile.ownership != "schemii" or profile.owner_id != grant["connection_owner_id"]
            or profile.id != grant["connection_id"]):
        raise ApiProblem(403, "report_access_revoked", "The role no longer has a Schemii-owned database connection.")
    if (source.host, source.port, source.database) != (profile.host, profile.port, profile.database):
        raise ApiProblem(409, "report_source_mismatch", "The assigned connection must target the report's database server and database.")
    access = ReportAccess(services, auth, actor, grant, dashboard, model, profile, token)
    access.check()
    scoped = SimpleNamespace(**vars(services))
    scoped.models = ReportModels(access)
    scoped.connections = access
    scoped.console = ReportConsole(services.console, access)
    scoped.model_catalogs = ReportCatalogs(services.model_catalogs, access)
    scoped.report_access = access
    return dashboard, scoped, {"edit": False, "export": grant["can_export"], "drill": grant["can_drill"]}


class OwnerReportAccess:
    def __init__(self, services, auth, actor, resource_id, token):
        self.services, self.auth, self.actor = services, auth, actor
        self.resource_id, self.token = resource_id, token
        self.connection_owner_id = actor
        self.connections = services.connections.for_product("schemer")

    def check(self):
        user = self.auth.resolve(self.token)
        if (not user or user.get("disabled") or user.get("id") != self.actor
                or not {"schemer:access", "schemer:author"}.issubset(self.auth.capabilities(self.actor))):
            raise ApiProblem(403, "report_access_revoked", "Your report access has been removed. Sign in again or contact an administrator.")

    def get(self, actor, connection_id):
        self.check()
        if actor != self.actor:
            raise ApiProblem(403, "report_source_forbidden", "This connection belongs to another account.")
        profile = self.connections.get(actor, connection_id)
        self.connection_owner_id = profile.owner_id or actor
        return profile

    @contextmanager
    def use(self, actor, connection_id):
        profile = self.get(actor, connection_id)
        with self.connections.use(actor, connection_id) as target:
            self.check()
            if (target.id != connection_id or target.owner_id != profile.owner_id
                    or target.revision != profile.revision):
                raise ApiProblem(409, "report_connection_changed", "The report connection changed. Reload the report.")
            yield target


def owned_report_services(request, actor, resource_id):
    services, auth = request.app.state.services, _enabled(request)
    if auth is None:
        return services
    access = OwnerReportAccess(services, auth, actor, resource_id, request.cookies.get('schemii_session'))
    access.check()
    scoped = SimpleNamespace(**vars(services))
    scoped.connections = access
    scoped.console = ReportConsole(services.console, access)
    scoped.report_access = access
    return scoped
