"""Shared constraints for publishing a dashboard and reviewing model changes."""

from .tile_measures import measure_fields
from .tile_queries import plan_drill_fields, plan_tile_output
from .time_analysis import source_type


def dashboard_scope(scope, optional_filters):
    return (
        scope.kind == "required"
        and scope.requirement == "required"
        or scope.id in optional_filters
    )


def tile_scope(scope):
    return (
        scope is not None
        and scope.kind == "conditional"
        and scope.requirement == "required"
    )


def validate_output(planner, tile, explore, definition):
    """Compile a grouped output and its contributor fields at the same grain."""
    original = plan_tile_output(planner, tile, explore, bounded=True)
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
