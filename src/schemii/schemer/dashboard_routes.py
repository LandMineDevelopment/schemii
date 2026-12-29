"""Validate authored dashboard definitions and any saved model inputs."""
from contextlib import contextmanager
from datetime import datetime, timezone
from fastapi import APIRouter, Depends, Query, Request, Response
from schemii.common.api.errors import ApiProblem
from schemii.common.metadata.models import Principal, get_current_principal
from schemii.schemoo.models import ExploreState, ModelScope, ScopeSelection
from schemii.schemoo.prototype import resolve_parameter
from schemii.schemoo.api_errors import api_errors
from schemii.schemoo.service import QueryPlanner, document, load_model, model_catalog
from .time_analysis import source_type, validate_time_analysis
from .tile_measures import measure_fields, validation_selections
from .tile_queries import plan_drill_fields, plan_tile_output, tile_report_query
from .viewer import viewer_dashboard, viewer_scopes
from .access import available_dashboards, owned_report_services, prepare_dashboard
from .dashboard_models import Dashboard, DashboardCreate, DashboardUpdate
from .dashboard_store import (DashboardNotFoundError, DashboardConflictError,
                              DashboardLimitError, DashboardStorageUnavailableError)

router = APIRouter(prefix="/api/v1/schemer/dashboards", tags=["schemer"])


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


def _validate_selections(scopes: dict[str, ModelScope], selections: dict[str, ScopeSelection]) -> None:
    """Allow incomplete dashboards, but never persist an invalid active override."""
    today = datetime.now(timezone.utc).date().isoformat()
    for key, selection in selections.items():
        scope = scopes.get(key)
        if scope is None:
            continue
        choice = selection.alternativeId
        option = next((item for item in scope.alternatives if choice is None or item.id == choice), None)
        if option is None:
            raise ValueError(f"Unknown alternative for {scope.label or key}.")
        if scope.requirement == "optional" and not selection.active:
            continue
        conditions = [document(item) for item in option.conditions]
        for parameter in option.inputs:
            try:
                resolved = resolve_parameter(document(parameter), conditions, selection.values, today)
                if resolved is None and selection.values.get(parameter.id) not in (None, "", []):
                    raise ValueError(f"{parameter.label} cannot be blank.")
            except ValueError as error:
                raise ApiProblem(
                    422, "invalid_dashboard_filter", f"{scope.label or key}: {error}",
                    details={"scopeId": key, "parameterId": parameter.id},
                ) from error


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
    _validate_selections(scopes, body.selections)
    if not body.tiles:
        return
    named = body.has_named_measures
    catalog = model_catalog(services, owner, model, fresh=named, require_readable=named)
    # Legacy inline tiles may refer to unfinished model scopes. A saved
    # measure must prove its actual membership and grain before publication.
    definition = model.definition.model_copy(update={"scopes": []})
    planner = QueryPlanner(catalog, definition, model.catalog_fingerprint)
    if named:
        saved = QueryPlanner(catalog, model.definition, model.catalog_fingerprint, model_revision=model.revision)
        prompts = viewer_scopes(model, body, catalog)

    def numeric(node_id, column):
        return source_type(catalog, definition, node_id, column)[0] == "numeric"

    for tile in body.tiles:
        if any(key not in scopes or scopes[key].kind == "required" or scopes[key].requirement == "optional"
               for key in tile.selections):
            raise ValueError("Tile selections may only override required source-conditional model filters")
        _validate_selections(scopes, tile.selections)
        if tile.measure:
            selections = validation_selections(prompts, body, tile)
            explore = tile_report_query(body, tile, selections).explore
            original = plan_tile_output(saved, tile, explore, bounded=True)
            measures = measure_fields(original, tile)
            if tile.detail_fields:
                plan_drill_fields(saved, explore, original, tile.drill_sources(measures))
            continue
        if tile.measures:
            explore = ExploreState(root=definition.root, fields=tile.dimensions + tile.measures,
                                   reportFilters=tile.report_filters, limit=tile.limit)
            plan_tile_output(planner, tile, explore, bounded=True)
        if tile.detail_fields:
            planner.plan(ExploreState(root=definition.root, fields=tile.detail_fields,
                                      reportFilters=tile.report_filters, limit=tile.limit))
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
def list_dashboards(request: Request, principal: Principal = Depends(get_current_principal),
                    summary: bool = False) -> dict:
    """With summary=true, return only id, name and tileCount for every entry."""
    with dashboard_errors():
        return {"dashboards": available_dashboards(request, principal.user_id, summary=summary)}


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
        if permissions["edit"]:
            return dashboard
        visible, _ = viewer_dashboard(services, principal.user_id, dashboard)
        services.report_access.check()
        return visible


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
