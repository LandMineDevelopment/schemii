"""Generate parameterized DuckDB reads and expand only genuine display binds."""

from __future__ import annotations

import re

from sqlglot import ErrorLevel, exp
from sqlglot.dialects.duckdb import DuckDB
from sqlglot.errors import SqlglotError

from schemii.common.backends.files import MAX_BYTES, SnapshotReadError
from schemii.common.backends.results import Statement

from . import policy


_SYNTAX = {
    (exp.Join, "side"): ("LEFT",),
    (exp.Join, "kind"): ("INNER", "CROSS"),
    (exp.WindowSpec, "kind"): ("ROWS",),
    (exp.WindowSpec, "start"): ("UNBOUNDED",),
    (exp.WindowSpec, "start_side"): ("PRECEDING",),
    (exp.WindowSpec, "end"): ("CURRENT ROW",),
    (exp.Var, "this"): ("DAY", "WEEK", "MONTH", "YEAR"),
    (exp.Anonymous, "this"): ("timezone",),
}


def _check_arguments(node: exp.Expression) -> None:
    # SQLGlot also accepts raw SQL strings in expression slots. Only identifiers,
    # literals, numbered binds and the closed grammar below carry text.
    kind = type(node)
    for key, value in node.args.items():
        if value is None or type(value) is bool or isinstance(value, exp.Expression):
            continue
        if type(value) is list and all(isinstance(v, exp.Expression) for v in value):
            continue
        if kind is exp.DataType and key == "this" and type(value) is exp.DataType.Type:
            continue
        if type(value) is str and "\0" not in value:
            if value in _SYNTAX.get((kind, key), ()):
                continue
            if kind is exp.Identifier and key == "this" and value:
                continue
            if (
                kind is exp.Placeholder
                and key == "this"
                and re.fullmatch(r"[1-9][0-9]{0,2}", value)
            ):
                continue
            if (
                kind is exp.Literal
                and key == "this"
                and (node.is_string or re.fullmatch(r"[0-9]{1,19}(?:\.[0-9]+)?", value))
            ):
                continue
        raise ValueError("Unsupported generated DuckDB syntax")


def render(request: exp.Select, parameters: tuple[object, ...]) -> str:
    try:
        policy.parameters(parameters)
        for node in policy.expressions(request, compiled=True):
            _check_arguments(node)
        # The DuckDB generator preserves the original $n positions and reuse.
        return request.sql(
            dialect="duckdb",
            identify=True,
            comments=False,
            unsupported_level=ErrorLevel.RAISE,
        )
    except (SqlglotError, SnapshotReadError, TypeError, RecursionError):
        raise ValueError("Invalid generated DuckDB SELECT") from None


def _literal(value: object) -> str:
    if value is None:
        return "NULL"
    if type(value) is str:
        return "'" + value.replace("'", "''") + "'"
    if type(value) is bytes:
        return "from_hex('" + value.hex() + "')"
    if type(value) is bool:
        return "TRUE" if value else "FALSE"
    if type(value) in (int, float):
        number = repr(value)
        # DuckDB reads a bare decimal literal as fixed-point. Use the
        # scientific form for DOUBLE and avoid turning -$n into a comment.
        if type(value) is float and "e" not in number:
            number += "e0"
        return f"({number})" if number.startswith("-") else number
    raise ValueError("Invalid DuckDB parameter")


def display_sql(statement: Statement) -> str:
    try:
        policy.validate_statement(statement)
    except SnapshotReadError:
        raise ValueError("Invalid DuckDB display query") from None
    sql, values = statement.sql, statement.parameters
    if not values:
        return sql
    parts = []
    start = 0
    remaining = MAX_BYTES - len(sql.encode())
    for left, right, index in policy.bindings(DuckDB().tokenize(sql), len(values)):
        literal = _literal(values[index])
        remaining -= len(literal.encode()) - (right - left)
        if remaining < 0:
            raise ValueError("The DuckDB display query is too large")
        parts.extend((sql[start:left], literal))
        start = right
    parts.append(sql[start:])
    return "".join(parts)
