"""Typed semantic query construction. Only the selected provider emits SQL."""

from dataclasses import dataclass
from datetime import date
import math
import re

from sqlglot import exp

from schemii.common.api.errors import ApiProblem
from schemii.common.backends.adapter import AnalyticsDialect
from schemii.common.backends.results import Statement

from .calculations import ResolvedMeasure


@dataclass(frozen=True)
class QueryPlan:
    """Keep execution parameters separate from the public, copyable plan."""

    statement: Statement
    document: dict
    # Only bound inputs qualify. A conditional scope can emit a subset of
    # its predicates while the preview retains every resolved form value.
    scope_inputs: frozenset[tuple[str, str]] = frozenset()


@dataclass
class GeneratedQuery:
    select: exp.Select
    dialect: AnalyticsDialect
    parameters: list[object]
    metadata: dict
    # Compiler evidence for consumers that transform a plan before rendering.
    # Never serialize the resolved source fields or dependency graph.
    scalar: bool = False
    named_measure: ResolvedMeasure | None = None
    scope_inputs: frozenset[tuple[str, str]] = frozenset()
    # Includes literal-only predicates, excludes validation of pruned paths.
    effective_scopes: frozenset[str] = frozenset()

    def render(self) -> QueryPlan:
        try:
            statement = self.dialect.compile(
                self.select, tuple(self.parameters),
                catalog_fingerprint=self.metadata["catalogFingerprint"],
            )
            sql = self.dialect.display_sql(statement)
        except ValueError as error:
            raise ApiProblem(422, "invalid_model_query", str(error)) from error
        return QueryPlan(statement, {**self.metadata, "sql": sql}, self.scope_inputs)


def validate_scalar(value: object) -> None:
    if isinstance(value, float) and not math.isfinite(value):
        raise ValueError("Filter numbers must be finite.")
    if not (
        isinstance(value, (int, float))
        or isinstance(value, str)
        and "\x00" not in value
    ):
        raise ValueError(
            "Filter values must be text, numbers, or booleans; use is_null for NULL."
        )


def bind(parameters: list[object], value: object) -> exp.Placeholder:
    validate_scalar(value)
    parameters.append(value)
    return exp.Placeholder(this=str(len(parameters)))


def uses_list_input(operators: set[str], kind: str, label: str) -> bool:
    """Check the binding even when a parameter has no value yet."""
    if kind == "source" and not operators:
        raise ValueError("Choose from source parameters need a source-column binding.")
    if "contains" in operators and kind in {"integer", "number", "boolean"}:
        raise ValueError(f"{label} must supply text for Contains.")
    if "range_contains_date" in operators and kind not in {"date", "text", "source"}:
        raise ValueError(f"{label} must supply a date for Contains date.")
    lists = {"in", "not_in"}
    if operators & lists and operators - lists:
        raise ValueError(
            f"{label} cannot bind to both single-value and IN comparisons; use separate parameters."
        )
    return bool(operators & lists)


def filter_values(value):
    if not isinstance(value, list) or not 1 <= len(value) <= 500:
        raise ValueError("IN and NOT IN require a list of 1 to 500 values.")
    for member in value:
        if member is None or isinstance(member, (list, dict)):
            raise ValueError(
                "IN values must be individual non-NULL values; use Include NULL rows separately."
            )
        if isinstance(member, str) and len(member) > 4000:
            raise ValueError("Filter text values must be at most 4000 characters.")
        validate_scalar(member)
    return value


def contains(column: exp.Expression, needle: exp.Expression, *, ignore_case=False):
    text: exp.Expression = exp.Cast(this=column, to=exp.DataType.build("text"))
    if ignore_case:
        text = exp.Lower(this=text)
        needle = exp.Lower(this=needle)
    return exp.GT(
        this=exp.StrPosition(this=text, substr=needle), expression=exp.Literal.number(0)
    )


def predicate(
    item: dict,
    aliases: dict | None,
    parameters: list[object],
    dialect: AnalyticsDialect,
    *,
    scope_inputs: set[tuple[str, str]] | None = None,
):
    before = len(parameters)
    table = aliases[item["table"]] if aliases else None
    column = exp.column(item["column"], table=table, quoted=True)
    result: exp.Expression
    operator = item.get("operator")
    value = item.get("value")
    operators = {
        "eq": exp.EQ,
        "ne": exp.NEQ,
        "gt": exp.GT,
        "gte": exp.GTE,
        "lt": exp.LT,
        "lte": exp.LTE,
    }
    allow_null = item.get("allowNull", False)
    if type(allow_null) is not bool:
        raise ValueError("Allow null must be a boolean.")
    if operator in ("is_null", "not_null"):
        result = column.is_(exp.Null())
        return exp.not_(result) if operator == "not_null" else result
    if operator in ("in", "not_in"):
        result = exp.In(
            this=column, expressions=[bind(parameters, v) for v in filter_values(value)]
        )
        if operator == "not_in":
            result = exp.not_(result)
    elif operator == "range_contains_date":
        try:
            if not isinstance(value, str) or not re.fullmatch(
                r"\d{4}-\d{2}-\d{2}", value
            ):
                raise ValueError()
            date.fromisoformat(value)
        except ValueError:
            raise ValueError(
                "Contains date requires a valid date in YYYY-MM-DD format."
            ) from None
        result = dialect.contains_date(column, bind(parameters, value))
    elif operator == "contains":
        if not isinstance(value, str):
            raise ValueError("Contains filters require text.")
        result = contains(column, bind(parameters, value))
    elif isinstance(operator, str) and operator in operators:
        operand = (
            exp.column(item["compareColumn"], table=table, quoted=True)
            if item.get("compareColumn") is not None
            else bind(parameters, value)
        )
        result = operators[operator](this=column, expression=operand)
    else:
        raise ValueError("Unsupported filter operator.")
    if (
        scope_inputs is not None
        and len(parameters) > before
        and "_scope_id" in item
        and item.get("parameterId")
    ):
        scope_inputs.add((item["_scope_id"], item["parameterId"]))
    return exp.or_(result, column.is_(exp.Null())) if allow_null else result


def aggregate(
    value: exp.Expression, operation: str, *, distinct=False
) -> exp.Expression:
    if operation == "count_distinct":
        operation = "count"
        distinct = True
    if distinct:
        value = exp.Distinct(expressions=[value])
    function = {
        "count": exp.Count,
        "sum": exp.Sum,
        "avg": exp.Avg,
        "min": exp.Min,
        "max": exp.Max,
    }
    return function[operation](this=value)


def calculated(output, value, operand, dialect: AnalyticsDialect, parameters):
    operation = output["operation"]
    if operation == "divide":
        return exp.Div(
            this=dialect.exact_numeric(value),
            expression=exp.Nullif(this=operand, expression=exp.Literal.number(0)),
            typed=True,
        )
    arithmetic = {"add": exp.Add, "subtract": exp.Sub, "multiply": exp.Mul}
    if operation in arithmetic:
        return arithmetic[operation](this=value, expression=operand)
    distinct = output.get("distinct", False)
    if operation == "list":
        return dialect.list_aggregate(
            value, bind(parameters, output.get("delimiter", ", ")), distinct=distinct
        )
    return aggregate(value, operation, distinct=distinct)
