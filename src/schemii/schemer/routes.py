"""Model-driven report planning and bounded execution."""

from typing import Annotated

from fastapi import APIRouter, BackgroundTasks, Depends, Query, Request
from fastapi.responses import StreamingResponse
from pydantic import Field

from schemii.common.api.errors import ApiProblem
from schemii.common.api.streams import CSV_DOWNLOAD, NDJSON_STREAM
from schemii.common.connections.models import is_file_id
from schemii.common.metadata.models import Principal, get_current_principal
from schemii.schemoo.api_errors import api_errors
from schemii.schemoo.domain import ParameterValuesRequest
from schemii.schemoo.models import Contract, ScopeSelection
from .access import owned_report_services, prepare_dashboard
from .admission import run_native
from .dashboard_dates import date_windows
from .dashboard_routes import dashboard_errors
from .dashboard_validation import maximum_tiles
from .models import ReportQuery
from .service import query_report, report_plan
from .streaming import viewer_plan
from .tile_queries import DashboardPlanning, tile_plan
from .viewer import (
    check_viewer_parameter, parameter_lookup_errors, project_viewer_dashboard,
    report_planning, viewer_binding_key, viewer_control, viewer_planning, viewer_scopes,
)

router = APIRouter(prefix="/api/v1/schemer", tags=["schemer"])


def _deliver(access, result):
    """Recheck the request's grant and binding after compiling the response."""
    access.check()
    return result


@router.post("/plan")
def plan_report(body: ReportQuery, request: Request,
                principal: Principal = Depends(get_current_principal)) -> dict:
    with api_errors():
        services = owned_report_services(request, principal.user_id, body.model_id)
        _, plan = report_plan(services, principal.user_id, body)
        return _deliver(services.report_access, plan.document)


@router.post("/query")
async def run_report(body: ReportQuery, request: Request,
                     principal: Principal = Depends(get_current_principal)) -> dict:
    with api_errors():
        services = await run_native(owned_report_services, request, principal.user_id, body.model_id)
        return await query_report(services, principal.user_id, body, request)


# Dashboard queries accept saved tile IDs, not client-authored SQL or models.
class TileRequest(Contract):
    expected_revision: int = Field(ge=1)
    selection: dict | None = Field(
        default=None,
        description="For drill, supply dimensions and measureIndex. Calculations also require "
                    "componentIndex from the tile plan's drillComponents. For pivots, use "
                    "measureIndex 0 and pivotScope cell (all levels), row, column or grand (none). "
                    "For rowSubtotal or columnSubtotal send only that axis's parent and the full other axis. "
                    "Use groupSubtotal for both parents, rowSubtotalTotal or columnSubtotalTotal for one "
                    "parent alone. Send row levels first. Totals must be enabled.",
    )
    selections: dict[str, ScopeSelection] | None = Field(default=None, max_length=20)


def _dashboard(request, owner, dashboard_id, body, *, export=False):
    dashboard, services, permissions = prepare_dashboard(request, owner, dashboard_id,
        export=export, drill=getattr(body, "selection", None) is not None)
    if dashboard.revision != body.expected_revision:
        raise ApiProblem(409, "dashboard_revision_conflict", "This dashboard changed. Reload it before running this tile.",
                         details={"currentRevision": dashboard.revision})
    planning = None
    if permissions["edit"]:
        if body.selections is not None:
            dashboard = dashboard.model_copy(update={"selections": body.selections})
    elif body.selections or dashboard.selections:
        with report_planning(permissions):
            planning = viewer_planning(services, owner, dashboard, body.selections)
            dashboard = planning.dashboard
    return dashboard, services, permissions, planning


@router.post("/dashboards/{dashboard_id}/tiles/{tile_id}/plan")
def plan_tile(dashboard_id: str, tile_id: str, body: TileRequest, request: Request,
              principal: Principal = Depends(get_current_principal)) -> dict:
    with dashboard_errors():
        dashboard, services, permissions, planning = _dashboard(request, principal.user_id, dashboard_id, body)
        with report_planning(permissions):
            _, plan = tile_plan(services, principal.user_id, dashboard, tile_id,
                                selection=body.selection, planning=planning)
        result = plan.document if permissions["edit"] else viewer_plan(
            plan.document, can_drill=permissions["drill"])
        return _deliver(services.report_access, result)


@router.post("/dashboards/{dashboard_id}/tiles/{tile_id}/executions", response_class=StreamingResponse, responses=NDJSON_STREAM)
async def execute_tile(dashboard_id: str, tile_id: str, body: TileRequest, request: Request,
                       tasks: BackgroundTasks,
                       principal: Principal = Depends(get_current_principal)):
    """Compatibility URL; report executions now own their entire stream."""
    return await stream_tile(dashboard_id, tile_id, body, request, principal)


