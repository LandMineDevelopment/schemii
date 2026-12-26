"""Credential-free SQLite documents and generated SQL."""

from __future__ import annotations

from sqlglot import exp
from sqlglot.errors import ErrorLevel

from schemii.common.backends.files import MAX_ROWS, SnapshotReadError
from schemii.common.backends.results import Statement
from schemii.common.backends.schema import SchemaModel

from .browse import _quote
from .catalog import SQLiteCatalog
from .codec import native_catalog, normalize
from .ddl import Designs
from .policy import validate_read


class SQLiteDialect(Designs):
    engine = "sqlite"
    version = 1
    namespace = "main"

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
        self, request: exp.Select, parameters: tuple[object, ...] = ()
    ) -> Statement:
        """Render generated expressions once. Preserve binding order and reuse."""
        if not isinstance(request, exp.Select) or type(parameters) is not tuple:
            raise ValueError("Expected a generated SELECT and positional parameters")
        query = request.copy()
        required = {str(index) for index in range(1, len(parameters) + 1)}
        seen = set()
        for placeholder in query.find_all(exp.Placeholder):
            index = placeholder.this
            if index not in required:
                raise ValueError("Invalid generated parameter")
            seen.add(index)
            placeholder.replace(exp.Var(this=f"?{index}"))
        if required != seen:
            raise ValueError("Unused generated parameter")
        if query.find(exp.AtTimeZone, exp.DateTrunc, exp.TimestampTrunc):
            raise ValueError("SQLite requires a supported calendar expression")
        # Numeric casts silently become REAL in the generic SQLite renderer.
        for cast in query.find_all(exp.Cast):
            if cast.to.this in (
                exp.DataType.Type.DECIMAL,
                exp.DataType.Type.BIGDECIMAL,
            ):
                raise ValueError("SQLite cannot guarantee exact decimal precision")
        sql = query.sql("sqlite", unsupported_level=ErrorLevel.RAISE)
        validate_read(sql, parameters)
        return Statement(sql, parameters)

    def bucket_time(
        self,
        expr: exp.Expression,
        unit: str,
        zone: str,
        kind: str,
        *,
        week_start: str = "monday",
    ) -> exp.Expression:
        if zone != "UTC" or kind not in (
            "iso_date",
            "iso_datetime",
            "iso_datetime_utc",
        ):
            raise ValueError("SQLite requires known ISO dates or timestamps and UTC")
        if week_start not in ("monday", "sunday"):
            raise ValueError("Unsupported start of week")
        modifiers = []
        if unit == "week":
            # Back up six days and advance to this week's first day, inclusive.
            modifiers = [
                "-6 days",
                "weekday 1" if week_start == "monday" else "weekday 0",
            ]
        elif unit in ("month", "year"):
            modifiers = ["start of " + unit]
        elif unit != "day":
            raise ValueError("Unsupported calendar unit")
        return exp.Anonymous(
            this="DATE", expressions=[expr.copy(), *map(exp.Literal.string, modifiers)]
        )
