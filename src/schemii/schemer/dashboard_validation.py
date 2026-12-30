"""Shared constraints for publishing a dashboard and reviewing model changes."""

from typing import NoReturn

from schemii.common.api.errors import ApiProblem
from schemii.schemoo.models import (
    ModelDefinition,
    ModelScope,
    ScopeAlternative,
    ScopeSelection,
)

from .dashboard_models import DashboardTile
from .pivot_plan import render_pivot
from .tile_measures import measure_fields
from .time_analysis import source_type


def maximum_tiles(services) -> int:
    """One dashboard batch must fit within one retained execution."""
    return min(20, services.admin_config.console.maximum_statements_per_run)


def dashboard_scope(scope, optional_filters):
    if scope.requirement == "optional":
        return scope.id in optional_filters
    return scope.kind == "required"


def tile_scope(scope):
    return (
        scope is not None
        and scope.kind == "conditional"
        and scope.requirement == "required"
    )


def selected_option(
    scope: ModelScope, selection: ScopeSelection
) -> ScopeAlternative | None:
    return next(
        (
            item
            for item in scope.alternatives
            if selection.alternativeId in (None, item.id)
        ),
        None,
    )


def tile_selections(
    definition: ModelDefinition,
    optional_filters: list[str],
    selections: dict[str, ScopeSelection],
    tile: DashboardTile,
) -> dict[str, ScopeSelection]:
    """Do not let an obsolete control disappear when lowering a saved tile."""
    scopes = {scope.id: scope for scope in definition.scopes}

    def invalid() -> NoReturn:
        raise ApiProblem(
            422,
            "invalid_dashboard_filter",
            "A dashboard filter no longer matches this model. Review the filters and try again.",
        )

    if any(
        key not in scopes or scopes[key].requirement != "optional"
        for key in optional_filters
    ):
        invalid()
    for key, choice in selections.items():
        scope = scopes.get(key)
        if not scope or not dashboard_scope(scope, optional_filters):
            invalid()
        if choice.active and key not in optional_filters:
            invalid()
    if any(not tile_scope(scopes.get(key)) for key in tile.selections):
        invalid()
    # Fixed tile rules have no mechanism to receive dashboard inputs.
    if any(
        condition.parameterId is not None
        for group in tile.report_filters
        for condition in group.conditions
    ):
        invalid()
    merged = selections | tile.selections
    for key, choice in merged.items():
        scope = scopes[key]
        # The editor remembers values when switching between existing options.
        if choice.values.keys() - {
            item.id for option in scope.alternatives for item in option.inputs
        }:
            invalid()
        # An absent conditional branch may never reach parameter resolution.
        # Reject impossible mappings without requiring it to participate.
        option = selected_option(scope, choice)
        if option is None:
            invalid()
        inputs = {item.id for item in option.inputs}
        for condition in option.conditions:
            if condition.parameterId is not None and (
                condition.parameterId not in inputs
                or condition.operator in {"is_null", "not_null"}
            ):
                invalid()
    return merged


def validate_output(planner, tile, explore, definition):
    """Compile a grouped output and its contributor fields at the same grain."""
    from .tile_queries import plan_drill_fields, plan_tile_output

    original = plan_tile_output(planner, tile, explore, bounded=True)
    if tile.kind == "pivot":
        render_pivot(original)
    measures = measure_fields(original, tile, planner.catalog, definition)
    if tile.kind != "detail" and tile.detail_fields:
        plan_drill_fields(planner, explore, original, tile.drill_sources(measures))
    return original


def validate_inline_measure(catalog, definition, kind, field):
    def numeric():
        return (
            source_type(catalog, definition, field.table, field.column)[0] == "numeric"
        )

    if (
        kind in {"bar", "line", "donut"}
        and field.aggregate not in {"count", "count_distinct"}
        and not numeric()
    ):
        raise ValueError("Charts require numeric measures")
    if field.aggregate in {"sum", "avg"} and not numeric():
        raise ValueError("SUM and AVG measures require numeric fields")
    if field.aggregate == "none":
        node = next((n for n in definition.nodes if n.id == field.table), None)
        if (
            not node
            or not node.derivation
            or node.derivation.kind != "aggregate"
            or not any(output.id == field.column for output in node.derivation.outputs)
        ):
            raise ValueError(
                "Raw measures require an aggregation; only model aggregate outputs may use none"
            )
