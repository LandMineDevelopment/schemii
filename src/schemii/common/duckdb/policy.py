"""One bounded SELECT over a pinned catalog of ordinary main tables."""

from __future__ import annotations

from collections.abc import Iterator
from math import isfinite
import re

from sqlglot import exp
from sqlglot.dialects.duckdb import DuckDB
from sqlglot.errors import SqlglotError
from sqlglot.optimizer.scope import traverse_scope
from sqlglot.tokens import Token, TokenType

from schemii.common.backends.files import (
    MAX_COLUMNS,
    MAX_VALUE,
    SnapshotReadError,
    size,
)
from schemii.common.backends.results import Statement

from .schema import _fold


_NODES = {
    exp.Select,
    exp.From,
    exp.Table,
    exp.TableAlias,
    exp.Subquery,
    exp.Join,
    exp.Column,
    exp.Identifier,
    exp.Star,
    exp.Alias,
    exp.Literal,
    exp.Boolean,
    exp.Null,
    exp.Where,
    exp.Group,
    exp.Having,
    exp.Order,
    exp.Ordered,
    exp.Distinct,
    exp.Limit,
    exp.Offset,
    exp.Exists,
    exp.In,
    exp.Between,
    exp.Paren,
    exp.Is,
    exp.Not,
    exp.And,
    exp.Or,
    exp.Like,
    exp.ILike,
    exp.EQ,
    exp.NEQ,
    exp.NullSafeEQ,
    exp.LT,
    exp.LTE,
    exp.GT,
    exp.GTE,
    exp.Add,
    exp.Sub,
    exp.Mul,
    exp.Div,
    exp.Neg,
    exp.Case,
    exp.If,
    exp.Count,
    exp.Min,
    exp.Max,
    exp.Sum,
    exp.Avg,
    exp.Filter,
    exp.Coalesce,
    exp.Nullif,
    exp.Abs,
    exp.Round,
    exp.Length,
    exp.Lower,
    exp.Upper,
    exp.Substring,
    exp.StrPosition,
    exp.Cast,
    exp.DataType,
    exp.DataTypeParam,
    exp.Window,
    exp.WindowSpec,
    exp.Interval,
    exp.Var,
    # DATE_TRUNC on an explicit DATE re-parses as DateTrunc. Intervals
    # and local wall-clock timestamps produce TimestampTrunc instead.
    exp.DateTrunc,
    exp.TimestampTrunc,
}
_COMPILER_NODES = {exp.Placeholder, exp.With, exp.CTE, exp.Anonymous}
_TYPES = {
    exp.DataType.Type.TEXT,
    exp.DataType.Type.VARCHAR,
    exp.DataType.Type.DATE,
    exp.DataType.Type.TIMESTAMPTZ,
    exp.DataType.Type.DECIMAL,
}


def parameters(values: tuple[object, ...]) -> None:
    if type(values) is not tuple or len(values) > 512:
        raise ValueError("Too many DuckDB parameters")
    remaining = MAX_VALUE
    for value in values:
        if (
            type(value) is int
            and not -(2**63) <= value < 2**63
            or type(value) is float
            and not isfinite(value)
            or type(value) is str
            and "\0" in value
        ):
            raise ValueError("Invalid DuckDB parameter")
        remaining -= 1 if type(value) is bool else size(value)
        if remaining < 0:
            raise ValueError("DuckDB parameters exceed the read limit")


def bindings(tokens: list[Token], count: int) -> Iterator[tuple[int, int, int]]:
    """Use token offsets. A quoted label or string containing $1 is data."""
    seen = set()
    for index, token in enumerate(tokens):
        if token.token_type != TokenType.PARAMETER:
            continue
        number = tokens[index + 1] if index + 1 < len(tokens) else None
        if (
            token.text != "$"
            or number is None
            or number.start != token.end + 1
            or number.token_type != TokenType.NUMBER
            or not re.fullmatch(r"[1-9][0-9]{0,2}", number.text)
            or int(number.text) > count
        ):
            raise ValueError("Invalid DuckDB placeholder")
        position = int(number.text) - 1
        seen.add(position)
        yield token.start, number.end + 1, position
    if len(seen) != count:
        raise ValueError("Unused DuckDB parameter")


