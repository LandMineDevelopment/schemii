"""Credential-free SQLite documents and generated SQL."""

from __future__ import annotations

from math import isfinite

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


def _review_generated(query: exp.Select, parameters: tuple[object, ...]) -> None:
    """The reviewed subset is single-source. No raw fragments or nested plans."""
    for node in query.walk():
        # SQLGlot also accepts raw strings in place of expression children.
        # Only identifiers, integers and numbered placeholders own token text.
        for key, arg in node.args.items():
            if key == "this" and type(node) in (
                exp.Identifier,
                exp.Literal,
                exp.Placeholder,
            ):
                continue
            values = arg if isinstance(arg, list) else (arg,)
            if any(type(value) is str for value in values):
                raise ValueError("Unexpected SQL fragment in generated SQLite query")
        if node is query:
            continue
        if type(node) not in (
            exp.From,
            exp.Table,
            exp.TableAlias,
            exp.Column,
            exp.Identifier,
            exp.Alias,
            exp.Count,
            exp.Min,
            exp.Max,
            exp.Star,
            exp.Distinct,
            exp.Group,
            exp.Order,
            exp.Ordered,
            exp.Limit,
            exp.Offset,
            exp.Where,
            exp.And,
            exp.Or,
            exp.Not,
            exp.Paren,
            exp.In,
            exp.EQ,
            exp.NEQ,
            exp.LT,
            exp.LTE,
            exp.GT,
            exp.GTE,
            exp.Is,
            exp.Null,
            exp.Literal,
            exp.Placeholder,
        ):
            raise ValueError("Unsupported generated SQLite expression")
        if isinstance(node, exp.Identifier):
            node.set("quoted", True)
        if isinstance(node, exp.Star) and not isinstance(node.parent, exp.Count):
            raise ValueError("Select individual SQLite columns")
        if isinstance(node, exp.Literal) and (
            not node.is_int or not node.this.isascii() or not node.this.isdecimal()
        ):
            raise ValueError("Bind generated SQLite values as parameters")
    if any(
        (type(value) is float and not isfinite(value))
        or (type(value) is int and not -(2**63) <= value < 2**63)
        for value in parameters
    ):
        raise ValueError("Invalid generated SQLite number")


class SQLiteDialect(Designs):
    engine = "sqlite"
    version = 1
    namespace = "main"
    supports_analyze = False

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
        if not isinstance(request, exp.Select) or type(parameters) is not tuple:
            raise ValueError("Expected a generated SELECT and positional parameters")
        query = request.copy()
        if catalog_fingerprint is not None:
            _review_generated(query, parameters)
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
        sql = query.sql("sqlite", unsupported_level=ErrorLevel.RAISE, comments=False)
        validate_read(sql, parameters)
        if catalog_fingerprint is not None:
            return Statement._compiled(
                sql,
                parameters,
                engine=self.engine,
                dialect_version=self.version,
                catalog_fingerprint=catalog_fingerprint,
            )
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
