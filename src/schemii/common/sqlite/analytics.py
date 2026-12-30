"""The generated SQLite expression vocabulary and its native functions."""

from __future__ import annotations

from collections.abc import Callable
from fractions import Fraction
from math import isfinite
import operator
from typing import TYPE_CHECKING

from sqlglot import exp
from sqlglot.dialects.sqlite import SQLite
from sqlglot.errors import ErrorLevel

from schemii.common.backends.files import MAX_COLUMNS

from . import calendar

if TYPE_CHECKING:
    import sqlite3


def _number(value):
    if type(value) is int or value is None:
        return value
    if type(value) is float and isfinite(value) and abs(value) < 2**53:
        return value
    raise ValueError("Expected a representable SQLite number")


def _fraction(value) -> Fraction:
    # Work with the decimal spelling of a finite REAL. Validate the result
    # before handing it back to SQLite, which otherwise promotes overflow to REAL.
    return Fraction(value) if type(value) is int else Fraction(str(_number(value)))


def _result(value: Fraction) -> int | float:
    if value.denominator == 1:
        if -(2**63) <= value.numerator < 2**63:
            return value.numerator
    else:
        real = float(value)
        if _fraction(real) == value:
            return real
    raise ValueError("The calculation would lose precision")


def _operation(operation):
    def calculate(left, right):
        if left is None or right is None:
            return None
        if operation is operator.truediv and right == 0:
            return None
        return _result(operation(_fraction(left), _fraction(right)))

    return calculate


def _aggregate_quotient(quotient: Fraction) -> int | float:
    """Only the final quotient of aggregates may use binary64 approximation."""
    if quotient.denominator == 1:
        return _result(quotient)
    real = _number(float(quotient))
    if real == 0:
        raise ValueError("The measure ratio is too small to represent")
    return real


def _measure_ratio(left, right):
    if left is None or right is None or right == 0:
        return None
    return _aggregate_quotient(_fraction(left) / _fraction(right))


class _Sum:
    """Constant state for both grouped and running totals. Ignore NULLs."""

    def __init__(self):
        self.total = Fraction()
        self.count = 0

    def step(self, value):
        if value is not None:
            self.total += _fraction(value)
            self.count += 1

    def inverse(self, value):
        if value is not None:
            self.total -= _fraction(value)
            self.count -= 1

    def value(self):
        return _result(self.total) if self.count else None

    finalize = value


class _Average(_Sum):
    def finalize(self):
        return _aggregate_quotient(self.total / self.count) if self.count else None


_SCALARS: dict[str, tuple[int, Callable]] = {
    "schemii_bucket": (5, calendar.bucket),
    "schemii_previous": (4, calendar.previous),
    "schemii_number": (1, _number),
    "schemii_add": (2, _operation(operator.add)),
    "schemii_sub": (2, _operation(operator.sub)),
    "schemii_mul": (2, _operation(operator.mul)),
    "schemii_div": (2, _operation(operator.truediv)),
    "schemii_measure_ratio": (2, _measure_ratio),
    "schemii_lower": (1, lambda text: None if text is None else text.lower()),
}
FUNCTIONS = {
    *_SCALARS,
    "schemii_sum",
    "schemii_avg",
    "count",
    "min",
    "max",
    "instr",
    "coalesce",
    "nullif",
}


def install_functions(connection: sqlite3.Connection) -> None:
    for name, (arity, function) in _SCALARS.items():
        connection.create_function(name, arity, function, deterministic=True)
    connection.create_aggregate("schemii_avg", 1, _Average)
    getattr(connection, "create_window_function")("schemii_sum", 1, _Sum)


class Bucket(exp.Expression):
    arg_types = dict(this=True, encoding=True, unit=True, zone=True, week_start=True)


class Previous(exp.Expression):
    arg_types = dict(this=True, unit=True, prior_year=True, week_start=True)


class Number(exp.Expression):
    pass


class MeasureRatio(exp.Binary):
    pass


