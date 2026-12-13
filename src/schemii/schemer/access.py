"""Authorize a saved dashboard without borrowing its author's execution identity.

An execution keeps the viewer as its owner. Only the explicitly granted source
profile is resolved as another owner, through a bounded internal capability.
"""
from contextlib import contextmanager
from types import SimpleNamespace

from schemii.common.api.errors import ApiProblem
from schemii.common.connections.models import SCHEMII_CONNECTION_OWNER_ID
from schemii.common.connections.postgres_store import PostgresConnectionRepository
from schemii.common.connections.store import ConnectionNotFoundError
from schemii.schemoo.store import ModelNotFoundError
from .dashboard_models import Dashboard
from .dashboard_store import DashboardNotFoundError
from .report_decision import read_author, read_decision, read_owned_dashboard


def _enabled(request):
    auth = getattr(request.app.state, "auth", None)
    return auth if auth is not None and auth.enabled else None


def available_dashboards(request, actor, *, summary=False):
    repository = request.app.state.services.dashboards
    auth = _enabled(request)
    author = auth is None or {"schemer:access", "schemer:author"}.issubset(auth.capabilities(actor))
    owned = repository.list(actor, summary=summary) if author else []
    dashboards = {item.id: item for item in owned}
    if auth:
        # Deduplicate library entries only. Opening still checks all current
        # roles for ambiguity and binds the selected role to its connection.
        keys = dict.fromkeys(
            (grant["owner_id"], grant["dashboard_id"])
            for grant in auth.dashboard_grants(actor) if grant["dashboard_id"] not in dashboards
        )
        for item in repository.shared(keys, summary=summary):
            dashboards.setdefault(item.id, item)
    return list(dashboards.values())


def report_grant(auth, actor, token, dashboard_id, *, export=False, drill=False, bound=None, opening=False):
    row = read_decision(auth.store, actor, token, dashboard_id, role=bound["role_id"] if bound else None,
                        export=export, drill=drill, opening=opening)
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
    def __init__(self, services, auth, actor, grant, dashboard, model_id, profile, session_token=None):
        self.services, self.auth, self.actor = services, auth, actor
        self.grant = {key: grant[key] for key in ("role_id", "owner_id", "dashboard_id", "connection_owner_id",
                                                   "connection_id", "can_export", "can_drill")}
        self.dashboard, self.model_id, self.profile = dashboard, model_id, profile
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
            dashboard_revision = self.services.dashboards.revision(self.grant["owner_id"], self.resource_id)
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
        if actor != access.actor or model_id != access.model_id:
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
        if isinstance(self.access, OwnerReportAccess):
            self.access.check_source(owner, kwargs["connection_id"], kwargs["database"])
        else:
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
        # ModelCatalogs projects grants through this report's scoped connection.
        if services.connections is not self.access:
            raise ApiProblem(403, "report_source_forbidden", "This report cannot use that database connection.")
        catalog = self.base.get(services, actor, connection_id, namespace, fresh=True)
        # Recheck application grants and revisions after target I/O.
        self.access.check()
        return catalog


def _postgres_store(auth):
    store = getattr(auth, "store", None)
    return store if store is not None and store.factory else None


def _owned_dashboard(services, auth, actor, token, dashboard_id):
    store = _postgres_store(auth)
    if store is not None:
        row = read_owned_dashboard(store, actor, token, dashboard_id)
        if row is None:
            return None
        dashboard = Dashboard.model_validate(row)
        access = OwnerReportAccess(services, auth, actor, dashboard_id, token)
        return dashboard, _scope(services, access)

    try:
        dashboard = services.dashboards.get(actor, dashboard_id)
    except DashboardNotFoundError:
        if auth is None:
            raise
        return None
    if auth is None:
        return dashboard, services
    if {"schemer:access", "schemer:author"}.issubset(auth.capabilities(actor)):
        access = OwnerReportAccess(services, auth, actor, dashboard_id, token)
        access.check()
        return dashboard, _scope(services, access)
    return None


def _shared_source(services, auth, grant):
    if auth.store.factory:
        if grant["dashboard"] is None:
            raise DashboardNotFoundError("Dashboard was not found")
        if grant["model_id"] is None:
            raise ModelNotFoundError("Semantic model was not found")
        if grant["profile"] is None or grant["host"] is None:
            raise ConnectionNotFoundError("PostgreSQL connection was not found")
        dashboard = Dashboard.model_validate(grant["dashboard"])
        profile = PostgresConnectionRepository.profile_from_row(
            dict(grant["profile"], credential_stored=grant["credential_stored"])
        )
        endpoint = grant["host"], grant["port"], grant["database_name"]
    else:
        dashboard = services.dashboards.get(grant["owner_id"], grant["dashboard_id"])
        model = services.models.get(grant["owner_id"], dashboard.model_id)
        source = services.connections.get(model.connection_owner_id or grant["owner_id"], model.connection_id)
        profile = services.connections.get(grant["connection_owner_id"], grant["connection_id"])
        endpoint = source.host, source.port, source.database
    if (profile.ownership != "schemii" or profile.owner_id != grant["connection_owner_id"]
            or profile.id != grant["connection_id"]):
        raise ApiProblem(403, "report_access_revoked", "The role no longer has a Schemii-owned database connection.")
    if endpoint != (profile.host, profile.port, profile.database):
        raise ApiProblem(409, "report_source_mismatch", "The assigned connection must target the report's database server and database.")
    return dashboard, profile


