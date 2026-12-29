"""Credential-free SQLite documents and generated SQL."""

from __future__ import annotations

from math import isfinite

from sqlglot import exp

from schemii.common.backends.files import MAX_BYTES, MAX_ROWS, SnapshotReadError
from schemii.common.backends.results import Statement
from schemii.common.backends.schema import SchemaModel

from . import analytics, calendar
from .browse import _quote
from .catalog import SQLiteCatalog, _affinity, _fold
from .codec import native_catalog, normalize
from .ddl import Designs
from .policy import _MAX_BINDS, validate_read
from .tokens import definition_spans


class SQLiteDialect(Designs):
    engine = "sqlite"
    version = 1
    namespace = "main"
    supports_analyze = False
    supports_list_aggregate = False

    def load_schema(self, payload: str | bytes) -> SchemaModel:
        catalog = SQLiteCatalog.model_validate_json(payload)
        if "fingerprint" not in catalog.model_fields_set or any(
            "fingerprint" not in item.model_fields_set for item in catalog.objects
        ):
            raise ValueError("Missing SQLite catalog evidence")
        return normalize(catalog)

    def dump_schema(self, schema: SchemaModel) -> str:
        return native_catalog(schema).model_dump_json()

    def schema_document(self, schema: SchemaModel) -> dict[str, object]:
        return native_catalog(schema).model_dump(
            mode="json", exclude={"identity"}, by_alias=True
        )

    def relation_document(self, schema: SchemaModel, name: str) -> dict[str, object]:
        for item in native_catalog(schema).objects:
            if item.name == name and item.kind in ("table", "view"):
                return item.model_dump(mode="json", by_alias=True)
        raise KeyError(name)

    quote_identifier = staticmethod(_quote)

    def paginate(self, query: str, limit: int, offset: int) -> str:
        """Window generated SQL only. User statements always execute unchanged."""
        if (
            type(limit) is not int
            or not 1 <= limit <= MAX_ROWS
            or type(offset) is not int
            or not 0 <= offset <= 2**31 - 1
        ):
            raise ValueError("Invalid page bounds")
        return f"{query} LIMIT {limit} OFFSET {offset}"

    def validate_read_only(
        self, statements: list[str], *, statement_limit: int
    ) -> tuple[str, ...]:
        # The native authorizer and EXPLAIN remain mandatory at execution.
        if (
            type(statement_limit) is not int
            or statement_limit < 1
            or len(statements) != 1
        ):
            raise SnapshotReadError("snapshot_denied")
        validate_read(statements[0], ())
        return tuple(statements)

    def compile(
        self,
        request: exp.Select,
        parameters: tuple[object, ...] = (),
        *,
        catalog_fingerprint: str | None = None,
    ) -> Statement:
        """Render generated expressions once. Preserve binding order and reuse."""
        if type(request) is not exp.Select or type(parameters) is not tuple:
            raise ValueError("Expected a generated SELECT and positional parameters")
        if len(parameters) > _MAX_BINDS or any(
            (type(value) is float and not isfinite(value))
            or (type(value) is int and not -(2**63) <= value < 2**63)
            or (type(value) is str and "\0" in value)
            for value in parameters
        ):
            raise ValueError("Invalid generated SQLite parameters")
        generated = catalog_fingerprint is not None
        sql = analytics.render(request, parameters, generated=generated)
        validate_read(sql, parameters, generated=generated)
        if catalog_fingerprint is not None:
            return Statement._compiled(
                sql,
                parameters,
                engine=self.engine,
                dialect_version=self.version,
                catalog_fingerprint=catalog_fingerprint,
            )

        return Statement(sql, parameters)

    @staticmethod
    def display_sql(statement: Statement) -> str:
        """Expand positional parameters only at genuine SQLite token boundaries."""
        tokens = definition_spans(statement.sql, 0)
        start = 0
        parts = []
        remaining = MAX_BYTES
        for token in tokens:
            if token[0] != "?":
                continue
            index = next(tokens, None)
            if (
                index is None
                or index.start() != token.end()
                or not index[0].isascii()
                or not index[0].isdecimal()
                or not 1 <= int(index[0]) <= len(statement.parameters)
            ):
                raise ValueError("Missing analytical query parameter")
            value = statement.parameters[int(index[0]) - 1]
            if type(value) is str:
                literal = "'" + value.replace("'", "''") + "'"
            elif type(value) is bytes:
                literal = "X'" + value.hex() + "'"
            elif type(value) is bool:
                literal = str(int(value))
            elif value is None:
                literal = "NULL"
            elif type(value) in (int, float):
                literal = repr(value)
            else:
                raise ValueError("Invalid analytical query parameter")
            remaining -= len(literal.encode("utf-8"))
            if remaining < 0:
                raise ValueError("The SQLite display query is too large")
            parts.extend((statement.sql[start : token.start()], literal))
            start = index.end()
        parts.append(statement.sql[start:])
        return "".join(parts)

    @staticmethod
    def comparison_group(kind: str) -> str:
        if not kind.strip() or _fold(kind.strip()) == "ANY":
            return ""
        return calendar.encoding(kind) or _affinity(kind, None) or ""

    @classmethod
    def comparable_types(cls, left: str, right: str) -> bool:
        group = cls.comparison_group(left)
        return bool(group and group == cls.comparison_group(right))

    @staticmethod
    def bucket_time(
        expr: exp.Expression,
        unit: str,
        zone: str,
        kind: str,
        *,
        week_start: str = "monday",
    ) -> exp.Expression:
        calendar.validate_period(unit, week_start)
        calendar.validate_zone(zone)
        encoding = calendar.encoding(kind)
        if encoding is None:
            raise ValueError("SQLite requires a known ISO date or timestamp")
        return analytics.Bucket(
            this=expr.copy(),
            unit=unit,
            encoding=encoding,
            zone=zone,
            week_start=week_start,
        )

    @staticmethod
    def previous_period(
        expr: exp.Expression, unit: str, *, prior_year: bool, week_start: str
    ) -> exp.Expression:
        calendar.validate_period(unit, week_start)
        return analytics.Previous(
            this=expr.copy(), unit=unit, prior_year=prior_year, week_start=week_start
        )

    @staticmethod
    def exact_numeric(expr: exp.Expression) -> exp.Expression:
        return analytics.Number(this=expr.copy())

    @staticmethod
    def measure_ratio(
        numerator: exp.Expression, denominator: exp.Expression
    ) -> exp.Expression:
        return analytics.MeasureRatio(this=numerator.copy(), expression=denominator.copy())

    @staticmethod
    def ordered_value(expr: exp.Expression, kind: str) -> exp.Expression:
        return expr.copy()

    @staticmethod
    def contains_date(expr: exp.Expression, value: exp.Expression) -> exp.Expression:
        raise ValueError("SQLite does not support date ranges")

    @staticmethod
    def list_aggregate(
        expr: exp.Expression, delimiter: exp.Expression, *, distinct: bool
    ) -> exp.Expression:
        raise ValueError("SQLite does not support ordered list aggregates")
