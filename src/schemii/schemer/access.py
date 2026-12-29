"""Authorize a saved dashboard without borrowing its author's execution identity.

An execution keeps the viewer as its owner. Only the explicitly granted source
profile is resolved as another owner, through a bounded internal capability.
"""
from contextlib import contextmanager
from types import SimpleNamespace
from typing import TYPE_CHECKING

from schemii.common.api.errors import ApiProblem
from schemii.common.backends import BackendUnavailableError
from schemii.common.connections.models import SCHEMII_CONNECTION_OWNER_ID, is_file_id
from schemii.common.connections.operations import TargetBinding, TargetChangedError, TargetOperation, TargetPermissions
from schemii.common.connections.policy import ConnectionTargetForbiddenError
from schemii.common.connections.postgres_store import PostgresConnectionRepository
from schemii.common.connections.store import ConnectionNotFoundError
from schemii.schemoo.store import ModelNotFoundError
from .admission import admit_source
from .dashboard_models import Dashboard
from .dashboard_store import DashboardNotFoundError, InMemoryDashboardRepository
from .report_decision import inventory_decision, read_author, read_decision, read_owned_dashboard

if TYPE_CHECKING:
    from schemii.services import ApplicationServices


def _enabled(request):
    auth = getattr(request.app.state, "auth", None)
    return auth if auth is not None and auth.enabled else None


def available_dashboards(request, actor, *, summary=False):
    services = request.app.state.services
    repository = services.dashboards
    auth = _enabled(request)
    author = auth is None or {"schemer:access", "schemer:author"}.issubset(auth.capabilities(actor))
    owned = repository.list(actor, summary=summary) if author else []
    dashboards = {item.id: item for item in owned}
    shared = {g["dashboard_id"]: g for g in auth.dashboard_grants(actor)
              if g["dashboard_id"] not in dashboards} if auth else {}
    if shared:
        keys = [(g["owner_id"], key) for key, g in shared.items()]
        items = repository.shared(keys, summary=summary)
        token = request.cookies.get("schemii_session")
        _, current = inventory_decision(services, auth, actor, token, {}, shared, listing=True)
        for item in items:
            row = current.get(item.id)
            if not row or row["source"].database != row["database"]:
                continue
            try:
                binding = services.connections.check_profile_operation(
                    actor, "schemer", row["profile"], TargetOperation.REPORT_READ,
                    grant=row["source_grant"], report_only=True)
                _match_source(services.connections, row["source"], binding)
            except (ApiProblem, BackendUnavailableError, ConnectionNotFoundError, ConnectionTargetForbiddenError):
                continue
            dashboards[item.id] = item
    return list(dashboards.values())


def report_grant(auth, actor, token, dashboard_id, *, export=False, drill=False, bound=None, opening=False):
    if not token:
        raise ApiProblem(403, "report_access_revoked", "Sign in again to open this report.")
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


def _changed():
    return ApiProblem(409, "report_connection_changed", "The report connection changed. Reload the report.")


def _forbidden():
    return ApiProblem(403, "report_source_forbidden", "This report cannot use that database connection.")


def _match_source(connections, source, binding):
    original = connections.target_identity(source)
    # PostgreSQL viewers can have a different login on the same database.
    # A file grant names one exact profile, including its revision and generation.
    if (original.resource != binding.identity.resource
            or (is_file_id(source.id) and original != binding.identity)):
        raise ApiProblem(409, "report_source_mismatch", "The assigned connection must target the report's database.")
    return original