def _scope(services, access):
    scoped = SimpleNamespace(**vars(services))
    scoped.connections = access
    scoped.console = ReportConsole(services.console, access)
    scoped.report_access = access
    return scoped


def prepare_dashboard(request, actor, dashboard_id, *, export=False, drill=False):
    services, auth = request.app.state.services, _enabled(request)
    token = getattr(request, "cookies", {}).get("schemii_session")
    owned = _owned_dashboard(services, auth, actor, token, dashboard_id)
    if owned is not None:
        dashboard, scoped = owned
        return dashboard, scoped, {"edit": True, "export": True, "drill": True}
    grant = report_grant(auth, actor, token, dashboard_id, export=export, drill=drill, opening=True)
    dashboard, profile = _shared_source(services, auth, grant)
    access = ReportAccess(services, auth, actor, grant, dashboard, dashboard.model_id, profile, token)
    access.check()
    scoped = _scope(services, access)
    scoped.models = ReportModels(access)
    scoped.model_catalogs = ReportCatalogs(services.model_catalogs, access)
    return dashboard, scoped, {"edit": False, "export": grant["can_export"], "drill": grant["can_drill"]}


class OwnerReportAccess:
    def __init__(self, services, auth, actor, resource_id, token):
        self.services, self.auth, self.actor = services, auth, actor
        self.resource_id, self.token = resource_id, token
        self.connection_owner_id = actor
        self.connections = services.connections.for_product("schemer")
        self.store = _postgres_store(auth)
        self._source = None

    def _authorize(self, actor, connection_id=None, *, identity_only=False):
        if actor != self.actor:
            raise ApiProblem(403, "report_source_forbidden", "This connection belongs to another account.")
        if self.store is not None:
            row = read_author(self.store, actor, self.token, connection_id, identity_only=identity_only)
            if row is not None:
                if connection_id is not None:
                    expected = "user" if row["owner_id"] == actor else "schemii"
                    if row["id"] != connection_id or row["ownership"] != expected:
                        raise ConnectionNotFoundError("PostgreSQL connection was not found")
                return row
        else:
            user = self.auth.resolve(self.token)
            if (user and not user.get("disabled") and user.get("id") == actor
                    and {"schemer:access", "schemer:author"}.issubset(self.auth.capabilities(actor))):
                return None
        raise ApiProblem(403, "report_access_revoked", "Your report access has been removed. Sign in again or contact an administrator.")

    def _bind(self, connection_id, owner, database, revision):
        # One request, one source. Pin identity before starting any workers,
        # never the authorization decision or a live connection.
        identity = (connection_id, owner, database, revision)
        if self._source is None:
            self._source = identity
            self.connection_owner_id = owner
        elif self._source != identity:
            raise ApiProblem(409, "report_connection_changed", "The report connection changed. Reload the report.")

    def check(self):
        if self._source is None:
            self._authorize(self.actor)
        else:
            self.check_source(self.actor, self._source[0])

    def get(self, actor, connection_id):
        row = self._authorize(actor, connection_id)
        profile = (PostgresConnectionRepository.profile_from_row(row) if row is not None
                   else self.connections.get(actor, connection_id))
        self._bind(connection_id, profile.owner_id or actor, profile.database, profile.revision)
        return profile

    def check_source(self, actor, connection_id, database=None, owner_id=None):
        try:
            row = self._authorize(actor, connection_id, identity_only=True)
            if row is not None:
                owner, name, revision = row["owner_id"], row["database_name"], row["revision"]
            else:
                profile = self.connections.get(actor, connection_id)
                owner, name, revision = profile.owner_id or actor, profile.database, profile.revision
        except ConnectionNotFoundError as error:
            raise ApiProblem(403, "report_access_revoked", "Your report access has been removed.") from error
        if (owner_id is not None and owner != owner_id) or (database is not None and name != database):
            raise ApiProblem(409, "report_connection_changed", "The report connection changed. Reload the report.")
        self._bind(connection_id, owner, name, revision)

    @contextmanager
    def use(self, actor, connection_id):
        profile = self.get(actor, connection_id)
        # The owner's lock can block. Resolve under it, then recheck the
        # session, same-role grant and current private-first identity together.
        owner = profile.owner_id or actor
        with self.services.connections.use(owner, connection_id) as target:
            self.check()
            if (target.id != connection_id or target.owner_id != owner
                    or target.ownership != profile.ownership or target.database != profile.database
                    or target.revision != profile.revision):
                raise ApiProblem(409, "report_connection_changed", "The report connection changed. Reload the report.")
            yield target


def owned_report_services(request, actor, resource_id):
    services, auth = request.app.state.services, _enabled(request)
    if auth is None:
        return services
    access = OwnerReportAccess(services, auth, actor, resource_id, request.cookies.get('schemii_session'))
    access.check()
    return _scope(services, access)
