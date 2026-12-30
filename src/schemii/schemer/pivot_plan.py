"""Aggregate each pivot grain against the same authorized, filtered facts."""

from sqlglot import exp

from schemii.common.api.errors import ApiProblem
from schemii.common.backends.files import SnapshotReadError
from schemii.schemoo.query import GeneratedQuery, QueryPlan, aggregate

from .pivot import (
    MAX_CELLS,
    MAX_COLUMNS,
    MAX_ROWS,
    PIVOT_COLUMNS,
    PIVOT_MEASURE_GUIDANCE,
    PivotOptions,
)

_PIVOT_MEASURES = {
    ("sum", "additive"),
    ("count", "additive"),
    ("avg", "non_additive"),
    ("count_distinct", "non_additive"),
}


def _group(keys: tuple[str, ...], operation: str, enabled: bool = True) -> exp.Select:
    columns = [exp.column(key) for key in keys]
    query = exp.select(*columns).from_(exp.table_("facts"))
    if enabled:
        query.select(aggregate(exp.column("v"), operation).as_("metric"), copy=False)
    if keys:
        query.select(exp.Literal.number(1).as_("present"), copy=False)
        query.group_by(*columns, copy=False)
    return query


def _count(relation: str, name: str) -> exp.Subquery:
    # An explicit presence column counts NULL groups without requiring a
    # table-only read of a derived relation under column-level authorization.
    count = exp.Count(this=exp.column("present")).as_(name)
    return exp.select(count).from_(exp.table_(relation)).subquery(name + "_count")


def _occupied(options: PivotOptions) -> exp.Select:
    # Use the axis groups' canonical keys, even where a collation considers
    # different spellings equal. NULL joins only to the genuine NULL group.
    query = exp.select(
        exp.column("r", table="row_groups"),
        exp.column("c", table="col_groups"),
        exp.column("metric", table="cells").as_("v"),
        exp.column("present", table="cells"),
    ).from_(exp.table_("cells"))
    for relation, key, enabled in (
        ("row_groups", "r", options.row_totals),
        ("col_groups", "c", options.column_totals),
    ):
        match = exp.NullSafeEQ(
            this=exp.column(key, table="cells"),
            expression=exp.column(key, table=relation),
        )
        query.join(exp.table_(relation), on=match, join_type="INNER", copy=False)
        if enabled:
            query.select(
                exp.column("metric", table=relation).as_(key + "t"), copy=False
            )
    if options.grand_total:
        query.join(exp.table_("overall"), join_type="CROSS", copy=False)
        query.select(exp.column("metric", table="overall").as_("gt"), copy=False)
    return query


def _null_flag(value: exp.Expression) -> exp.Expression:
    condition = exp.Is(this=value.copy(), expression=exp.Null())
    one = exp.Case(ifs=[exp.If(this=condition, true=exp.Literal.number(1))])
    return exp.Coalesce(this=one, expressions=[exp.Literal.number(0)])