class DashboardExecutionRequest(Contract):
    expected_revision: int = Field(ge=1)
    selections: dict[str, ScopeSelection] | None = Field(default=None, max_length=20)


@router.post("/dashboards/{dashboard_id}/executions", response_class=StreamingResponse, responses=NDJSON_STREAM)
async def execute_dashboard(dashboard_id: str, body: DashboardExecutionRequest, request: Request,
                            tasks: BackgroundTasks,
                            principal: Principal = Depends(get_current_principal)):
    """Compatibility URL for the bounded dashboard stream."""
    return await stream_dashboard(dashboard_id, body, request, principal)


@router.post("/dashboards/{dashboard_id}/tiles/{tile_id}/executions/stream", response_class=StreamingResponse, responses=NDJSON_STREAM)
async def stream_tile(dashboard_id: str, tile_id: str, body: TileRequest, request: Request,
                      principal: Principal = Depends(get_current_principal)):
    from .streaming import response
    with dashboard_errors():
        dashboard, services, permissions, planning = await run_native(
            _dashboard, request, principal.user_id, dashboard_id, body)
        with report_planning(permissions):
            model, plan = await run_native(tile_plan, services, principal.user_id, dashboard,
                                          tile_id, selection=body.selection, fresh=True, planning=planning)
        return response(services, principal.user_id, model, [{"tileId": tile_id, "plan": plan}])


@router.post("/dashboards/{dashboard_id}/executions/stream", response_class=StreamingResponse, responses=NDJSON_STREAM)
async def stream_dashboard(dashboard_id: str, body: DashboardExecutionRequest, request: Request,
                           principal: Principal = Depends(get_current_principal)):
    from .streaming import response
    with dashboard_errors():
        dashboard, services, permissions, planning = await run_native(
            _dashboard, request, principal.user_id, dashboard_id, body)
        maximum = maximum_tiles(services)
        if len(dashboard.tiles) > maximum:
            raise ApiProblem(422, "dashboard_tile_execution_limit",
                             f"A dashboard can run at most {maximum} tiles together.")
        tiles, errors, model = [], [], None
        planning = planning or DashboardPlanning(services, principal.user_id, dashboard)
        for tile in dashboard.tiles:
            try:
                with report_planning(permissions):
                    model, plan = await run_native(tile_plan, services, principal.user_id,
                                                 dashboard, tile.id, planning=planning)
            except ApiProblem as error:
                if error.status_code != 422:
                    raise
                errors.append({"tileId": tile.id, "message": error.message, "code": error.code})
                continue
            tiles.append({"tileId": tile.id, "plan": plan})
        await run_native(planning.check_current)
        return response(services, principal.user_id, model, tiles, errors)


@router.post("/query/stream", response_class=StreamingResponse, responses=NDJSON_STREAM)
async def stream_report(body: ReportQuery, request: Request,
                        principal: Principal = Depends(get_current_principal)):
    from .streaming import response
    with api_errors():
        services = await run_native(owned_report_services, request, principal.user_id, body.model_id)
        model, plan = await run_native(report_plan, services, principal.user_id, body,
                                      fresh=True, bounded=False)
        return response(services, principal.user_id, model, [{"tileId": "report", "plan": plan}])


# This endpoint accepts JSON clients and native browser downloads. Keep the
# existing manual parser so both paths retain the same validation errors.
_TILE_SCHEMA = {"$ref": "#/components/schemas/TileRequest"}
_TILE_EXPORT_BODY = {
    "required": True,
    "content": {
        "application/json": {"schema": _TILE_SCHEMA},
        "application/x-www-form-urlencoded": {
            "schema": {
                "type": "object",
                "required": ["payload"],
                "properties": {
                    "payload": {
                        "type": "string",
                        "description": "JSON-encoded TileRequest, including expectedRevision.",
                        "contentMediaType": "application/json",
                        "contentSchema": _TILE_SCHEMA,
                    }
                },
            }
        },
    },
}


@router.post(
    "/dashboards/{dashboard_id}/tiles/{tile_id}/export",
    response_class=StreamingResponse,
    responses=CSV_DOWNLOAD,
    openapi_extra={"requestBody": _TILE_EXPORT_BODY},
)
async def export_tile(dashboard_id: str, tile_id: str, request: Request,
                      principal: Principal = Depends(get_current_principal)):
    """Native browser form downloads avoid constructing an unbounded Blob."""
    from urllib.parse import parse_qs
    from pydantic import ValidationError
    from .streaming import response
    with dashboard_errors():
        try:
            if request.headers.get("content-type", "").startswith("application/x-www-form-urlencoded"):
                payload = parse_qs((await request.body()).decode())["payload"][0]
                body = TileRequest.model_validate_json(payload)
            else:
                body = TileRequest.model_validate(await request.json())
        except (ValidationError, ValueError, KeyError, IndexError) as error:
            raise ApiProblem(422, "invalid_export_request", "Supply the dashboard revision and optional selection.") from error
        dashboard, services, permissions, planning = await run_native(
            _dashboard, request, principal.user_id, dashboard_id, body, export=True)
        with report_planning(permissions):
            model, plan = await run_native(tile_plan, services, principal.user_id, dashboard,
                                          tile_id, selection=body.selection, fresh=True, planning=planning)
        return response(services, principal.user_id, model, [{"tileId": tile_id, "plan": plan}], export=True)


