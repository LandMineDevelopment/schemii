"""Aggregate each pivot grain against the same authorized, filtered facts."""

from sqlglot import exp

from schemii.common.api.errors import ApiProblem
from schemii.common.backends.files import SnapshotReadError
from schemii.schemoo.query import GeneratedQuery, QueryPlan, aggregate

from .pivot import (
    MAX_CELLS,
    MAX_COLUMNS,
    MAX_ROWS,
    NESTED_PIVOT_COLUMNS,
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


def _join_group(data: exp.Select, relation: str, keys: tuple[str, ...]) -> None:
    if not keys:
        data.join(exp.table_(relation), join_type="CROSS", copy=False)
        return
    matches = [
        exp.NullSafeEQ(
            this=exp.column(key, table="cells"),
            expression=exp.column(key, table=relation),
        )
        for key in keys
    ]
    data.join(
        exp.table_(relation), on=exp.and_(*matches), join_type="INNER", copy=False
    )


def _occupied(
    query: exp.Select,
    operation: str,
    options: PivotOptions,
    rows: tuple[str, ...],
    columns: tuple[str, ...],
) -> exp.Select:
    # Each axis supplies canonical labels even if its collation equates
    # different spellings. A parent must be consistent across all its children.
    axes = {"r": "rt", "c": "ct"}
    if len(rows) == 2:
        axes.update(r="rst", r2="rt")
    if len(columns) == 2:
        axes.update(c="cst", c2="ct")
    data = exp.select(
        *(exp.column(key, table=relation) for key, relation in axes.items()),
        exp.column("metric", table="cells").as_("v"),
        exp.column("present", table="cells"),
    ).from_(exp.table_("cells"))

    # All enabled grains read the same complete facts. Axis relations also
    # supply keys and leaf counts when their aggregate is switched off.
    query.with_("cells", as_=_group(rows + columns, operation), copy=False)
    for relation, keys, enabled in (
        ("rt", rows, options.row_totals),
        ("ct", columns, options.column_totals),
        ("gt", (), options.grand_total),
        ("rs", rows[:1] + columns, options.row_subtotals),
        ("cs", rows + columns[:1], options.column_subtotals),
        ("gs", ("r", "c"), options.row_subtotals and options.column_subtotals),
        ("rst", rows[:1], options.row_subtotals and options.row_totals),
        ("cst", columns[:1], options.column_subtotals and options.column_totals),
    ):
        if not enabled and relation not in axes.values():
            continue
        query.with_(relation, as_=_group(keys, operation, enabled), copy=False)
        _join_group(data, relation, keys)
        if enabled:
            data.select(exp.column("metric", table=relation).as_(relation), copy=False)
    return data


def _null_flag(value: exp.Expression) -> exp.Expression:
    condition = exp.Is(this=value.copy(), expression=exp.Null())
    one = exp.Case(ifs=[exp.If(this=condition, true=exp.Literal.number(1))])
    return exp.Coalesce(this=one, expressions=[exp.Literal.number(0)])


def _matrix(
    facts: exp.Select,
    operation: str,
    options: PivotOptions,
    row_keys: tuple[str, ...],
    column_keys: tuple[str, ...],
) -> exp.Select:
    query = exp.select().with_("facts", as_=facts, copy=False)
    data = _occupied(query, operation, options, row_keys, column_keys)
    available = set(data.named_selects)

    def fields(*names: str) -> list[exp.Expression]:
        return [exp.column(name) if name in available else exp.Null() for name in names]

    def flags(values: list[exp.Expression]) -> list[exp.Expression]:
        return [
            exp.Literal.number(0) if isinstance(value, exp.Null) else _null_flag(value)
            for value in values
        ]

    rows, columns, occupied = (exp.column(key) for key in ("nr", "nc", "n"))
    present = exp.column("present")
    values = fields("r", "c", "v", "rt", "ct", "gt")
    projection = [
        *values,
        rows,
        columns,
        exp.Coalesce(this=present, expressions=[exp.Literal.number(0)]),
        *flags(values),
        _null_flag(present),
        occupied,
    ]
    labels: tuple[str, ...] = PIVOT_COLUMNS
    if options.nested:
        extra = fields("r2", "c2", "rs", "cs", "gs", "rst", "cst")
        projection.extend([*extra, *flags(extra)])
        labels = NESTED_PIVOT_COLUMNS
    query.select(
        *(
            expression.as_(name, quoted=True)
            for expression, name in zip(projection, labels, strict=True)
        ),
        copy=False,
    )

    # Anchor on a single row of complete counts. An oversized shape gets
    # exactly one refusal record and no data. Empty input gets no records.
    query.from_(_count("rt", "nr"), copy=False)
    query.join(_count("ct", "nc"), join_type="CROSS", copy=False)
    query.join(_count("cells", "n"), join_type="CROSS", copy=False)
    axes_fit = exp.and_(rows <= MAX_ROWS, columns <= MAX_COLUMNS)
    area = exp.Case(ifs=[exp.If(this=axes_fit, true=rows * columns)])
    query.join(
        data.subquery("data"),
        on=area <= MAX_CELLS,
        join_type="LEFT",
        copy=False,
    )
    query.where(occupied > 0, copy=False)
    query.order_by(
        *(
            exp.Ordered(this=exp.column(key), nulls_first=False)
            for key in row_keys + column_keys
        ),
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
        or len(explore.fields) != tile.pivot.row_levels + tile.pivot.column_levels
    ):
        raise ApiProblem(
            422, "invalid_pivot", "Choose the saved measure and all pivot dimensions."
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
    options = tile.pivot
    row_keys = ("r", "r2")[: options.row_levels]
    column_keys = ("c", "c2")[: options.column_levels]
    *dimensions, measure = facts.expressions
    axes = dict(zip(row_keys + column_keys, dimensions, strict=True))
    operand = measure.this.this
    if isinstance(operand, exp.Distinct):
        # DISTINCT belongs to each COUNT, never to the shared fact projection.
        (operand,) = operand.expressions
    facts.set("group", None)
    facts.set(
        "expressions",
        [
            *(output.this.as_(key) for key, output in axes.items()),
            operand.as_("v"),
        ],
    )
    plan.select = _matrix(
        facts, named.fact["aggregate"], options, row_keys, column_keys
    )
    if bounded:
        plan.select.limit(exp.Literal.number(tile.limit), copy=False)
    # The measure stays third on the wire even with four source dimensions.
    plan.metadata["measure"]["outputIndex"] = 2
    plan.metadata.update(
        grain="One occupied cell per row and column pair",
        outputLabels=plan.select.named_selects,
        rowLimit=tile.limit,
        pivot={
            **options.model_dump(by_alias=True),
            "maxRows": MAX_ROWS,
            "maxColumns": MAX_COLUMNS,
            "maxCells": MAX_CELLS,
            "rowLabel": _label(axes["r"]),
            "columnLabel": _label(axes["c"]),
            "measureLabel": _label(measure) or "Measure",
        },
    )
    if "r2" in axes:
        plan.metadata["pivot"]["rowChildLabel"] = _label(axes["r2"])
    if "c2" in axes:
        plan.metadata["pivot"]["columnChildLabel"] = _label(axes["c2"])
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
