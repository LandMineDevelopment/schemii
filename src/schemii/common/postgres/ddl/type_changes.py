"""Conservative PostgreSQL column-type change classification.

Only changes that preserve every value by construction are authorized without a
reviewed ``USING`` expression.  PostgreSQL may support more assignment casts,
but accepting those here would make the migration result depend on the current
rows instead of the reviewed schema contract.
"""

from __future__ import annotations

from dataclasses import dataclass

from pglast import ast, parse_sql
from pglast.parser import ParseError

from schemii.common.backends.ddl import TypeChangeDecision


@dataclass(frozen=True, slots=True)
class _ParsedType:
    family: str
    variant: str
    modifiers: tuple[int, ...] = ()


_INTEGER_RANKS = {"int2": 0, "int4": 1, "int8": 2}
_FLOAT_RANKS = {"float4": 0, "float8": 1}


def _declaration(source: str) -> ast.TypeName | None:
    """Use column grammar, including typmods, dimensions and folded identifiers."""
    try:
        statements = parse_sql(f"CREATE TABLE t (c {source})")
    except (ParseError, RecursionError):
        return None
    if len(statements) != 1 or len(statements[0].stmt.tableElts or ()) != 1:
        return None
    column = statements[0].stmt.tableElts[0]
    if (
        column.constraints
        or column.collClause
        or column.compression
        or column.storage_name
    ):
        return None
    return column.typeName


def scalar_name(kind: ast.TypeName) -> str | None:
    names = tuple(part.sval for part in kind.names or ())
    if (
        not names
        or names[:-1] not in ((), ("pg_catalog",))
        or kind.arrayBounds
        or kind.setof
    ):
        return None
    return names[-1]


def _builtin(kind: ast.TypeName | None, source: str) -> _ParsedType | None:
    # A quoted, unqualified custom type can have the spelling of a catalog
    # alias. Don't use that spelling to authorize a widening conversion.
    if kind is None or (len(kind.names) == 1 and '"' in source):
        return None
    name = scalar_name(kind)
    if not name:
        return None
    modifiers: list[int] = []
    for arg in kind.typmods or ():
        if (
            not isinstance(arg, ast.A_Const)
            or not isinstance(arg.val, ast.Integer)
            or arg.val.ival is None
        ):
            return None
        modifiers.append(arg.val.ival)
    if not modifiers:
        if name in _INTEGER_RANKS:
            return _ParsedType("integer", str(_INTEGER_RANKS[name]))
        if name in _FLOAT_RANKS:
            return _ParsedType("float", str(_FLOAT_RANKS[name]))
        if name == "bool":
            return _ParsedType("boolean", name)
        if name == "text":
            return _ParsedType("string", name)
    if (
        name == "varchar"
        and len(modifiers) <= 1
        and (not modifiers or modifiers[0] > 0)
    ):
        return _ParsedType("string", name, tuple(modifiers))
    if (
        name == "numeric"
        and len(modifiers) <= 2
        and (not modifiers or modifiers[0] > 0)
    ):
        if len(modifiers) == 1:
            modifiers.append(0)
        return _ParsedType("numeric", name, tuple(modifiers))
    if (
        name in {"timestamp", "timestamptz", "time", "timetz"}
        and len(modifiers) <= 1
        and (not modifiers or 0 <= modifiers[0] <= 6)
    ):
        return _ParsedType(name.removesuffix("tz"), name, tuple(modifiers))
    return None


def literal_type(declaration: str) -> str | None:
    """Limit implicit literal coercion to positively identified scalar types."""
    kind = _builtin(_declaration(declaration), declaration)
    if kind is not None and kind.variant in {"text", "numeric"}:
        return kind.variant
    return None


def classify_type_change(before: str, after: str) -> TypeChangeDecision:
    """Classify whether a direct ``ALTER COLUMN TYPE`` is value-preserving."""

    if before == after:
        return TypeChangeDecision("equivalent", "The type declarations are identical")

    source = _declaration(before)
    target = _declaration(after)
    if source is not None and source == target:
        return TypeChangeDecision("equivalent", "The parsed type declarations match")

    old = _builtin(source, before)
    new = _builtin(target, after)
    if old is None or new is None:
        return TypeChangeDecision(
            "blocked",
            "The conversion is not in Schemii's value-preserving type map",
        )
    if old == new:
        return TypeChangeDecision(
            "equivalent", "The declarations are PostgreSQL aliases"
        )

    if old.family == new.family == "integer":
        if int(new.variant) > int(old.variant):
            return TypeChangeDecision("safe", "The integer range only increases")
    elif old.family == new.family == "float":
        if int(new.variant) > int(old.variant):
            return TypeChangeDecision(
                "safe", "The floating-point precision only increases"
            )
    elif old.family == new.family == "string":
        if new.variant == "text":
            return TypeChangeDecision("safe", "The target has no length limit")
        if old.variant == "text":
            if not new.modifiers:
                return TypeChangeDecision("safe", "The target has no length limit")
        elif not new.modifiers:
            return TypeChangeDecision("safe", "The target removes the length limit")
        elif old.modifiers and new.modifiers[0] >= old.modifiers[0]:
            return TypeChangeDecision("safe", "The character limit only increases")
    elif old.family == new.family == "numeric":
        if not new.modifiers:
            return TypeChangeDecision(
                "safe", "The target removes precision and scale limits"
            )
        if old.modifiers:
            old_precision, old_scale = old.modifiers
            new_precision, new_scale = new.modifiers
            if (
                new_scale >= old_scale
                and new_precision - new_scale >= old_precision - old_scale
            ):
                return TypeChangeDecision(
                    "safe",
                    "The target preserves both integral digits and fractional scale",
                )
    elif old.family == new.family and old.family in {"timestamp", "time"}:
        # The catalog distinguishes an omitted typmod from an explicit (6).
        # Both retain six fractional digits when converting existing values.
        if old.variant == new.variant and (new.modifiers or (6,)) >= (
            old.modifiers or (6,)
        ):
            return TypeChangeDecision("safe", "The target preserves temporal precision")

    return TypeChangeDecision(
        "blocked",
        "The conversion can narrow, reinterpret, or reject existing values",
    )