class _ReportTarget:
    """One report request. Never retain a resolved connection or authorize by binding alone."""

    services: "ApplicationServices"
    binding: TargetBinding | None = None
    product = "schemer"
    report_only = False
    supports_export = False
    # Console rechecks the assistant's per-action contributors before each statement.
    check_contributors = None
    permissions = None

    def _check_grant(self, observe, profile, grant, revision):
        if profile.ownership == "schemii":
            permissions = TargetPermissions.from_grant(
                profile.id, dict(grant, grant_revision=revision) if grant else None, report_only=self.report_only)
        else:
            permissions = TargetPermissions(grant_revision=revision)
        if observe is not None:
            try:
                permissions = observe(permissions, self.grant if self.report_only else None)
            except ConnectionNotFoundError as error:
                raise ApiProblem(403, "report_access_revoked", "Your report access changed. Reload the report.") from error
        self._require_permissions(permissions)
        self.permissions = permissions

    def _require_permissions(self, expected):
        if expected is not None and self.permissions is not None and expected != self.permissions:
            raise ApiProblem(403, "report_access_revoked", "Your report access changed. Reload the report.")

    def _bind(self, profile, grant, operation, expected=None):
        if self.permissions is None:
            raise _forbidden()
        if operation not in (self.operation, TargetOperation.INSPECT_CATALOG,
                             TargetOperation.INSPECT_READABLE, TargetOperation.AI_READ):
            raise _forbidden()
        required = {self.operation, operation} - {TargetOperation.REPORT_READ}
        if self.check_contributors is not None:
            required.add(TargetOperation.AI_READ)
        try:
            binding = self.services.connections.check_profile_operation(
                self.actor, self.product, profile, TargetOperation.REPORT_READ,
                grant=grant, report_only=self.report_only, also=tuple(required), expected=self.binding)
            binding = binding.for_operation(operation, self.permissions.grant_revision, expected)
            if self.check_contributors is not None:
                self.check_contributors()
        except TargetChangedError as error:
            raise _changed() from error
        if self.binding is None:
            admit_source(binding)
            self.binding = binding.reference
            self.connection_owner_id = binding.identity.owner_id
            registration = self.services.connections.backends.saved_registration(profile)
            operations = (registration.placement.operations if self.services.connections.directory
                          else registration.operations)
            self.supports_export = TargetOperation.REPORT_EXPORT in operations
        return binding

    @contextmanager
    def use_operation(self, actor, connection_id, operation, *, expected=None, check_access=None,
                      deadline=None, cancel=None, expected_permissions=None):
        def check():
            binding = self.check_operation(actor, connection_id, operation, expected=expected,
                                           expected_permissions=expected_permissions)
            if check_access is not None:
                check_access()
            return binding, self.permissions

        try:
            with self.services.connections.use_checked_operation(
                check, operation, deadline=deadline, cancel=cancel,
            ) as target:
                yield target
        except TargetChangedError as error:
            raise _changed() from error