def _matrix(facts: exp.Select, operation: str, options: PivotOptions) -> exp.Select:
    values: list[exp.Expression] = [exp.column(key) for key in ("r", "c", "v")]
    for key, enabled in (
        ("rt", options.row_totals),
        ("ct", options.column_totals),
        ("gt", options.grand_total),
    ):
        values.append(exp.column(key) if enabled else exp.Null())
    flags = [
        exp.Literal.number(0) if isinstance(value, exp.Null) else _null_flag(value)
        for value in values
    ]
    rows, columns, occupied = (exp.column(key) for key in ("nr", "nc", "n"))
    present = exp.column("present")
    projection = [
        *values,
        rows,
        columns,
        exp.Coalesce(this=present, expressions=[exp.Literal.number(0)]),
        *flags,
        _null_flag(present),
        occupied,
    ]
    query = exp.select(
        *(
            expression.as_(name, quoted=True)
            for expression, name in zip(projection, PIVOT_COLUMNS, strict=True)
        )
    )
    query.with_("facts", as_=facts, copy=False)
    query.with_("cells", as_=_group(("r", "c"), operation), copy=False)
    query.with_(
        "row_groups", as_=_group(("r",), operation, options.row_totals), copy=False
    )
    query.with_(
        "col_groups", as_=_group(("c",), operation, options.column_totals), copy=False
    )
    if options.grand_total:
        query.with_("overall", as_=_group((), operation), copy=False)

    # Anchor on a single row of complete counts. An oversized shape gets
    # exactly one refusal record and no data. Empty input gets no records.
    query.from_(_count("row_groups", "nr"), copy=False)
    query.join(_count("col_groups", "nc"), join_type="CROSS", copy=False)
    query.join(_count("cells", "n"), join_type="CROSS", copy=False)
    axes_fit = exp.and_(rows <= MAX_ROWS, columns <= MAX_COLUMNS)
    area = exp.Case(ifs=[exp.If(this=axes_fit, true=rows * columns)])
    query.join(
        _occupied(options).subquery("data"),
        on=area <= MAX_CELLS,
        join_type="LEFT",
        copy=False,
    )
    query.where(occupied > 0, copy=False)
    query.order_by(
        *(exp.Ordered(this=exp.column(key), nulls_first=False) for key in ("r", "c")),
        copy=False,
    )
    return query


def _label(output: exp.Expression) -> str:
    return "".join(c if c.isprintable() else " " for c in output.alias).strip()


def plan_pivot(planner, tile, explore, *, bounded: bool) -> GeneratedQuery:
    if (
        not tile.pivot
        or not tile.measure
        or not explore.measure
        or tile.measure.id != explore.measure.id
        or explore.fields != tile.dimensions
        or len(explore.fields) != 2
    ):
        raise ApiProblem(
            422, "invalid_pivot", "Choose the saved measure and both pivot dimensions."
        )
    plan = planner.plan(explore, bounded=False)
    named = plan.named_measure
    if (
        not named
        or named.calculations
        or (named.fact["aggregate"], named.fact["additivity"]) not in _PIVOT_MEASURES
    ):
        raise ApiProblem(422, "invalid_pivot_measure", PIVOT_MEASURE_GUIDANCE)

    # The named-measure compiler has proved this grain and prevented fanout.
    # Keep its aliases, joins, EXISTS filters, placeholders and scope evidence.
    facts = plan.select
    row, column, measure = facts.expressions
    operand = measure.this.this
    if isinstance(operand, exp.Distinct):
        # DISTINCT belongs to each COUNT, never to the shared fact projection.
        (operand,) = operand.expressions
    facts.set("group", None)
    facts.set(
        "expressions",
        [
            row.this.as_("r"),
            column.this.as_("c"),
            operand.as_("v"),
        ],
    )
    plan.select = _matrix(facts, named.fact["aggregate"], tile.pivot)
    if bounded:
        plan.select.limit(exp.Literal.number(tile.limit), copy=False)
    plan.metadata.update(
        grain="One occupied cell per row and column pair",
        outputLabels=list(PIVOT_COLUMNS),
        rowLimit=tile.limit,
        pivot={
            **tile.pivot.model_dump(by_alias=True),
            "maxRows": MAX_ROWS,
            "maxColumns": MAX_COLUMNS,
            "maxCells": MAX_CELLS,
            "rowLabel": _label(row),
            "columnLabel": _label(column),
            "measureLabel": _label(measure) or "Measure",
        },
    )
    return plan


def render_pivot(plan: GeneratedQuery) -> QueryPlan:
    """Apply the portable statement budget on publication and on every run."""
    message = "Simplify the pivot filters or relationships to fit 8192 SQL bytes and 64 parameters."
    if len(plan.parameters) > 64:
        raise ApiProblem(422, "invalid_pivot", message)
    try:
        rendered = plan.render()
    except SnapshotReadError as error:
        raise ApiProblem(422, "invalid_pivot", message) from error
    if len(rendered.statement.sql.encode()) > 8192:
        raise ApiProblem(422, "invalid_pivot", message)
    return rendered
