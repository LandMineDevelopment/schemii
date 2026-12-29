"""PostgreSQL expression facts for CHECK and default comparison."""

from __future__ import annotations

from pglast import ast, parse_sql
from pglast.parser import ParseError, scan
from pglast.visitors import Visitor

from schemii.common.backends.design import DesignColumn

from .type_changes import literal_type, scalar_name

_PREFIX = "SELECT ("


def parse_expression(source: str) -> ast.Node:
    """Extract one value, refusing to discard trailing clauses or other targets."""
    try:
        # Keep deeply chained operators away from the native tree builder.
        # A long single literal still costs one token.
        if len(source) > 8192 and len(scan(source)) > 4096:
            raise ValueError("Expression is too complex to compare")
        statements = parse_sql(f"{_PREFIX}{source})")
    except (ParseError, RecursionError) as error:
        raise ValueError("Cannot parse the PostgreSQL expression") from error
    if len(statements) == 1:
        statement = statements[0].stmt
        if (
            isinstance(statement, ast.SelectStmt)
            and len(statement.targetList or ()) == 1
            and not statement.targetList[0].name
            and not any(
                getattr(statement, key)
                for key in (
                    "fromClause",
                    "whereClause",
                    "withClause",
                    "intoClause",
                    "sortClause",
                    "groupClause",
                    "havingClause",
                    "limitCount",
                    "limitOffset",
                    "windowClause",
                    "lockingClause",
                    "larg",
                    "rarg",
                )
            )
        ):
            return statement.targetList[0].val
    raise ValueError("Expected a single PostgreSQL expression")


def matching_literal(node: ast.Node, declared: str) -> bool:
    if not isinstance(node, ast.A_Const):
        return False
    if declared == "text":
        return isinstance(node.val, ast.String)
    return declared == "numeric" and isinstance(node.val, (ast.Integer, ast.Float))


def typed_literal(node: ast.Node, declared: str, source: str) -> ast.Node:
    """Only a direct, unmodified cast of a matching constant may be implicit."""
    if not isinstance(node, ast.TypeCast) or not matching_literal(node.arg, declared):
        return node
    kind = node.typeName
    if kind.typmods or scalar_name(kind) != declared:
        return node
    # Parsing erases identifier quotes. A quoted, unqualified name can
    # refer to a user domain. Only fold a plain token or a catalog type.
    if len(kind.names) == 1:
        start = (kind.location or 0) - len(_PREFIX)
        if start < 0 or source[start : start + len(declared)].lower() != declared:
            return node
    return node.arg


def same_default(old: DesignColumn, new: DesignColumn) -> bool:
    left, right = old.default_expression, new.default_expression
    if left == right:
        return True
    if (
        left is None
        or right is None
        or any(literal_type(column.data_type) != "text" for column in (old, new))
    ):
        return False
    try:
        a = typed_literal(parse_expression(left), "text", left)
        b = typed_literal(parse_expression(right), "text", right)
    except ValueError:
        return False
    return matching_literal(a, "text") and a == b


class _SequenceCalls(Visitor):
    found = False

    def visit_FuncCall(self, ancestors, node):
        if node.funcname[-1].sval == "nextval":
            self.found = True


def uses_sequence(default: str) -> bool:
    calls = _SequenceCalls()
    calls(parse_expression(default))
    return calls.found
