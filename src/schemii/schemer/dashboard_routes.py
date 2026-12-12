"""Save private dashboard definitions independently of current slicer values."""
from contextlib import contextmanager
from fastapi import APIRouter, Depends, Query, Request, Response
from schemii.common.api.errors import ApiProblem
from schemii.common.metadata.models import Principal, get_current_principal
from schemii.schemoo.models import ExploreState
from schemii.schemoo.derived import type_family
from schemii.schemoo.routes import api_errors
from schemii.schemoo.service import load_model, model_catalog, plan_query
from .time_analysis import validate_time_analysis
from .access import available_dashboards, owned_report_services, prepare_dashboard
from .dashboard_models import Dashboard, DashboardCreate, DashboardUpdate
from .dashboard_store import (DashboardNotFoundError, DashboardConflictError,
                              DashboardLimitError, DashboardStorageUnavailableError)

router = APIRouter(prefix="/api/v1/schemer/dashboards", tags=["schemer"])


def _dashboard_scopes(model, dashboard):
    # Required conditional rules are set on tiles. New model revisions are
    # unpublished until the author updates the dashboard.
    if model.revision != dashboard.model_revision:
        return []
    return [scope for scope in model.definition.scopes
            if (scope.requirement == "optional" and scope.id in dashboard.optional_filters)
            or (scope.requirement == "required" and scope.kind == "required")]


def viewer_scopes(model, dashboard, catalog):
    """Limit dashboard controls to bindings available on the viewer's connection."""
    columns = {table["name"]: {c["name"] for c in table["columns"]} for table in catalog["tables"]}
    sources = {node.id: node.table for node in model.definition.nodes if not node.derivation}

    def readable_domain(domain):
        if domain is None:
            return True
        # Like domain_query, resolve aliases before considering any saved table hint.
        table = sources.get(domain.nodeId) if domain.nodeId is not None else domain.table
        fields = columns.get(table, ())
        return domain.column in fields and (not domain.labelColumn or domain.labelColumn in fields)

    def readable_rule(condition):
        fields = columns.get(sources.get(condition.table), ())
        return (condition.column in fields
                and (not condition.compareColumn or condition.compareColumn in fields)
                and readable_domain(condition.domain))

    def available(option):
        return (all(readable_rule(c) for c in option.conditions)
                and all(readable_domain(item.domain) for item in option.inputs))

    # Dropping individual alternatives could silently change the default.
    return [scope for scope in _dashboard_scopes(model, dashboard)
            if all(available(option) for option in scope.alternatives)]


def viewer_control(scope):
    def control(item):
        result = item.model_dump(include={"id", "label", "type", "defaultValue"})
        if item.domain:
            label = item.domain.labelColumn
            result["domain"] = {"hasLabel": bool(label and label != item.domain.column)}
        return result

    alternatives = []
    for option in scope.alternatives:
        bindings = [{"parameterId": c.parameterId, "operator": c.operator}
                    for c in option.conditions if c.parameterId is not None]
        bound = {binding["parameterId"] for binding in bindings}
        alternatives.append({"id": option.id, "label": option.label,
                             "inputs": [control(item) for item in option.inputs if item.id in bound],
                             "conditions": bindings or ([{"fixed": True}] if option.conditions else [])})
    return {"id": scope.id, "label": scope.label, "kind": scope.kind,
            "requirement": scope.requirement, "alternatives": alternatives}


def check_viewer_parameter(scopes, body):
    if not any(scope.id == body.scope_id and option.id == body.alternative_id
               and any(item.id == body.parameter_id for item in option.inputs)
               and any(c.parameterId == body.parameter_id for c in option.conditions)
               for scope in scopes for option in scope.alternatives):
        raise ApiProblem(403, "report_parameter_forbidden", "This filter is not available on the dashboard.")


