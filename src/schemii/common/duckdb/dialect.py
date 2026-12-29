"""Offline DuckDB SQL, schema documents and calendar semantics."""

from __future__ import annotations

from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlglot import exp

from schemii.common.backends.adapter import numeric_ratio
from schemii.common.backends.files import MAX_ROWS, SnapshotReadError
from schemii.common.backends.results import Statement

from . import catalog, sql
from .policy import validate_statement as validate_statement


def _interval(unit: str) -> exp.Interval:
    return exp.Interval(this=exp.Literal.string("1"), unit=exp.Var(this=unit.upper()))


def _period(unit: str, week_start: str) -> None:
    if unit not in ("day", "week", "month", "year") or week_start not in (
        "monday",
        "sunday",
    ):
        raise ValueError("Unsupported time bucket")


class DuckDBDialect(catalog.CatalogCodec):
    engine = "duckdb"
    version = 1
    namespace = "main"
    supports_analyze = False
    supports_list_aggregate = False

    quote_identifier = staticmethod(catalog.quote_identifier)
    display_sql = staticmethod(sql.display_sql)
    # Native division already returns DOUBLE for integer and DECIMAL aggregates.
    measure_ratio = staticmethod(numeric_ratio)

    @staticmethod
    def paginate(query: str, limit: int, offset: int) -> str:
        if (
            type(limit) is not int
            or not 1 <= limit <= MAX_ROWS
            or type(offset) is not int
            or not 0 <= offset < 2**31
        ):
            raise ValueError("Invalid page bounds")
        return f"{query.rstrip().removesuffix(';')} LIMIT {limit} OFFSET {offset}"

    @staticmethod
    def validate_read_only(
        statements: list[str], *, statement_limit: int
    ) -> tuple[str, ...]:
        if (
            type(statement_limit) is not int
            or statement_limit < 1
            or len(statements) != 1
        ):
            raise SnapshotReadError("snapshot_denied")
        validate_statement(Statement(statements[0]))
        return tuple(statements)

    def compile(
        self,
        request: exp.Select,
        parameters: tuple[object, ...] = (),
        *,
        catalog_fingerprint: str | None = None,
    ) -> Statement:
        rendered = sql.render(request, parameters)
        if catalog_fingerprint is not None:
            result = Statement._compiled(
                rendered,
                parameters,
                engine=self.engine,
                dialect_version=self.version,
                catalog_fingerprint=catalog_fingerprint,
            )
        else:
            # Unscoped compiler binds are still user reads. As with _compiled,
            # constructor copies, replacement and serialization lose both marks.
            result = Statement(rendered, parameters)
            object.__setattr__(result, "engine", self.engine)
            object.__setattr__(result, "dialect_version", self.version)
        try:
            validate_statement(result)
        except SnapshotReadError:
            raise ValueError("Unsupported DuckDB analytical query") from None
        return result

    @staticmethod
    def comparison_group(kind: str) -> str:
        spelling = " ".join(kind.upper().split())
        if spelling in ("TIMESTAMP WITH TIME ZONE", "TIMESTAMPTZ"):
            return "timestamptz"
        if spelling == "TIMESTAMP WITHOUT TIME ZONE":
            return "timestamp"
        if spelling == "TEXT":
            return "text"
        family = catalog.family(spelling)
        if family in ("integer", "numeric") or spelling == "NUMERIC":
            return "numeric"
        if family in ("unknown", "other"):
            return ""
        return family

    @classmethod
    def comparable_types(cls, left: str, right: str) -> bool:
        group = cls.comparison_group(left)
        return bool(group and group == cls.comparison_group(right))

    @staticmethod
    def ordered_value(expr: exp.Expression, kind: str) -> exp.Expression:
        return expr.copy()

    @staticmethod
    def exact_numeric(expr: exp.Expression) -> exp.Expression:
        # Multiplication adds the operand scales. Promote integer arithmetic to
        # 38 digits without forcing a fixed fractional scale onto DECIMAL data.
        one = exp.cast(exp.Literal.number(1), "decimal(38,0)")
        return exp.Paren(this=exp.Mul(this=expr.copy(), expression=one))

    @classmethod
    def bucket_time(
        cls,
        expr: exp.Expression,
        unit: str,
        zone: str,
        kind: str,
        *,
        week_start: str = "monday",
    ) -> exp.Expression:
        _period(unit, week_start)
        if (
            type(zone) is not str
            or not 1 <= len(zone) <= 100
            or zone in ("localtime", "posixrules")
            or zone.startswith(("posix/", "right/"))
        ):
            raise ValueError("Unsupported time zone")
        try:
            ZoneInfo(zone)
        except (OSError, ValueError, ZoneInfoNotFoundError):
            raise ValueError("Unsupported time zone") from None

        value = expr.copy()
        group = cls.comparison_group(kind)
        if group == "timestamptz":
            # The bundled ICU converts instants before truncation, including
            # at DST transitions. Dates and wall-clock timestamps stay local.
            value = exp.Anonymous(
                this="timezone", expressions=[exp.Literal.string(zone), value]
            )
        elif group not in ("timestamp", "date"):
            raise ValueError("Expected a date or timestamp")
        sunday = unit == "week" and week_start == "sunday"
        if sunday:
            value = exp.Add(this=exp.Paren(this=value), expression=_interval("day"))
        value = exp.TimestampTrunc(this=value, unit=exp.Var(this=unit.upper()))
        if sunday:
            value = exp.Sub(this=value, expression=_interval("day"))
        return exp.cast(value, "date")

    @classmethod
    def previous_period(
        cls, expr: exp.Expression, unit: str, *, prior_year: bool, week_start: str
    ) -> exp.Expression:
        _period(unit, week_start)
        if type(prior_year) is not bool:
            raise ValueError("Invalid period comparison")
        previous = exp.Sub(
            this=expr.copy(), expression=_interval("year" if prior_year else unit)
        )
        if prior_year and unit == "week":
            return cls.bucket_time(previous, unit, "UTC", "date", week_start=week_start)
        return exp.cast(previous, "date")

    @staticmethod
    def contains_date(expr: exp.Expression, value: exp.Expression) -> exp.Expression:
        raise ValueError("DuckDB date ranges are not supported")

    @staticmethod
    def list_aggregate(
        expr: exp.Expression, delimiter: exp.Expression, *, distinct: bool
    ) -> exp.Expression:
        raise ValueError("DuckDB ordered list aggregates are not supported")