# Accept only the slots emitted by the analytical builders. SQLGlot also
# accepts raw strings and expression-valued syntax tokens in many of them.
# Neither is safe just because the enclosing node is an allowed class.
_CHILDREN = {
    exp.Select: "expressions from_ joins where group order limit offset distinct with_",
    exp.With: "expressions",
    exp.CTE: "this alias",
    exp.From: "this",
    exp.Join: "this on",
    exp.Table: "this db alias",
    exp.TableAlias: "this",
    exp.Subquery: "this alias",
    exp.Column: "this table",
    exp.Alias: "this alias",
    exp.Identifier: "",
    exp.Placeholder: "",
    exp.Literal: "",
    exp.DataType: "",
    exp.Star: "",
    exp.Null: "",
    exp.Exists: "this",
    exp.Where: "this",
    exp.Not: "this",
    exp.Paren: "this",
    exp.In: "this expressions",
    exp.Group: "expressions",
    exp.Order: "expressions",
    exp.Ordered: "this",
    exp.Limit: "expression",
    exp.Offset: "expression",
    exp.Distinct: "expressions",
    exp.Window: "this partition_by order spec",
    exp.WindowSpec: "",
    exp.Cast: "this to",
    exp.Case: "ifs",
    exp.If: "this true",
    exp.Coalesce: "this expressions",
    exp.Lower: "this",
    exp.StrPosition: "this substr",
    exp.Count: "this",
    exp.Avg: "this",
    exp.Sum: "this",
    exp.Min: "this",
    exp.Max: "this",
    Bucket: "this",
    Previous: "this",
    Number: "this",
    **{
        op: "this expression"
        for op in (
            exp.And,
            exp.Or,
            exp.Is,
            exp.EQ,
            exp.NEQ,
            exp.NullSafeEQ,
            exp.LT,
            exp.LTE,
            exp.GT,
            exp.GTE,
            exp.Nullif,
            exp.Filter,
            exp.Add,
            exp.Sub,
            exp.Mul,
            exp.Div,
            MeasureRatio,
        )
    },
}
_BOOLEAN = {
    exp.Identifier: {"quoted"},
    exp.Count: {"big_int"},
    exp.Ordered: {"nulls_first", "desc"},
    exp.Div: {"typed"},
}
_FRAME = dict(kind="ROWS", start="UNBOUNDED", start_side="PRECEDING", end="CURRENT ROW")


def _token(node: exp.Expression, key: str, value: object) -> bool:
    kind = type(node)
    if key in _BOOLEAN.get(kind, ()):
        return type(value) is bool
    if kind is exp.Identifier:
        return (
            key == "this"
            and type(value) is str
            and 0 < len(value) <= 8192
            and "\0" not in value
        )
    if kind is exp.Placeholder:
        return key == "this" and type(value) is str
    if kind is exp.Literal:
        if key == "is_string":
            return value is False
        return (
            key == "this"
            and type(value) is str
            and (
                value == "100.0"
                or len(value) <= 19
                and value.isascii()
                and value.isdecimal()
                and int(value) < 2**63
            )
        )
    if kind is exp.DataType:
        return (
            key == "nested"
            and value is False
            or key == "this"
            and value in (exp.DataType.Type.TEXT, exp.DataType.Type.DATE)
            and type(value) is exp.DataType.Type
        )
    if kind is exp.Join:
        return type(value) is str and (
            key == "side"
            and value == "LEFT"
            or key == "kind"
            and value in ("INNER", "CROSS")
        )
    if kind is exp.Count:
        return key == "expressions" and type(value) is list and not value
    if kind is exp.WindowSpec:
        return type(value) is str and _FRAME.get(key) == value
    if kind in (Bucket, Previous):
        return key in node.arg_types and key != "this"
    return False


def _check(node: exp.Expression, parent: exp.Expression | None) -> None:
    kind = type(node)
    if kind is Bucket or kind is Previous:
        args = node.args
        calendar.validate_period(args.get("unit"), args.get("week_start"))
        if kind is Bucket:
            calendar.validate_zone(args.get("zone"))
            if type(args.get("encoding")) is not str or args["encoding"] not in (
                "date",
                "naive",
                "utc",
            ):
                raise ValueError("Invalid SQLite calendar encoding")
        elif type(args.get("prior_year")) is not bool:
            raise ValueError("Invalid period comparison")
    elif kind is exp.Star and type(parent) is not exp.Count:
        raise ValueError("Select individual SQLite columns")
    elif kind is exp.Select and not 1 <= len(node.expressions) <= MAX_COLUMNS:
        raise ValueError(f"Select between 1 and {MAX_COLUMNS} SQLite columns")
    elif kind in (exp.Limit, exp.Offset):
        count = node.expression
        if type(count) is not exp.Literal or not count.is_int:
            raise ValueError("SQLite page bounds must be integers")
    elif kind is exp.Table and (
        type(node.this) is not exp.Identifier
        or node.args.get("db") is not None
        and (type(node.args["db"]) is not exp.Identifier or node.db != "main")
    ):
        raise ValueError("Use a table from the SQLite main namespace")
    elif kind is exp.Join and (
        (node.args.get("side"), node.args.get("kind"))
        not in {("LEFT", None), (None, "INNER"), (None, "CROSS")}
        or (node.args.get("on") is None) != (node.args.get("kind") == "CROSS")
    ):
        raise ValueError("Unsupported SQLite join")
    elif kind is exp.Window and (
        type(node.this) is not exp.Sum
        or type(node.args.get("spec")) is not exp.WindowSpec
        or node.args["spec"].args != _FRAME
        or type(node.args.get("order")) is not exp.Order
    ):
        raise ValueError("Only running SQLite totals are supported")
    elif kind is exp.Cast and (
        type(node.args.get("to")) is not exp.DataType
        or node.to.this == exp.DataType.Type.DATE
        and type(node.this) is not exp.Placeholder
    ):
        raise ValueError("SQLite date casts require a bound ISO date")