def viewer_dashboard(dashboard, model):
    # The browser sends tile IDs. Fixed predicates and tile-specific parameters
    # only belong to the saved query, even when the user can drill or export.
    tiles = [tile.model_copy(update={
        "report_filters": [], "selections": {},
        "detail_fields": tile.detail_fields if tile.kind == "detail" else [],
    }) for tile in dashboard.tiles]
    # Saved dashboards can retain selections from removed scopes and inputs.
    selections = {}
    for scope in _dashboard_scopes(model, dashboard):
        selected = dashboard.selections.get(scope.id)
        if selected is None:
            continue
        bound = {c.parameterId for option in scope.alternatives for c in option.conditions}
        values = {key: value for key, value in selected.values.items() if key in bound}
        selections[scope.id] = selected.model_copy(update={"values": values})
    return dashboard.model_copy(update={"tiles": tiles, "selections": selections})


@contextmanager
def report_planning(permissions):
    """Keep author diagnostics, including source drift and bindings, out of viewer errors."""
    try:
        yield
    except ValueError as error:
        if permissions["edit"]:
            raise
        raise ApiProblem(422, "invalid_dashboard", "Ask the report owner to review this tile.") from error
    except ApiProblem as error:
        if permissions["edit"] or error.code not in {
            "model_source_drift", "field_not_exposed", "invalid_model_query", "parameter_unbound",
        }:
            raise
        message = ("Check the report filters and try again. If the problem persists, contact the report owner."
                   if error.code == "invalid_model_query" else
                   "This report uses unavailable fields. Ask the report owner to review it.")
        raise ApiProblem(error.status_code, error.code, message) from error


@contextmanager
def dashboard_errors():
    with api_errors():
        try:
            yield
        except DashboardNotFoundError as error:
            raise ApiProblem(404, "dashboard_not_found", str(error)) from error
        except DashboardConflictError as error:
            raise ApiProblem(409, "dashboard_revision_conflict", str(error),
                             details={"currentRevision": error.current_revision}) from error
        except DashboardLimitError as error:
            raise ApiProblem(413, "dashboard_limit_reached", str(error)) from error
        except DashboardStorageUnavailableError as error:
            raise ApiProblem(503, "dashboard_storage_unavailable", str(error), retryable=True) from error
        except ValueError as error:
            raise ApiProblem(422, "invalid_dashboard", str(error)) from error


def validate_dashboard(services, owner, body):
    maximum = min(20, services.admin_config.console.maximum_statements_per_run)
    if len(body.tiles) > maximum:
        raise ApiProblem(422, "dashboard_tile_execution_limit",
                         f"A dashboard can contain at most {maximum} tiles in one retained execution.",
                         details={"maximumTiles": maximum})
    model = load_model(services, owner, body.model_id, body.model_revision)
    scopes = {scope.id: scope for scope in model.definition.scopes}
    invalid_optional = [scope_id for scope_id in body.optional_filters
                        if scope_id not in scopes or scopes[scope_id].requirement != "optional"]
    if invalid_optional:
        raise ValueError("Optional dashboard filters must be model scopes marked optional in Schemoo")
    invalid_current_selections = [scope_id for scope_id in body.selections
                                  if scope_id in scopes and not (
                                      scopes[scope_id].kind == "required" and scopes[scope_id].requirement == "required"
                                      or scope_id in body.optional_filters)]
    if invalid_current_selections:
        raise ValueError("Dashboard selections must belong to always-evaluated scopes or exposed optional filters")
    if any(selection.active and scope_id not in body.optional_filters
           for scope_id, selection in body.selections.items()):
        raise ValueError("Only exposed optional dashboard filters may be activated")
    if not body.tiles:
        return
    catalog = model_catalog(services, owner, model)
    # Saving is independent of runtime slicer values. The real query keeps every
    # model scope; this validation copy only checks authored fields and filters.
    definition = model.definition.model_copy(update={"scopes": []})
    nodes = {node.id: node for node in model.definition.nodes}
    tables = {table["name"]: table for table in catalog["tables"]}

    def numeric(node_id, column):
        node = nodes.get(node_id)
        if not node:
            return False
        if node.derivation:
            output = next((item for item in node.derivation.outputs if item.id == column), None)
            if output:
                if output.operation in {"count", "count_distinct", "add", "subtract", "multiply", "divide", "sum", "avg"}:
                    return True
                if output.operation == "list":
                    return False
                return numeric(output.nodeId or node.derivation.source, output.column)
            return numeric(node.derivation.source, column)
        details = next((c for c in tables[node.table]["columns"] if c["name"] == column), {})
        return type_family(details) == "numeric"

    for tile in body.tiles:
        if any(key not in scopes or scopes[key].kind == "required" or scopes[key].requirement == "optional"
               for key in tile.selections):
            raise ValueError("Tile selections may only override required source-conditional model filters")
        for fields in (tile.dimensions + tile.measures, tile.detail_fields):
            if fields:
                plan_query(catalog, definition, ExploreState(root=definition.root, fields=fields,
                    reportFilters=tile.report_filters, limit=tile.limit), model.catalog_fingerprint)
        validate_time_analysis(tile, catalog, definition)
        for field in tile.measures:
            if tile.kind in {"bar", "line", "donut"} and field.aggregate not in {"count", "count_distinct"} and not numeric(field.table, field.column):
                raise ValueError("Charts require numeric measures")
            if field.aggregate in {"sum", "avg"} and not numeric(field.table, field.column):
                raise ValueError("SUM and AVG measures require numeric fields")
            if field.aggregate == "none":
                node = next((n for n in definition.nodes if n.id == field.table), None)
                if not node or not node.derivation or node.derivation.kind != "aggregate" or not any(
                    output.id == field.column for output in node.derivation.outputs):
                    raise ValueError("Raw measures require an aggregation; only model aggregate outputs may use none")


