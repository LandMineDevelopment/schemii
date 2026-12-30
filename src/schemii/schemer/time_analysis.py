"""Calendar comparisons over the complete filtered aggregate, before paging."""

from datetime import date
from typing import Any

from sqlglot import exp

from schemii.common.api.errors import ApiProblem
from schemii.common.backends.adapter import AnalyticsDialect
from schemii.schemer.dashboard_models import DashboardTile, TimeAnalysis
from schemii.schemoo.calculations import NUMERIC_FAMILIES, ResolvedMeasure
from schemii.schemoo.catalog import ModelCatalog
from schemii.schemoo.models import ModelDefinition
from schemii.schemoo.query import GeneratedQuery, bind


def source_type(
    catalog: ModelCatalog,
    definition: ModelDefinition,
    table: str,
    column: str,
    aggregate: str = "none",
) -> tuple[str, str]:
    """Return the semantic family and native declaration for a projected field."""
    if aggregate in {
        "count",
        "count_distinct",
        "sum",
        "avg",
        "add",
        "subtract",
        "multiply",
        "divide",
    }:
        return "numeric", "numeric"
    if aggregate == "list":
        return "text", "text"
    node = next(node for node in definition.nodes if node.id == table)
    if node.derivation:
        output = next(
            (item for item in node.derivation.outputs if item.id == column), None
        )
        if output:
            return source_type(
                catalog,
                definition,
                output.nodeId or node.derivation.source,
                output.column,
                output.operation,
            )
        return source_type(catalog, definition, node.derivation.source, column)
    details = catalog.columns[node.table][column]
    family = "numeric" if details.family in NUMERIC_FAMILIES else details.family
    return family, details.data_type


def _invalid_time(message: str) -> ApiProblem:
    return ApiProblem(422, "invalid_time_analysis", message)


def time_source(
    tile: DashboardTile,
    catalog: ModelCatalog,
    definition: ModelDefinition,
    named: ResolvedMeasure | None = None,
) -> str | None:
    analysis = tile.time_analysis
    if not analysis:
        return None
    family, kind = source_type(catalog, definition, analysis.table, analysis.column)
    if family not in {"date", "timestamp"}:
        raise _invalid_time("Time analysis requires a date or timestamp dimension.")
    if tile.measure:
        # The planner has proved the pinned fact, live input type, permitted
        # dimensions and non-multiplying paths against this readable catalog.
        if not named or named.calculations:
            raise _invalid_time(
                "Choose a saved base measure. Calculations cannot be grouped by calendar period."
            )
        fact = named.fact
        if (
            fact["aggregate"] not in {"count", "count_distinct"}
            and fact["input"]["family"] not in NUMERIC_FAMILIES
        ):
            raise _invalid_time(
                "Calendar grouping requires a saved measure with a numeric result."
            )
        time = fact.get("timeField")
        if time and (time["table"], time["column"]) != (
            analysis.table,
            analysis.column,
        ):
            raise _invalid_time("Choose the time field designated by this measure.")
        if analysis.running_total and fact["additivity"] != "additive":
            raise _invalid_time(
                "Running totals require a sum or count marked additive."
            )
    elif analysis.comparison != "none" or analysis.running_total:
        for field in tile.measures:
            family, _ = source_type(catalog, definition, field.table, field.column)
            if (
                field.aggregate not in {"count", "count_distinct"}
                and family != "numeric"
            ):
                raise _invalid_time(
                    "Comparisons and running totals require numeric measures."
                )
    return kind


def validate_time_analysis(
    tile: DashboardTile,
    catalog: ModelCatalog,
    definition: ModelDefinition,
    named: ResolvedMeasure | None = None,
) -> None:
    """Reject unsupported calendar settings when saving, before a user runs the tile."""
    kind = time_source(tile, catalog, definition, named)
    if kind is not None and tile.time_analysis is not None:
        analysis = tile.time_analysis
        bucket_expression(
            catalog.dialect, exp.column(analysis.column, quoted=True), analysis, kind
        )


def bucket_expression(
    dialect: AnalyticsDialect,
    expression: exp.Expression,
    analysis: TimeAnalysis,
    kind: str,
) -> exp.Expression:
    try:
        return dialect.bucket_time(
            expression,
            analysis.granularity,
            analysis.timezone,
            kind,
            week_start=analysis.week_start,
        )
    except ValueError as error:
        raise _invalid_time(str(error)) from error


def bucket_value(
    plan: GeneratedQuery, analysis: TimeAnalysis, value: object
) -> exp.Expression:
    """Only bucket starts can come from the chart. The aggregate excludes NULL dates."""
    try:
        if not isinstance(value, str):
            raise ValueError
        day = date.fromisoformat(value)
        if (
            day.isoformat() != value
            or (
                analysis.granularity == "week"
                and day.weekday() != (6 if analysis.week_start == "sunday" else 0)
            )
            or (analysis.granularity in ("month", "year") and day.day != 1)
            or (analysis.granularity == "year" and day.month != 1)
        ):
            raise ValueError
    except ValueError:
        raise ApiProblem(
            422, "invalid_tile_drill", "Select a valid calendar bucket date."
        ) from None
    return exp.Cast(this=bind(plan.parameters, value), to=exp.DataType.build("date"))


