"""Project aggregate calculations from the exact filtered Explore relation."""

from sqlglot import exp

from schemii.common.backends.adapter import AnalyticsDialect

from .calculations import ResolvedMeasure
from .query import aggregate


# The same saved operand can be needed at both grains.
_Value = tuple[str, bool]  # (measure ID, at filtered total)


def calculation_operands(step: dict, total: bool, *, grouped: bool) -> tuple[_Value, _Value]:
    """Resolve both inputs at the same grains for execution and contributor drill."""
    return (
        (step["numeratorId"], total),
        (step["denominatorId"], total or (grouped and step["denominatorGrain"] == "total")),
    )


def _stages(selected: ResolvedMeasure, grouped: bool):
    """Work backwards so each stage keeps only values still used downstream."""
    needed = {(selected.definition["id"], False)}
    stages = []
    for step in reversed(selected.calculations):
        expressions: dict[_Value, tuple[_Value, _Value]] = {}
        for key in sorted(needed):
            if key[0] == step["id"]:
                expressions[key] = calculation_operands(step, key[1], grouped=grouped)
        carried = needed - expressions.keys()
        stages.append((carried, expressions))
        needed = carried | {value for pair in expressions.values() for value in pair}
    return needed, reversed(stages)


def calculation_query(
    source: exp.Select, selected: ResolvedMeasure, dialect: AnalyticsDialect, fact_alias: str
) -> exp.Select:
    """Use ordinary Explore joins and predicates once, before grouping or limiting.

    Reaggregate the same facts at the total grain, including for AVG and distinct
    counts. Internal column names never depend on a user label, ID or physical name.
    """
    *groups, output = source.expressions
    dimensions = [f"d{i}" for i in range(len(groups))]
    inputs, stages = _stages(selected, bool(groups))
    aliases = {
        (item["id"], total): f"{'t' if total else 'g'}{i}"
        for i, item in enumerate((*selected.components, *selected.calculations))
        for total in (False, True)
    }
    raw = [group.this.as_(name) for group, name in zip(groups, dimensions)]
    for i, measure in enumerate(selected.components):
        value = exp.column(measure["input"]["column"], table=fact_alias, quoted=True)
        raw.append(value.as_(f"v{i}"))
    if len(raw) > 64:
        raise ValueError("Choose fewer grouping fields to leave room for the calculation inputs.")
    source.set("expressions", raw)

    def aggregates(total: bool) -> exp.Select:
        keys = [] if total else [exp.column(name) for name in dimensions]
        fields = [
            aggregate(exp.column(f"v{i}"), measure["aggregate"]).as_(aliases[key])
            for i, measure in enumerate(selected.components)
            if (key := (measure["id"], total)) in inputs
        ]
        query = exp.select(*keys, *fields).from_(exp.table_("measure_rows"))
        if keys:
            query.group_by(*keys, copy=False)
        return query

    common = [("measure_rows", source)]
    query = exp.Select().from_(aggregates(False).subquery("by_group"))
    if any(total for _, total in inputs):
        query.join(aggregates(True).subquery("overall"), join_type="CROSS", copy=False)

    # Name every intermediate quotient once. Reusing either operand then costs a
    # column reference, even for a chain of ratios whose two inputs are identical.
    for index, (carried, expressions) in enumerate(stages):
        values = {
            key: dialect.measure_ratio(exp.column(aliases[left]), exp.column(aliases[right]))
            for key, (left, right) in expressions.items()
        }
        if index == len(selected.calculations) - 1:
            projection = [
                exp.column(name).as_(group.alias, quoted=True)
                for name, group in zip(dimensions, groups)
            ]
            projection.append(
                values[selected.definition["id"], False].as_(output.alias, quoted=True)
            )
            query.set("expressions", projection)
            break
        columns: list[exp.Expression] = [exp.column(name) for name in dimensions]
        columns.extend(exp.column(aliases[key]) for key in sorted(carried))
        columns.extend(value.as_(aliases[key]) for key, value in values.items())
        if len(columns) > 64:
            raise ValueError("Choose fewer grouping fields for this calculation.")
        query.set("expressions", columns)
        name = f"measure_step_{index}"
        common.append((name, query))
        query = exp.Select().from_(exp.table_(name))

    for name, relation in common:
        query.with_(name, as_=relation, copy=False)
    return query