@router.get("")
def list_dashboards(request: Request, principal: Principal = Depends(get_current_principal)):
    with dashboard_errors():
        actor = principal.user_id
        auth = getattr(request.app.state, "auth", None)
        author = not auth or not auth.enabled or {"schemer:access", "schemer:author"}.issubset(auth.capabilities(actor))
        summary = {"id": True, "name": True, "revision": True, "tiles": {"__all__": {"id", "title", "kind"}}}
        return {"dashboards": [d.model_dump(mode="json", by_alias=True,
                               include=None if author and d.owner_id == actor else summary)
                               for d in available_dashboards(request, actor)]}


@router.post("", response_model=Dashboard, status_code=201)
def create_dashboard(body: DashboardCreate, request: Request,
                     principal: Principal = Depends(get_current_principal)):
    with dashboard_errors():
        services = owned_report_services(request, principal.user_id, body.model_id)
        validate_dashboard(services, principal.user_id, body)
        return request.app.state.services.dashboards.create(principal.user_id, body)


@router.get("/{dashboard_id}", response_model=Dashboard)
def get_dashboard(dashboard_id: str, request: Request,
                  principal: Principal = Depends(get_current_principal)):
    with dashboard_errors():
        dashboard, services, permissions = prepare_dashboard(request, principal.user_id, dashboard_id)
        return dashboard if permissions["edit"] else viewer_dashboard(dashboard, services.report_access.model)


@router.put("/{dashboard_id}", response_model=Dashboard)
def update_dashboard(dashboard_id: str, body: DashboardUpdate, request: Request,
                     principal: Principal = Depends(get_current_principal)):
    with dashboard_errors():
        services = request.app.state.services
        services.dashboards.get(principal.user_id, dashboard_id)
        scoped = owned_report_services(request, principal.user_id, body.model_id)
        validate_dashboard(scoped, principal.user_id, body)
        return services.dashboards.update(principal.user_id, dashboard_id, body)


@router.delete("/{dashboard_id}", status_code=204)
def delete_dashboard(dashboard_id: str, request: Request,
                     expected_revision: int = Query(ge=1, alias="expectedRevision"),
                     principal: Principal = Depends(get_current_principal)):
    with dashboard_errors():
        request.app.state.services.dashboards.delete(principal.user_id, dashboard_id, expected_revision)
        return Response(status_code=204)