def compile_time_analysis(tile: DashboardTile, plan: GeneratedQuery, kind: str) -> None:
    analysis = tile.time_analysis
    if analysis is None:
        raise _invalid_time("Choose a time field for this analysis.")
    time_index = next(
        i
        for i, field in enumerate(tile.dimensions)
        if (field.table, field.column) == (analysis.table, analysis.column)
    )
    statement = plan.select
    outputs = statement.expressions
    labels = [output.alias_or_name for output in outputs]
    source = outputs[time_index].this.copy()
    bucket = bucket_expression(plan.dialect, source, analysis, kind)
    outputs[time_index].set("this", bucket)
    group = statement.args.get("group")
    if group:
        group.set(
            "expressions",
            [bucket.copy() if item == source else item for item in group.expressions],
        )
    statement.where(exp.not_(source.is_(exp.Null())), copy=False)
    aliases = [f"field_{i}" for i in range(len(outputs))]
    for output, alias in zip(outputs, aliases):
        output.set("alias", exp.to_identifier(alias, quoted=True))

    def column(index: int, table: str = "current") -> exp.Column:
        return exp.column(aliases[index], table=table, quoted=True)

    partitions = [i for i in range(len(tile.dimensions)) if i != time_index]
    projection: list[exp.Expression] = [column(i) for i in range(len(outputs))]
    result = (
        exp.Select()
        .from_(exp.table_("buckets", alias="current"))
        .with_("buckets", as_=statement, copy=False)
    )
    if analysis.comparison != "none":
        previous = plan.dialect.previous_period(
            column(time_index),
            analysis.granularity,
            prior_year=analysis.comparison == "prior_year",
            week_start=analysis.week_start,
        )
        conditions: list[exp.Expression] = [column(time_index, "previous").eq(previous)]
        conditions.extend(
            exp.NullSafeEQ(this=column(i, "previous"), expression=column(i))
            for i in partitions
        )
        result.join(
            exp.table_("buckets", alias="previous"),
            on=exp.and_(*conditions),
            join_type="LEFT",
            copy=False,
        )
    metadata: list[dict[str, Any]] = []
    numeric = plan.dialect.exact_numeric
    for i in range(tile.measure_count):
        index = len(tile.dimensions) + i
        calculations: list[tuple[str, str, exp.Expression]] = []
        if analysis.comparison != "none":
            prior = column(index, "previous")
            # Promote both inputs before subtraction to avoid integer overflow.
            difference = exp.Sub(this=numeric(column(index)), expression=numeric(prior))
            change = exp.Div(
                this=exp.Mul(
                    this=exp.Literal.number("100.0"),
                    expression=exp.Paren(this=difference.copy()),
                ),
                expression=exp.Nullif(
                    this=numeric(prior), expression=exp.Literal.number(0)
                ),
                typed=True,
            )
            title = (
                "Previous period"
                if analysis.comparison == "previous_period"
                else "Prior year"
            )
            calculations.extend(
                [
                    ("comparison", title, prior),
                    ("change", "Change", difference),
                    ("percent_change", "Change (%)", change),
                ]
            )
        if analysis.running_total:
            total = exp.Window(
                this=exp.Sum(this=numeric(column(index))),
                partition_by=[column(j) for j in partitions],
                order=exp.Order(
                    expressions=[
                        exp.Ordered(this=column(time_index), nulls_first=False)
                    ]
                ),
                spec=exp.WindowSpec(
                    kind="ROWS",
                    start="UNBOUNDED",
                    start_side="PRECEDING",
                    end="CURRENT ROW",
                ),
            )
            calculations.append(("running_total", "Running total", total))
        for suffix, title, expression in calculations:
            metadata.append(
                {"outputIndex": len(projection), "measureIndex": i, "kind": suffix}
            )
            projection.append(expression)
            labels.append(f"{labels[index]} · {title}")
    result.set(
        "expressions",
        [value.as_(label, quoted=True) for value, label in zip(projection, labels)],
    )
    plan.select = result
    if plan.named_measure:
        plan.metadata["grain"] = f"Grouped by calendar {analysis.granularity}" + (
            " and the other displayed dimensions" if partitions else ""
        )
    plan.metadata.update(
        timeAnalysis=analysis.model_dump(mode="json", by_alias=True),
        computedOutputs=metadata,
        timeDimensionIndex=time_index,
    )
    plan.metadata["warnings"].append(
        "Time analysis omits missing periods and null dates; missing comparison values and zero-baseline percentages are NULL. Partial filtered periods are compared as-is, without prorating. Running totals sum period measures within each other-dimension group over the complete filtered query. Dates and timezone-free timestamps use their calendar values; zoned timestamps use the selected timezone."
    )
