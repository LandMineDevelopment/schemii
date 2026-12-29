"""PostgreSQL semantics for generated analytical queries. No user SQL rewriting."""

from __future__ import annotations

from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pglast import ast, parse_sql, scan
from psycopg import sql
from sqlglot import ErrorLevel, exp
from sqlglot.dialects.postgres import Postgres

from schemii.common.backends.adapter import numeric_ratio
from schemii.common.backends.results import Statement

from .type_analysis import comparable_types, comparison_group, normalized_type


class _Generator(Postgres.Generator):
    """Bind positional values while rendering the final, potentially pruned AST."""

    def __init__(self, parameters: tuple):
        super().__init__(dialect=Postgres(), unsupported_level=ErrorLevel.RAISE)
        self.parameters = parameters
        self.positions: dict[int, int] = {}

    def placeholder_sql(self, expression: exp.Placeholder) -> str:
        name = expression.name
        if not name.isdecimal() or not 1 <= int(name) <= len(self.parameters):
            raise ValueError("Missing analytical query parameter")
        position = self.positions.setdefault(int(name), len(self.positions) + 1)
        return f"${position}"


def _interval(unit: str) -> exp.Interval:
    if unit not in {"day", "week", "month", "year"}:
        raise ValueError("Unsupported time interval")
    return exp.Interval(this=exp.Literal.string("1"), unit=exp.Var(this=unit.upper()))


class Analytics:
    engine: str
    version: int
    supports_list_aggregate = True
    comparison_group = staticmethod(comparison_group)
    comparable_types = staticmethod(comparable_types)

    def compile(
        self,
        request: exp.Select,
        parameters: tuple = (),
        *,
        catalog_fingerprint: str | None = None,
    ) -> Statement:
        if not isinstance(request, exp.Select):
            raise ValueError("Analytical queries require a SELECT expression")
        generator = _Generator(parameters)
        rendered = generator.generate(request) + ";"
        bound = tuple(parameters[index - 1] for index in generator.positions)
        if catalog_fingerprint is None:
            return Statement(rendered, bound)
        parsed = parse_sql(rendered)
        if len(parsed) != 1 or not isinstance(parsed[0].stmt, ast.SelectStmt):
            raise ValueError("Analytical queries require a single SELECT")
        return Statement._compiled(
            rendered, bound, engine=self.engine, dialect_version=self.version,
            catalog_fingerprint=catalog_fingerprint,
        )

    @staticmethod
    def display_sql(statement: Statement) -> str:
        """Substitute only actual PARAM tokens. Names and literals may contain $1."""
        parts = []
        start = 0
        for token in scan(statement.sql):
            if token.name != "PARAM":
                continue
            index = int(statement.sql[token.start + 1 : token.end + 1])
            if not 1 <= index <= len(statement.parameters):
                raise ValueError("Missing analytical query parameter")
            parts.append(statement.sql[start : token.start])
            parts.append(sql.Literal(statement.parameters[index - 1]).as_string())
            start = token.end + 1
        parts.append(statement.sql[start:])
        return "".join(parts)

    @staticmethod
    def bucket_time(
        expr: exp.Expression,
        unit: str,
        zone: str,
        kind: str,
        *,
        week_start: str = "monday",
    ) -> exp.Expression:
        if unit not in {"day", "week", "month", "year"} or week_start not in {
            "monday",
            "sunday",
        }:
            raise ValueError("Unsupported time bucket")
        try:
            ZoneInfo(zone)
        except (ValueError, ZoneInfoNotFoundError):
            raise ValueError("Unsupported time zone") from None
        value = expr.copy()
        kind = normalized_type(kind)
        if kind == "timestamp with time zone":
            value = exp.AtTimeZone(this=value, zone=exp.Literal.string(zone))
        elif kind not in {"date", "timestamp without time zone"}:
            raise ValueError("A date or timestamp is required")
        sunday = unit == "week" and week_start == "sunday"
        if sunday:
            value = exp.Add(this=exp.Paren(this=value), expression=_interval("day"))
        value = exp.TimestampTrunc(this=value, unit=exp.Var(this=unit.upper()))
        if sunday:
            value = exp.Sub(this=value, expression=_interval("day"))
        return exp.cast(value, "date")

    @classmethod
    def previous_period(
        cls,
        expr: exp.Expression,
        unit: str,
        *,
        prior_year: bool,
        week_start: str,
    ) -> exp.Expression:
        previous = exp.Sub(
            this=expr.copy(), expression=_interval("year" if prior_year else unit)
        )
        if prior_year and unit == "week":
            return cls.bucket_time(previous, unit, "UTC", "date", week_start=week_start)
        return previous

    @staticmethod
    def exact_numeric(expr: exp.Expression) -> exp.Expression:
        return exp.cast(expr.copy(), "numeric")

    @classmethod
    def measure_ratio(
        cls, numerator: exp.Expression, denominator: exp.Expression
    ) -> exp.Expression:
        return numeric_ratio(cls.exact_numeric(numerator), cls.exact_numeric(denominator))

    @staticmethod
    def ordered_value(expr: exp.Expression, kind: str) -> exp.Expression:
        if kind.lower().strip().removesuffix("[]") in {
            "json",
            "xml",
            "point",
            "line",
            "lseg",
            "box",
            "path",
            "polygon",
            "circle",
        }:
            return exp.cast(expr.copy(), "text")
        return expr.copy()

    @staticmethod
    def contains_date(expr: exp.Expression, value: exp.Expression) -> exp.Expression:
        return exp.ArrayContainsAll(
            this=expr.copy(), expression=exp.cast(value.copy(), "date")
        )

    @staticmethod
    def list_aggregate(
        expr: exp.Expression,
        delimiter: exp.Expression,
        *,
        distinct: bool,
    ) -> exp.Expression:
        value = exp.cast(expr.copy(), "text")
        ordered = exp.Order(
            this=exp.Distinct(expressions=[value.copy()]) if distinct else value.copy(),
            expressions=[exp.Ordered(this=value, nulls_first=False)],
        )
        return exp.GroupConcat(this=ordered, separator=delimiter.copy())