def expressions(root: exp.Select, *, compiled: bool) -> Iterator[exp.Expression]:
    """Bound malformed trees before copying or rendering caller expressions."""
    if type(root) is not exp.Select:
        raise ValueError("Expected a DuckDB SELECT")
    pending: list[tuple[exp.Expression, int]] = [(root, 0)]
    remaining = 2048
    while pending:
        node, depth = pending.pop()
        remaining -= 1
        if remaining < 0 or depth > 48:
            raise ValueError("The DuckDB query is too complex")
        kind = type(node)
        if kind not in _NODES and not (compiled and kind in _COMPILER_NODES):
            raise ValueError("Unsupported DuckDB expression")
        if kind is exp.Select and not 1 <= len(node.expressions) <= MAX_COLUMNS:
            raise ValueError("Invalid DuckDB projection size")
        if kind is exp.Anonymous and node.name.lower() != "timezone":
            raise ValueError("Unsupported DuckDB function")
        if kind is exp.DataType and node.this not in _TYPES:
            raise ValueError("Unsupported DuckDB cast")
        if kind is exp.With and node.args.get("recursive"):
            raise ValueError("Unsupported recursive query")
        if kind is exp.Table and (
            type(node.this) is not exp.Identifier
            or node.catalog
            or _fold(node.db) not in ("", "main")
        ):
            raise ValueError("Expected a main table")
        yield node
        for child in node.iter_expressions():
            if len(pending) >= remaining:
                raise ValueError("The DuckDB query is too complex")
            pending.append((child, depth + 1))


def _review(
    query: exp.Select, allowed_tables: frozenset[str] | None, compiled: bool
) -> None:
    # DuckDB folds ASCII letters only, even for quoted identifiers. Do not
    # treat an unrelated physical table as a CTE outside its defining scope.
    tables = [
        node
        for node in expressions(query, compiled=compiled)
        if type(node) is exp.Table
    ]
    references = set()
    if compiled and query.find(exp.With):
        references = {
            id(table)
            for scope in traverse_scope(query)
            for table in scope.tables
            if not table.db and table.name in scope.cte_sources
        }
    allowed = (
        None if allowed_tables is None else {_fold(name) for name in allowed_tables}
    )
    for table in tables:
        if id(table) in references:
            continue
        name = _fold(table.name)
        # A schema-qualified, quoted compiler identifier can legitimately
        # contain punctuation or look like a system object. Execution still
        # requires a physical table in the live allowlist.
        qualified = compiled and table.db and table.this.args.get("quoted")
        if (
            not name
            or (allowed is not None and name not in allowed)
            or not qualified
            and (
                name.startswith(("duckdb_", "pg_", "sqlite_", "pragma_"))
                or any(c in name for c in ".:/\\*?[]")
            )
        ):
            raise ValueError("Expected a readable DuckDB table")


def validate_statement(
    statement: Statement, *, allowed_tables: frozenset[str] | None = None
) -> None:
    """Check the original text and bindings again inside the live transaction."""
    try:
        if type(statement) is not Statement or type(statement.sql) is not str:
            raise ValueError
        compiled = (
            statement.engine == "duckdb"
            and type(statement.dialect_version) is int
            and statement.dialect_version == 1
        )
        if not compiled and (
            statement.parameters
            or statement.engine is not None
            or statement.dialect_version is not None
            or statement.purpose != "user"
        ):
            raise ValueError
        parameters(statement.parameters)
        sql = statement.sql
        if "\0" in sql or size(sql) > (MAX_VALUE if compiled else 8192):
            raise ValueError
        dialect = DuckDB()
        tokens = dialect.tokenize(sql)
        if not tokens or tokens[0].token_type not in (TokenType.SELECT, TokenType.WITH):
            raise ValueError
        for i, token in enumerate(tokens):
            if token.comments or token.token_type == TokenType.PLACEHOLDER:
                raise ValueError
            if token.token_type == TokenType.SEMICOLON and i != len(tokens) - 1:
                raise ValueError
            # Reject escaped and dollar-quoted strings. Their token boundaries
            # must agree with the native parser before executing unchanged SQL.
            if token.token_type in (TokenType.STRING, TokenType.IDENTIFIER):
                quote = "'" if token.token_type == TokenType.STRING else '"'
                quoted = quote + token.text.replace(quote, quote * 2) + quote
                if sql[token.start : token.end + 1] != quoted:
                    raise ValueError
        tuple(bindings(tokens, len(statement.parameters)))
        (query,) = dialect.parser().parse(tokens, sql=sql)
        if type(query) is not exp.Select:
            raise ValueError
        _review(query, allowed_tables, compiled)
    except (SqlglotError, ValueError, TypeError, IndexError, RecursionError):
        raise SnapshotReadError("snapshot_denied") from None