class ReportAccess(_ReportTarget):
    report_only = True

    def __init__(self, services, auth, actor, grant, dashboard, profile, source, session_token=None, *, export=False):
        self.services, self.auth, self.actor = services, auth, actor
        self.grant = {key: grant[key] for key in ("role_id", "owner_id", "dashboard_id", "connection_owner_id",
                                                   "connection_id", "can_export", "can_drill")}
        self.dashboard, self.model_id, self.profile = dashboard, dashboard.model_id, profile
        self.session_token = session_token
        self.resource_id = dashboard.id
        self._observe = auth.store.observe_grants(actor, self.product, profile.id, self.resource_id)
        self.operation = TargetOperation.REPORT_EXPORT if export else TargetOperation.REPORT_READ
        if export and not self.grant["can_export"]:
            raise _forbidden()
        self.source, _ = self._compare_source(profile, source, grant, self.operation)
        self._model = None

    def _compare_source(self, profile, source, row, operation, expected=None):
        if (self.grant["connection_owner_id"] != SCHEMII_CONNECTION_OWNER_ID
                or profile.ownership != "schemii" or profile.owner_id != self.grant["connection_owner_id"]
                or profile.id != self.grant["connection_id"]):
            raise ApiProblem(403, "report_access_revoked", "The role no longer has a Schemii-owned database connection.")
        grant = dict(row["source_grant"], can_export=row["can_export"])
        if grant["role_id"] != self.grant["role_id"]:
            raise _forbidden()
        self._check_grant(self._observe, profile, grant, row.get("grant_revision", 0))
        binding = self._bind(profile, grant, operation, expected)
        return _match_source(self.services.connections, source, binding), binding

    def check(self):
        self.check_operation(self.actor, self.profile.id, self.operation)

    def check_operation(self, actor, connection_id, operation, *, expected=None, expected_permissions=None):
        if actor != self.actor or connection_id != self.profile.id:
            raise _forbidden()
        row = report_grant(self.auth, actor, self.session_token, self.resource_id, bound=self.grant)
        if self.auth.store.factory:
            dashboard_revision = row["dashboard_revision"]
            if dashboard_revision is None:
                raise DashboardNotFoundError("Dashboard was not found")
            profile, source = _decision_profiles(row)
            if row["model_id"] != self.model_id:
                raise _changed()
        else:
            if not isinstance(self.services.dashboards, InMemoryDashboardRepository):
                raise _changed()
            dashboard_revision = self.services.dashboards.revision(self.grant["owner_id"], self.resource_id)
            profile = self.services.connections.get(self.grant["connection_owner_id"], connection_id)
            source = self.services.connections.get(self.source.owner_id, self.source.profile_id)
        if dashboard_revision != self.dashboard.revision:
            raise ApiProblem(409, "dashboard_revision_conflict", "The dashboard changed. Reload the report.")
        identity, binding = self._compare_source(profile, source, row, operation, expected)
        if identity != self.source:
            raise _changed()
        self._require_permissions(expected_permissions)
        # A shared viewer can lose fields or rows when the author edits the
        # rules, even while the role, dashboard and source stay unchanged.
        if not self.auth.store.factory or (self._model is not None and row["model_revision"] != self._model.revision):
            self.current_model()
        return binding

    def current_model(self):
        if self.services.models is None:
            raise _changed()
        current = self.services.models.get(self.grant["owner_id"], self.model_id)
        if ((current.connection_owner_id or current.owner_id) != self.source.owner_id
                or current.connection_id != self.source.profile_id or current.database != self.profile.database):
            raise _changed()
        previous = self._model
        if previous is not None and (previous.namespace != current.namespace or previous.definition != current.definition
                                     or (self.dashboard.has_named_measures and previous.revision != current.revision)):
            raise ApiProblem(409, "model_revision_conflict", "The report model changed. Reload the report.")
        self._model = current
        return current

    def get(self, actor, connection_id):
        self.check_operation(actor, connection_id, self.operation)
        return self.profile


class ReportModels:
    def __init__(self, access):
        self.access = access

    def get(self, actor, model_id):
        access = self.access
        access.check()
        if actor != access.actor or model_id != access.model_id:
            raise ModelNotFoundError("The model was not found")
        return access.current_model().model_copy(update={
            "connection_id": access.profile.id,
            "connection_owner_id": access.connection_owner_id,
        })


class ReportConsole:
    def __init__(self, console, access):
        self.console, self.access = console, access

    def _validate(self, owner, connection_access):
        if owner != self.access.actor or (connection_access is not None and connection_access is not self.access):
            raise _forbidden()

    def reserve_read_target(self, owner, *, connection_access=None, operation=None, expected=None, **kwargs):
        self._validate(owner, connection_access)
        if operation is not None and operation is not self.access.operation:
            raise _forbidden()
        connection_id = kwargs["connection_id"]
        if isinstance(self.access, OwnerReportAccess):
            binding = self.access.check_source(owner, connection_id, kwargs["database"], expected=expected)
        else:
            binding = self.access.check_operation(owner, connection_id, self.access.operation, expected=expected)
            if kwargs["database"] != self.access.profile.database:
                raise _changed()
        if self.access.auth is not None:
            self.access.auth.audit(owner, "report.execute", f"{self.access.resource_id}:{connection_id}")
        return self.console.reserve_read_target(owner, connection_access=self.access,
            operation=self.access.operation, expected=binding, **kwargs)

    def run(self, owner, execution_id, *, connection_access=None):
        self._validate(owner, connection_access)
        try:
            self.access.check()
        except Exception:
            # A denial before the Console claims this reservation must retire it.
            self.console.cancel(owner, None, execution_id)
            raise
        return self.console.run(owner, execution_id, connection_access=self.access)

    def page(self, owner, *args, connection_access=None, **kwargs):
        self._validate(owner, connection_access)
        self.access.check()
        result = self.console.page(owner, *args, connection_access=self.access, **kwargs)
        self.access.check()
        return result

    def __getattr__(self, name):
        # Cleanup remains possible even when a grant is revoked.
        return getattr(self.console, name)