def _review(query: exp.Select) -> None:
    # Bound even malformed/cyclic input before SQLGlot copies the tree.
    pending: list[tuple[exp.Expression, exp.Expression | None, int]] = [
        (query, None, 0)
    ]
    remaining = 2048
    while pending:
        node, parent, depth = pending.pop()
        remaining -= 1
        if depth > 32 or remaining < 0:
            raise ValueError("The SQLite query is too complex")
        kind = type(node)
        if kind not in _CHILDREN:
            raise ValueError("Unsupported generated SQLite expression")
        if any(
            required and node.args.get(key) is None
            for key, required in node.arg_types.items()
        ):
            raise ValueError("Incomplete generated SQLite expression")
        slots = _CHILDREN[kind].split()
        for key, value in node.args.items():
            if value is None:
                continue
            if key not in slots:
                if not _token(node, key, value):
                    raise ValueError(
                        "Unexpected SQL fragment in generated SQLite query"
                    )
                continue
            if key in ("expressions", "joins", "ifs", "partition_by"):
                if type(value) is not list or len(value) > remaining:
                    raise ValueError("Invalid SQLite expression list")
                children = value
            else:
                children = [value]
            for child in children:
                if type(child) not in _CHILDREN:
                    raise ValueError("Unsupported generated SQLite expression")
                pending.append((child, node, depth + 1))
        _check(node, parent)


class _Bindings(SQLite.Generator):
    def __init__(self, parameters: tuple[object, ...], *, generated: bool):
        super().__init__(
            dialect=SQLite(),
            unsupported_level=ErrorLevel.RAISE,
            identify=generated,
            comments=False,
        )
        self.parameters = parameters
        self.required = {str(i) for i in range(1, len(parameters) + 1)}
        self.seen: set[str] = set()

    def placeholder_sql(self, expression: exp.Placeholder) -> str:
        index = expression.this
        if type(index) is not str or index not in self.required:
            raise ValueError("Invalid generated parameter")
        self.seen.add(index)
        return f"?{index}"


class _Generator(_Bindings):
    """Render checked operations without SQLite's implicit numeric coercion."""

    TRANSFORMS = {
        **SQLite.Generator.TRANSFORMS,
        exp.Add: lambda self, e: self.func("schemii_add", e.this, e.expression),
        exp.Sub: lambda self, e: self.func("schemii_sub", e.this, e.expression),
        exp.Mul: lambda self, e: self.func("schemii_mul", e.this, e.expression),
        exp.Div: lambda self, e: self.func("schemii_div", e.this, e.expression),
        MeasureRatio: lambda self, e: self.func("schemii_measure_ratio", e.this, e.expression),
        exp.Sum: lambda self, e: self.func("schemii_sum", e.this),
        exp.Avg: lambda self, e: self.func("schemii_avg", e.this),
        exp.Lower: lambda self, e: self.func("schemii_lower", e.this),
        Number: lambda self, e: self.func("schemii_number", e.this),
    }

    def cast_sql(self, expression: exp.Cast, safe_prefix: str | None = None) -> str:
        if expression.to.this == exp.DataType.Type.DATE:
            placeholder = expression.this
            sql = self.placeholder_sql(placeholder)
            calendar.iso_date(self.parameters[int(placeholder.this) - 1])
            return sql
        return super().cast_sql(expression, safe_prefix)

    def bucket_sql(self, expression: Bucket) -> str:
        return self.func(
            "schemii_bucket",
            expression.this,
            *(
                exp.Literal.string(expression.args[key])
                for key in ("encoding", "unit", "zone", "week_start")
            ),
        )

    def previous_sql(self, expression: Previous) -> str:
        args = expression.args
        return self.func(
            "schemii_previous",
            expression.this,
            exp.Literal.string(args["unit"]),
            exp.Literal.number(int(args["prior_year"])),
            exp.Literal.string(args["week_start"]),
        )


def render(
    query: exp.Select, parameters: tuple[object, ...], *, generated: bool
) -> str:
    if generated:
        _review(query)
    else:
        if query.find(exp.AtTimeZone, exp.DateTrunc, exp.TimestampTrunc):
            raise ValueError("SQLite requires a supported calendar expression")
        for cast in query.find_all(exp.Cast):
            if cast.to.this in (
                exp.DataType.Type.DECIMAL,
                exp.DataType.Type.BIGDECIMAL,
            ):
                raise ValueError("SQLite cannot guarantee exact decimal precision")
    generator = (_Generator if generated else _Bindings)(
        parameters, generated=generated
    )
    sql = generator.generate(query)
    if generator.required != generator.seen:
        raise ValueError("Unused generated parameter")
    return sql