@router.post("/query/export", response_class=StreamingResponse, responses=CSV_DOWNLOAD)
async def export_report(body: ReportQuery, request: Request,
                        principal: Principal = Depends(get_current_principal)):
    from .streaming import response
    with api_errors():
        services = await run_native(owned_report_services, request, principal.user_id, body.model_id, export=True)
        model, plan = await run_native(report_plan, services, principal.user_id, body,
                                      fresh=True, bounded=False)
        return response(services, principal.user_id, model,
                        [{"tileId": "report", "plan": plan}], export=True)


@router.get("/dashboards/{dashboard_id}/context")
def dashboard_context(dashboard_id: str, request: Request,
                      principal: Principal = Depends(get_current_principal),
                      include_dashboard: Annotated[bool, Query(alias="includeDashboard")] = False) -> dict:
    """Optionally include the selected dashboard using this context's authorization and catalog."""
    from schemii.schemoo.service import load_model_with_profile, model_catalog, document
    with dashboard_errors():
        dashboard, services, permissions = prepare_dashboard(request, principal.user_id, dashboard_id)
        # Context is a read of the current model so Schemer can offer an explicit
        # dashboard update when its saved model revision is stale.
        model, profile = load_model_with_profile(services, principal.user_id, dashboard.model_id)
        catalog = model_catalog(services, principal.user_id, model, fresh=True,
                                require_readable=dashboard.has_named_measures)
        if permissions["edit"]:
            source = document(model)
            if is_file_id(profile.id):
                source["connectionName"] = profile.name
            permissions["export"] = services.report_access.supports_export
        else:
            source = model.model_dump(include={"id", "name", "database", "namespace", "revision"})
            source["bindingKey"] = viewer_binding_key(services.report_access, model, catalog)
            if include_dashboard:
                dashboard, scopes = project_viewer_dashboard(model, dashboard, catalog)
            else:
                scopes = viewer_scopes(model, dashboard, catalog)
            source["definition"] = {"scopes": [viewer_control(model, scope) for scope in scopes]}
        # Keep display hints outside the authored definition and the saved dashboard.
        controls = source.get("definition", {}).get("scopes", [])
        source["dateWindows"] = date_windows(model, controls, catalog)
        # Viewers use the projected tile fields and controls above. The live
        # author catalog can include unrelated readable tables and columns.
        context = {"model": source, "catalog": catalog.document if permissions["edit"] else {},
                   "permissions": permissions}
        if permissions["edit"]:
            context["maximumTiles"] = maximum_tiles(services)
        if include_dashboard:
            context["dashboard"] = dashboard
        return _deliver(services.report_access, context)


@router.post("/dashboards/{dashboard_id}/parameter-values")
async def dashboard_parameter_values(dashboard_id: str, body: ParameterValuesRequest, request: Request,
                                     principal: Principal = Depends(get_current_principal)):
    from schemii.schemoo.service import load_model, model_catalog, domain_query
    from .service import execute_prepared
    with dashboard_errors():
        dashboard, services, permissions = await run_native(
            prepare_dashboard, request, principal.user_id, dashboard_id)
        model = await run_native(load_model, services, principal.user_id, dashboard.model_id, body.expected_revision)
        scope = next((item for item in model.definition.scopes if item.id == body.scope_id), None)
        if scope is None or (scope.requirement == "optional" and scope.id not in dashboard.optional_filters):
            raise ApiProblem(403, "report_parameter_forbidden", "This filter is not available on the dashboard.")
        if not permissions["edit"] and model.revision != dashboard.model_revision:
            raise ApiProblem(409, "model_revision_conflict", "Ask the report owner to update this dashboard.")
        with parameter_lookup_errors(permissions):
            catalog = await run_native(model_catalog, services, principal.user_id, model, fresh=True,
                                       require_readable=dashboard.has_named_measures)
            if not permissions["edit"]:
                check_viewer_parameter(viewer_scopes(model, dashboard, catalog), body)
            plan = await run_native(domain_query, catalog, model, body)
            result = await execute_prepared(services, principal.user_id, model, plan, 100, request)
        if permissions["edit"]:
            return result
        return {key: result[key] for key in ("rows", "limitReached", "rowLimit", "elapsedMs")}