class ReportCatalogs:
    def __init__(self, base, access):
        self.base, self.access = base, access

    def get(self, services, actor, connection_id, namespace, *, fresh=False, require_readable=False):
        # ModelCatalogs projects grants through this report's scoped connection.
        if (services.connections is not self.access or actor != self.access.actor
                or connection_id != self.access.profile.id
                or namespace != self.access.current_model().namespace):
            raise ApiProblem(403, "report_source_forbidden", "This report cannot use that database connection.")
        catalog = self.base.get(services, actor, connection_id, namespace, fresh=True, require_readable=require_readable)
        # Recheck application grants and revisions after target I/O.
        self.access.check()
        return catalog


def _postgres_store(auth):
    store = getattr(auth, "store", None)
    return store if store is not None and store.factory else None


def _owned_dashboard(services, auth, actor, token, dashboard_id, *, export):
    store = _postgres_store(auth)
    if store is not None:
        row = read_owned_dashboard(store, actor, token, dashboard_id)
        if row is None:
            return None
        dashboard = Dashboard.model_validate(row)
        access = OwnerReportAccess(services, auth, actor, dashboard_id, token, export=export)
        return dashboard, _scope(services, access)

    try:
        dashboard = services.dashboards.get(actor, dashboard_id)
    except DashboardNotFoundError:
        if auth is None:
            raise
        return None
    if auth is None or {"schemer:access", "schemer:author"}.issubset(auth.capabilities(actor)):
        access = OwnerReportAccess(services, auth, actor, dashboard_id, token, export=export)
        access.check()
        return dashboard, _scope(services, access)
    return None


def _decision_profiles(row):
    if row["model_id"] is None:
        raise ModelNotFoundError("Semantic model was not found")
    if row["profile"] is None or row["source"] is None:
        raise ConnectionNotFoundError("Database connection was not found")
    profile = PostgresConnectionRepository.profile_from_row(
        dict(row["profile"], credential_stored=row.get("credential_stored", False)))
    source = PostgresConnectionRepository.profile_from_row(dict(row["source"], credential_stored=False))
    if source.database != row["model_database"]:
        raise _changed()
    return profile, source


def _shared_source(services, auth, grant):
    if grant["connection_owner_id"] != SCHEMII_CONNECTION_OWNER_ID:
        raise ApiProblem(403, "report_access_revoked", "The role no longer has a Schemii-owned database connection.")
    if auth.store.factory:
        if grant["dashboard"] is None:
            raise DashboardNotFoundError("Dashboard was not found")
        dashboard = Dashboard.model_validate(grant["dashboard"])
        profile, source = _decision_profiles(grant)
    else:
        dashboard = services.dashboards.get(grant["owner_id"], grant["dashboard_id"])
        model = services.models.get(grant["owner_id"], dashboard.model_id)
        source = services.connections.get(model.connection_owner_id or grant["owner_id"], model.connection_id)
        profile = services.connections.get(grant["connection_owner_id"], grant["connection_id"])
        if source.database != model.database:
            raise _changed()
    return dashboard, profile, source


def _scope(services, access):
    scoped = SimpleNamespace(**vars(services))
    scoped.connections = access
    scoped.console = ReportConsole(services.console, access) if services.console is not None else None
    scoped.report_access = access
    return scoped


def prepare_dashboard(request, actor, dashboard_id, *, export=False, drill=False):
    services, auth = request.app.state.services, _enabled(request)
    token = getattr(request, "cookies", {}).get("schemii_session")
    owned = _owned_dashboard(services, auth, actor, token, dashboard_id, export=export)
    if owned is not None:
        dashboard, scoped = owned
        return dashboard, scoped, {"edit": True, "export": True, "drill": True}
    grant = report_grant(auth, actor, token, dashboard_id, export=export, drill=drill, opening=True)
    dashboard, profile, source = _shared_source(services, auth, grant)
    access = ReportAccess(services, auth, actor, grant, dashboard, profile, source, token, export=export)
    access.check()
    scoped = _scope(services, access)
    scoped.models = ReportModels(access)
    scoped.model_catalogs = ReportCatalogs(services.model_catalogs, access)
    return dashboard, scoped, {"edit": False, "export": grant["can_export"] and access.supports_export,
                               "drill": grant["can_drill"]}


