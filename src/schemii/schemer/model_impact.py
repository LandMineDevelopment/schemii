"""One owner-bound review of references to a saved or proposed model revision."""

from schemii.common.api.errors import ApiProblem
from schemii.common.connections.operations import TargetBinding, TargetOperation
from schemii.common.connections.policy import ConnectionTargetForbiddenError
from schemii.common.connections.store import ConnectionNotFoundError
from schemii.schemoo.preview_impact import (
    MAX_ISSUES,
    BindingReview,
    ImpactAnalysis,
    pointer,
)
from schemii.schemoo.service import load_model, model_catalog
from schemii.schemoo.store import ModelConflictError, check_documents

from .dashboard_store import DashboardNotFoundError
from .dashboard_validation import (
    dashboard_scope,
    maximum_tiles,
    tile_scope,
    validate_inline_measure,
    validate_output,
)
from .impact_models import (
    MAX_DASHBOARDS,
    MAX_PREVIEWS,
    MAX_TILES,
    DashboardImpact,
    ImpactRequest,
    ModelImpact,
    TileImpact,
)
from .service import check_delivery
from .tile_measures import validation_selections
from .tile_queries import tile_report_query
from .time_analysis import validate_time_analysis
from .viewer import dashboard_prompts


def _tile(analysis, dashboard, tile, prompts, shared):
    review = BindingReview(analysis)
    for key, selection in tile.selections.items():
        if not tile_scope(analysis.scopes.get(key)):
            review.add(
                "invalid_override",
                "/selections/" + pointer(key),
                "Only required source-conditional filters can be set on a tile.",
            )
        else:
            review.selection(key, selection)

    # Missing prompts are valid while authoring. Use the same validation-only
    # typed operands as publication, never defaults inferred from query data.
    selections = {}
    if prompts is not None and review.can_plan:
        selections = validation_selections(prompts, dashboard, tile)
    explore = tile_report_query(dashboard, tile, selections).explore
    fields = {
        "dimensions": tile.dimensions,
        "measures": tile.measures,
        "detailFields": tile.detail_fields,
    }
    query = review.query(explore, fields)
    if tile.kind == "kpi" and tile.measures and tile.measures[0].aggregate == "none":
        review.add(
            "invalid_kpi", "/measures/0", "Choose a scalar aggregation for this KPI."
        )
    if review.can_plan and prompts is not None:
        try:
            original = validate_output(analysis.planner, tile, query, analysis.definition)
        except ApiProblem as error:
            if error.code == "invalid_tile_drill":
                review.add(
                    "invalid_drill", "/detailFields", "Choose compatible drill fields."
                )
            elif error.code == "invalid_pivot_measure":
                review.add(
                    "invalid_pivot_measure",
                    "/measure",
                    "Choose an additive saved sum or count for this pivot.",
                )
            elif error.code == "invalid_kpi":
                review.add(
                    "invalid_kpi",
                    "/measures",
                    "Choose a scalar aggregation for this KPI.",
                )
            else:
                scope = analysis.scopes.get((error.details or {}).get("scopeId"))
                if error.status_code != 422 or not scope or tile_scope(scope):
                    review.plan_error(error)
                elif scope.requirement == "optional" and scope.id not in dashboard.optional_filters:
                    shared.add(
                        "offer_filter",
                        "/optionalFilters",
                        f"Offer “{scope.label or scope.id}” as a dashboard filter or set a model default.",
                    )
                else:
                    shared.plan_error(error)
        else:
            for key in original.metadata["activeScopes"]:
                if key not in tile.selections and not dashboard_scope(
                    analysis.scopes[key], dashboard.optional_filters
                ):
                    review.scope_change(key, "/selections/" + pointer(key))
            catalog = analysis.planner.catalog
            try:
                validate_time_analysis(
                    tile, catalog, analysis.definition, original.named_measure
                )
            except ApiProblem:
                review.add(
                    "invalid_time_analysis",
                    "/timeAnalysis",
                    "Review the time field and calendar settings.",
                )
            for i, field in enumerate(tile.measures):
                try:
                    validate_inline_measure(
                        catalog, analysis.definition, tile.kind, field
                    )
                except ValueError:
                    review.add(
                        "invalid_measure",
                        f"/measures/{i}",
                        "Choose a compatible aggregation and field.",
                    )
            review.confirm_pin(tile.measure, "/measure")
    return TileImpact(id=tile.id, title=tile.title, issues=review.issues)


def _partial(item):
    # A repair can stop compilation before later bindings have been checked.
    return len(item.issues) > MAX_ISSUES or any(i.kind == "repair" for i in item.issues)


