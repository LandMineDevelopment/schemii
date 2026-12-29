"""Conservative comparison of PostgreSQL CHECK expressions."""

from __future__ import annotations

from functools import cache
from typing import Callable, Mapping

from pglast import ast
from pglast.enums import A_Expr_Kind

from .expressions import matching_literal, parse_expression, typed_literal
from .type_changes import literal_type


def _normalize(
    node: object,
    source: str,
    column_type: Callable[[object], str | None],
    depth: int = 0,
) -> None:
    # The parser already removes redundant parentheses. Walk its fresh tree
    # bottom-up, visiting every node once without copying its descendants.
    if depth > 128:
        raise ValueError("CHECK expression is too deeply nested to compare")
    if isinstance(node, tuple):
        for item in node:
            _normalize(item, source, column_type, depth + 1)
    if not isinstance(node, ast.Node):
        return
    for field in node:
        _normalize(getattr(node, field), source, column_type, depth + 1)

    if not isinstance(node, ast.A_Expr) or len(node.name or ()) != 1:
        return
    operator = node.name[0].sval
    left, right = node.lexpr, node.rexpr
    declared = column_type(left)
    if node.kind == A_Expr_Kind.AEXPR_OP and operator in {
        "=",
        "<>",
        "<",
        "<=",
        ">",
        ">=",
    }:
        if declared:
            node.rexpr = typed_literal(right, declared, source)
        elif other := column_type(right):
            node.lexpr = typed_literal(left, other, source)
    elif declared and node.kind == A_Expr_Kind.AEXPR_IN:
        node.rexpr = tuple(typed_literal(item, declared, source) for item in right)
    elif (
        declared
        and node.kind == A_Expr_Kind.AEXPR_OP_ANY
        and operator == "="
        and isinstance(right, ast.A_ArrayExpr)
        and right.elements
    ):
        values = tuple(typed_literal(item, declared, source) for item in right.elements)
        if all(matching_literal(item, declared) for item in values):
            node.kind = A_Expr_Kind.AEXPR_IN
            node.rexpr = values


def equivalent_check_expressions(
    left: str, right: str, column_types: Mapping[str, str]
) -> bool:
    if left == right:
        return True
    # Bound parsing and comparison of differing saved expressions. Retain a
    # visible difference whenever equivalence cannot be established cheaply.
    if max(len(left), len(right)) > 32_768:
        return False

    # Parse each referenced declaration at most once per comparison, even
    # for very wide tables. Nothing from a saved design outlives this call.
    resolve = cache(literal_type)

    def column_type(column: object) -> str | None:
        if not isinstance(column, ast.ColumnRef) or len(column.fields) != 1:
            return None
        field = column.fields[0]
        if not isinstance(field, ast.String) or field.sval is None:
            return None
        declaration = column_types.get(field.sval)
        return resolve(declaration) if declaration else None

    try:
        a, b = parse_expression(left), parse_expression(right)
        _normalize(a, left, column_type)
        _normalize(b, right, column_type)
        return a == b
    except (ValueError, RecursionError):
        return False