class OwnerReportAccess(_ReportTarget):
    def __init__(self, services, auth, actor, resource_id, token, *, export=False):
        self.services, self.auth, self.actor = services, auth, actor
        self.resource_id, self.token = resource_id, token
        self.connection_owner_id = actor
        self.connections = services.connections.for_product("schemer")
        self.store = _postgres_store(auth)
        self.operation = TargetOperation.REPORT_EXPORT if export else TargetOperation.REPORT_READ

    def _authorize(self, actor, connection_id=None, *, identity_only=False):
        if actor != self.actor:
            raise ApiProblem(403, "report_source_forbidden", "This connection belongs to another account.")
        if self.auth is None:
            return None
        if self.store is not None:
            row = read_author(self.store, actor, self.token, connection_id, identity_only=identity_only)
            if row is not None:
                if connection_id is not None:
                    expected = "user" if row["owner_id"] == actor else "schemii"
                    if row["id"] != connection_id or row["ownership"] != expected:
                        raise ConnectionNotFoundError("Database connection was not found")
                return row
        else:
            user = self.auth.resolve(self.token)
            if (user and not user.get("disabled") and user.get("id") == actor
                    and {"schemer:access", "schemer:author"}.issubset(self.auth.capabilities(actor))):
                return None
        raise ApiProblem(403, "report_access_revoked", "Your report access has been removed. Sign in again or contact an administrator.")

    def check(self):
        if self.binding is None:
            self._authorize(self.actor)
        else:
            self.check_source(self.actor, self.binding.identity.profile_id)

    def _profile(self, actor, connection_id, *, identity_only=False, ai=False):
        observe = self.auth.store.observe_grants(actor, self.product, connection_id) if self.auth else None
        row = self._authorize(actor, connection_id, identity_only=identity_only)
        revision = row.pop("grant_revision") if row is not None else 0
        if row is not None:
            grant = row.pop("source_grant")
            profile = PostgresConnectionRepository.profile_from_row(row)
        else:
            profile = self.connections.get(actor, connection_id)
            grant = None
            if profile.ownership == "schemii" and self.auth:
                required = ("allow_ai",) if is_file_id(connection_id) and (ai or self.check_contributors) else ()
                grant = self.auth.connection_access(actor, connection_id, self.product, required=required)
        self._check_grant(observe, profile, grant, revision)
        return profile, grant

    def get(self, actor, connection_id):
        profile, grant = self._profile(actor, connection_id)
        self._bind(profile, grant, self.operation)
        return profile

    def check_operation(self, actor, connection_id, operation, *, expected=None, expected_permissions=None):
        profile, grant = self._current_profile(actor, connection_id, ai=operation is TargetOperation.AI_READ)
        self._require_permissions(expected_permissions)
        return self._bind(profile, grant, operation, expected)

    def _current_profile(self, actor, connection_id, *, ai=False):
        try:
            return self._profile(actor, connection_id, identity_only=True, ai=ai)
        except ConnectionNotFoundError as error:
            raise ApiProblem(403, "report_access_revoked", "Your report access has been removed.") from error

    def check_source(self, actor, connection_id, database=None, owner_id=None, *, expected=None):
        profile, grant = self._current_profile(actor, connection_id)
        if (owner_id is not None and profile.owner_id != owner_id) or (database is not None and profile.database != database):
            raise _changed()
        return self._bind(profile, grant, self.operation, expected)


def owned_report_services(request, actor, resource_id, *, export=False):
    services, auth = request.app.state.services, _enabled(request)
    token = getattr(request, "cookies", {}).get("schemii_session")
    access = OwnerReportAccess(services, auth, actor, resource_id, token, export=export)
    access.check()
    return _scope(services, access)