def _dashboard(analysis, dashboard, maximum):
    review = BindingReview(analysis)
    if dashboard.model_revision != analysis.revision:
        review.add(
            "model_revision",
            "/modelRevision",
            "Update the dashboard to this model revision.",
            "repin",
        )
    offered = set()
    for i, key in enumerate(dashboard.optional_filters):
        scope = analysis.scopes.get(key)
        path = f"/optionalFilters/{i}"
        if scope is None or scope.requirement != "optional":
            review.add(
                "invalid_optional_filter",
                path,
                "Remove this filter from the exposed optional filters.",
            )
            continue
        offered.add(key)
        if key not in dashboard.selections:
            review.scope_change(key, path)
    for key, selection in dashboard.selections.items():
        scope = analysis.scopes.get(key)
        if scope and not dashboard_scope(scope, offered):
            review.add(
                "invalid_dashboard_selection",
                "/selections/" + pointer(key),
                "Move this filter to a tile or clear the dashboard selection.",
            )
        else:
            if scope and selection.active and key not in offered:
                review.add(
                    "invalid_activation",
                    "/selections/" + pointer(key) + "/active",
                    "Clear optional activation for this required filter.",
                )
            review.selection(key, selection)
    review.required_changes("/selections", dashboard.selections)
    controls_valid = review.can_plan
    if len(dashboard.tiles) > maximum:
        review.add(
            "tile_limit",
            "/tiles",
            f"Reduce this dashboard to {maximum} tiles or fewer.",
        )
    prompts = (
        dashboard_prompts(analysis.definition, dashboard, analysis.planner.catalog)
        if controls_valid
        else None
    )
    tiles = [_tile(analysis, dashboard, tile, prompts, review) for tile in dashboard.tiles]
    result = DashboardImpact(
        id=dashboard.id,
        name=dashboard.name,
        revision=dashboard.revision,
        model_revision=dashboard.model_revision,
        issues=review.issues,
        tiles=tiles,
    )
    return result, _partial(result) or any(map(_partial, tiles))


def _reports(services, owner, model, analysis, dashboard_id):
    if dashboard_id is None:
        owned = services.dashboards.for_model(owner, model.id, MAX_DASHBOARDS + 1)
    else:
        selected = services.dashboards.get(owner, dashboard_id)
        if selected.model_id != model.id:
            raise DashboardNotFoundError("Dashboard was not found")
        owned = [selected]

    reports = []
    remaining = MAX_TILES
    partial = len(owned) > MAX_DASHBOARDS or analysis.blocked
    maximum = maximum_tiles(services)
    for dashboard in owned[:MAX_DASHBOARDS]:
        if len(dashboard.tiles) > remaining:
            partial = True
            break
        remaining -= len(dashboard.tiles)
        result, incomplete = _dashboard(analysis, dashboard, maximum)
        partial |= incomplete
        reports.append(result)
    return reports, "partial" if partial else "complete"


def _previews(services, connections, owner, model, analysis):
    # Schemer authors do not automatically have access to saved Explore inputs.
    # Share the readable projection only for the exact same authorized profile.
    access = connections.for_product("schemoo")
    try:
        binding, permissions = access.check_permissions(
            owner,
            model.connection_id,
            TargetOperation.MODEL_READ,
            also=(TargetOperation.INSPECT_READABLE,),
        )
    except (ConnectionNotFoundError, ConnectionTargetForbiddenError):
        return [], "unavailable"
    if binding.reference != TargetBinding(
        owner, "schemoo", services.report_access.binding.identity
    ):
        return [], "unavailable"
    saved = services.models.list_previews(owner, model.id, limit=MAX_PREVIEWS + 1)
    previews = [analysis.preview(item) for item in saved[:MAX_PREVIEWS]]
    partial = (
        analysis.blocked
        or len(saved) > MAX_PREVIEWS
        or any(map(_partial, previews))
    )
    access.check_operation(
        owner,
        model.connection_id,
        TargetOperation.MODEL_READ,
        also=(TargetOperation.INSPECT_READABLE,),
        expected=binding,
        expected_permissions=permissions,
    )
    return previews, "partial" if partial else "complete"


def review_model(
    services, connections, owner: str, model_id: str, body: ImpactRequest
) -> ModelImpact:
    model = load_model(services, owner, model_id, body.expected_revision)
    if body.definition is not None:
        check_documents(
            {"definition": body.definition.model_dump(mode="json")},
            services.admin_config.resources.maximum_model_document_bytes,
        )
    catalog = model_catalog(services, owner, model, fresh=True, require_readable=True)
    if not catalog.readable or catalog.assistant:
        raise ApiProblem(
            403,
            "report_source_forbidden",
            "This source is unavailable for impact review.",
        )
    analysis = ImpactAnalysis(model, catalog, body.definition)
    dashboards, dashboard_coverage = _reports(
        services, owner, model, analysis, body.dashboard_id
    )
    if body.dashboard_id is None:
        previews, preview_coverage = _previews(
            services, connections, owner, model, analysis
        )
    else:
        previews, preview_coverage = [], "unavailable"
    current = services.models.get(owner, model_id)
    if current.revision != model.revision:
        raise ModelConflictError(current.revision)
    check_delivery(
        services.report_access, owner, model, catalog.document["fingerprint"]
    )
    return ModelImpact(
        model_id=model.id,
        model_revision=model.revision,
        target_revision=analysis.revision,
        dashboard_coverage=dashboard_coverage,
        preview_coverage=preview_coverage,
        dashboards=dashboards,
        previews=previews,
    )
