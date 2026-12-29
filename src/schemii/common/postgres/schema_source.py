"""Reusable PostgreSQL source normalization for desired-schema consumers."""

from __future__ import annotations

from dataclasses import dataclass
from itertools import pairwise

from pglast import ast, parse_sql, scan
from pglast.enums import ConstrType, SortByDir, SortByNulls
from pglast.parser import ParseError
from pglast.stream import RawStream
from pglast.visitors import Visitor


class SchemaSourceError(ValueError):
    """A catalog definition cannot be represented by the shared design model."""


class UnsupportedModifier(SchemaSourceError):
    """Dropping this modifier would change the meaning of exported SQL."""


def _constraint_tokens(definition: str) -> list[str]:
    """Recognize modifiers even when newer syntax exceeds the bundled parser."""
    try:
        return [
            token.name
            for token in scan(definition)
            if token.name not in {"C_COMMENT", "SQL_COMMENT"}
        ]
    except ParseError as error:
        raise SchemaSourceError(
            "The PostgreSQL constraint could not be read"
        ) from error


def validate_key_source(definition: str) -> None:
    """pg_get_constraintdef places the null policy before the key columns."""
    if "DISTINCT" in definition.upper() and _constraint_tokens(definition)[:4] == [
        "UNIQUE",
        "NULLS_P",
        "NOT",
        "DISTINCT",
    ]:
        raise UnsupportedModifier(
            "The design cannot preserve UNIQUE NULLS NOT DISTINCT"
        )


@dataclass(frozen=True, slots=True)
class IndexSource:
    """A target-independent index contract derived from pg_get_indexdef output."""

    name: str
    table: str
    method: str
    unique: bool
    columns: tuple[str, ...]
    included_columns: tuple[str, ...]
    expression: str | None
    predicate: str | None


def is_cte_reference(ancestors, node: ast.RangeVar) -> bool:
    """Scope CTEs to their SELECT, including only earlier siblings in a nonrecursive WITH."""
    if node.schemaname:
        return False
    enclosing = None
    while ancestors:
        parent = ancestors.node
        if isinstance(parent, ast.CommonTableExpr):
            enclosing = parent
        elif isinstance(parent, ast.SelectStmt) and parent.withClause:
            clause = parent.withClause
            for cte in clause.ctes:
                if not clause.recursive and cte is enclosing:
                    break
                if cte.ctename == node.relname:
                    return True
        ancestors = ancestors.parent
    return False


def _bound_name(kind: str, literal: str | None) -> tuple[str, ...] | None:
    """Accept parsed names only. Numeric OIDs and computed names are not portable."""
    if not literal or len(literal) > 512:
        return None
    try:
        tokens = [t.name for t in scan(literal)]
        if kind == "regtype":
            while tokens[-2:] == ["ASCII_91", "ASCII_93"]:
                del tokens[-2:]
        # Forbid extra clauses, aliases, comments and casts inside the literal.
        if len(tokens) not in (1, 3, 5) or any(t != "ASCII_46" for t in tokens[1::2]):
            return None
        if kind == "regtype":
            column = parse_sql(f"CREATE TABLE t (c {literal})")[0].stmt.tableElts[0]
            return tuple(part.sval for part in column.typeName.names)
        relation = parse_sql(f"SELECT * FROM {literal}")[0].stmt.fromClause[0]
        if isinstance(relation, ast.RangeVar):
            parts = relation.catalogname, relation.schemaname, relation.relname
            return tuple(part for part in parts if part is not None)
    except (ParseError, RecursionError):
        pass
    return None


class SourceReferences(Visitor):
    def __init__(self) -> None:
        self.types: set[tuple[str, ...]] = set()
        self.relations: set[tuple[str, ...]] = set()
        self.unsupported: set[str] = set()

    def _binding(self, names, arg):
        parts = tuple(part.sval for part in names or ())
        if not parts or parts[:-1] not in ((), ("pg_catalog",)):
            return
        kind = parts[-1]
        if kind not in {"regclass", "regtype"}:
            return
        if isinstance(arg, ast.A_Const) and arg.isnull:
            return
        value = arg.val if isinstance(arg, ast.A_Const) else None
        name = _bound_name(kind, value.sval if isinstance(value, ast.String) else None)
        if name is None:
            self.unsupported.add(kind)
        elif kind == "regclass":
            self.relations.add(name)
        else:
            self.types.add(name)

    def visit_TypeCast(self, ancestors, node):
        self._binding(
            node.typeName.names, None if node.typeName.arrayBounds else node.arg
        )

    def visit_FuncCall(self, ancestors, node):
        if len(node.args or ()) == 1:
            self._binding(node.funcname, node.args[0])

    def visit_TypeName(self, ancestors, node):
        if node.names:
            self.types.add(tuple(part.sval for part in node.names))


class ViewReads(SourceReferences):
    """Find possible reads, including implicit join keys and whole rows."""

    def __init__(self, namespace: str | None) -> None:
        super().__init__()
        self.namespace = namespace
        self.sources: set[tuple[str, str]] = set()
        self.columns: dict[str, set[str]] = {}
        self.whole: set[str] = set()

    def visit_RangeVar(self, ancestors, node):
        if is_cte_reference(ancestors, node):
            return
        parts = (node.catalogname, node.schemaname, node.relname)
        self.relations.add(tuple(part for part in parts if part is not None))
        if node.schemaname in (None, self.namespace):
            alias = node.alias.aliasname if node.alias else node.relname
            self.sources.add((node.relname, alias))
            if node.alias and node.alias.colnames:
                self.whole.add(alias)

    def visit_ColumnRef(self, ancestors, node):
        *prefix, field = node.fields
        owner = prefix[-1].sval if prefix else ""
        if isinstance(field, ast.A_Star):
            self.whole.add(owner)
        else:
            self.columns.setdefault(owner, set()).add(field.sval)

    def visit_JoinExpr(self, ancestors, node):
        if node.isNatural or node.alias:
            self.whole.add("")
        for field in node.usingClause or ():
            self.columns.setdefault("", set()).add(field.sval)

    def reads(self, alias: str, column: str, *, whole_rows: bool = True) -> bool:
        # Unqualified reads may resolve to any matching source. A reference
        # to the source alias itself can consume the whole composite row.
        bare = self.columns.get("", set())
        return (
            (whole_rows and ("" in self.whole or alias in self.whole or alias in bare))
            or column in bare
            or column in self.columns.get(alias, set())
        )


def physical_relations(definition: str, namespace: str | None) -> ViewReads:
    """Collect physical sources, aliases, columns and casts in the same scope."""
    statements = parse_sql(definition)
    if len(statements) != 1 or not isinstance(statements[0].stmt, ast.SelectStmt):
        raise SchemaSourceError("Expected one PostgreSQL SELECT query")
    reads = ViewReads(namespace)
    reads(statements)
    return reads


def _fragment(source: str, *, default: bool = False) -> None:
    """A fragment cannot close its container or hide the surrounding SQL."""
    if "\x00" in source:
        raise SchemaSourceError("PostgreSQL fragments cannot contain a null byte")
    # Keep the same bound as default comparison before building the native tree.
    long_default = default and len(source) > 8192
    if not long_default and not any(
        char in source for char in (";", "--", "/*", "(", ")")
    ):
        return
    try:
        tokens = scan(source)
    except ParseError as error:
        raise SchemaSourceError("Invalid PostgreSQL fragment") from error
    if long_default and len(tokens) > 4096:
        raise SchemaSourceError("The PostgreSQL fragment is too complex to validate")
    depth = 0
    for token in tokens:
        if token.name in {"ASCII_59", "SQL_COMMENT", "C_COMMENT"}:
            raise SchemaSourceError("Unexpected statement boundary or comment")
        if token.name == "ASCII_40":
            depth += 1
        elif token.name == "ASCII_41":
            depth -= 1
            if depth < 0:
                break
    if depth:
        raise SchemaSourceError("Unbalanced parentheses in PostgreSQL fragment")


class _DefaultExpression(Visitor):
    def visit_ColumnRef(self, ancestors, node):
        raise SchemaSourceError("A column default cannot reference a column")

    def visit_SubLink(self, ancestors, node):
        raise SchemaSourceError("A column default cannot contain a subquery")


def validate_column_source(
    declaration: str, default: str | None, identity: bool
) -> SourceReferences:
    """Require exactly the authored type and optional DEFAULT in column grammar."""
    _fragment(declaration)
    suffix = ""
    if default is not None:
        _fragment(default, default=True)
        suffix = f" DEFAULT {default.strip()}"
    try:
        statements = parse_sql(f"CREATE TABLE t (c {declaration.strip()}{suffix})")
    except (ParseError, RecursionError) as error:
        raise SchemaSourceError("Invalid PostgreSQL data type or default") from error
    if len(statements) != 1 or not isinstance(statements[0].stmt, ast.CreateStmt):
        raise SchemaSourceError("Expected one column definition")
    columns = statements[0].stmt.tableElts
    if len(columns) != 1:
        raise SchemaSourceError("A type or default cannot add columns or constraints")
    column = columns[0]
    constraints = column.constraints or ()
    expected = (ConstrType.CONSTR_DEFAULT,) if default is not None else ()
    if (
        column.collClause
        or column.compression
        or column.storage_name
        or column.typeName.setof
        or tuple(c.contype for c in constraints) != expected
        or any(c.conname for c in constraints)
    ):
        raise SchemaSourceError("Expected only a data type and optional default")
    if constraints:
        _DefaultExpression()(constraints[0].raw_expr)
    if identity:
        kind = column.typeName
        names = tuple(part.sval for part in kind.names or ())
        if (
            not names
            or names[:-1] not in ((), ("pg_catalog",))
            or names[-1] not in {"int2", "int4", "int8"}
            or kind.arrayBounds
            or kind.typmods
        ):
            raise SchemaSourceError("Identity requires smallint, integer or bigint")
    references = SourceReferences()
    references(column)
    return references


class _ExpressionColumns(SourceReferences):
    def __init__(self, table: str, available: set[str]) -> None:
        super().__init__()
        self.table = table
        self.available = available
        self.names: set[str] = set()

    def _add(self, name: str) -> None:
        if name not in self.available:
            raise SchemaSourceError(f'Unknown column "{name}" on table "{self.table}"')
        self.names.add(name)

    def visit_ColumnRef(self, ancestors, node):
        *qualifiers, column = node.fields
        if qualifiers and qualifiers[-1].sval != self.table:
            raise SchemaSourceError(
                f'Unknown table "{qualifiers[-1].sval}" in expression'
            )
        if isinstance(column, ast.A_Star):
            return
        # A bare relation name can denote the whole row. PostgreSQL also
        # permits its tableoid system column in CHECK and generated expressions.
        if column.sval == "tableoid" or (
            not qualifiers
            and column.sval == self.table
            and self.table not in self.available
        ):
            return
        self._add(column.sval)

    def visit_IndexElem(self, ancestors, node):
        if node.name:
            self._add(node.name)

    def visit_SubLink(self, ancestors, node):
        raise SchemaSourceError("Subqueries are not allowed in table expressions")


def expression_column_names(
    expression: str,
    table: str,
    available: set[str],
    *,
    index_keys: bool = False,
    references: SourceReferences | None = None,
) -> set[str]:
    """Resolve source columns, including ordered keys and operator classes."""
    _fragment(expression)
    source = (
        f"CREATE INDEX ON t ({expression})" if index_keys else f"SELECT ({expression})"
    )
    try:
        statements = parse_sql(source)
    except (ParseError, RecursionError) as error:
        raise SchemaSourceError(
            "The PostgreSQL expression could not be parsed"
        ) from error
    if len(statements) != 1:
        raise SchemaSourceError("Enter a single PostgreSQL expression")
    columns = _ExpressionColumns(table, available)
    columns(statements)
    if references is not None:
        references.types.update(columns.types)
        references.relations.update(columns.relations)
        references.unsupported.update(columns.unsupported)
    return columns.names


def check_expression(definition: str) -> str:
    """Extract only the condition from pg_get_constraintdef CHECK output."""

    # PostgreSQL 18 can append NOT ENFORCED, which older parsers reject.
    if "INHERIT" in definition.upper() and ("NO", "INHERIT") in pairwise(
        _constraint_tokens(definition)
    ):
        raise UnsupportedModifier("The design cannot preserve NO INHERIT on this check")
    try:
        statement = parse_sql(
            f"ALTER TABLE schemii_import ADD CONSTRAINT schemii_import {definition}"
        )[0].stmt
    except (ParseError, IndexError) as error:
        raise SchemaSourceError(
            "The PostgreSQL check constraint could not be parsed"
        ) from error
    if not isinstance(statement, ast.AlterTableStmt) or len(statement.cmds or ()) != 1:
        raise SchemaSourceError("The PostgreSQL check constraint is not supported")
    constraint = statement.cmds[0].def_
    if (
        not isinstance(constraint, ast.Constraint)
        or constraint.contype != ConstrType.CONSTR_CHECK
        or constraint.raw_expr is None
    ):
        raise SchemaSourceError("The PostgreSQL definition is not a CHECK constraint")
    return RawStream()(constraint.raw_expr).strip()


def index_source(definition: str) -> IndexSource:
    """Derive the subset of CREATE INDEX represented losslessly by DesignIndex."""

    try:
        statements = parse_sql(definition)
    except ParseError as error:
        raise SchemaSourceError(
            "The PostgreSQL index definition could not be parsed"
        ) from error
    if len(statements) != 1 or not isinstance(statements[0].stmt, ast.IndexStmt):
        raise SchemaSourceError(
            "The PostgreSQL definition is not one CREATE INDEX statement"
        )
    statement = statements[0].stmt
    if not statement.idxname or not statement.relation.relname:
        raise SchemaSourceError("The PostgreSQL index identity could not be derived")
    if statement.nulls_not_distinct:
        raise UnsupportedModifier(
            "The design cannot preserve NULLS NOT DISTINCT on this index"
        )
    if statement.options:
        raise SchemaSourceError(
            "Index storage parameters are not represented by the design index model"
        )
    if statement.tableSpace:
        raise SchemaSourceError(
            "Index tablespaces are not represented by the design index model"
        )

    parameters = tuple(statement.indexParams or ())
    included_parameters = tuple(statement.indexIncludingParams or ())
    simple = all(
        parameter.name
        and parameter.expr is None
        and not parameter.collation
        and not parameter.opclass
        and not parameter.opclassopts
        and parameter.ordering == SortByDir.SORTBY_DEFAULT
        and parameter.nulls_ordering == SortByNulls.SORTBY_NULLS_DEFAULT
        for parameter in parameters
    )
    columns = tuple(parameter.name for parameter in parameters) if simple else ()
    included_columns = tuple(parameter.name for parameter in included_parameters)
    if any(not name for name in included_columns):
        raise SchemaSourceError("INCLUDE index entries must be columns")
    expression = (
        None
        if simple
        else ", ".join(RawStream()(parameter).strip() for parameter in parameters)
    )
    predicate = (
        RawStream()(statement.whereClause).strip()
        if statement.whereClause is not None
        else None
    )
    return IndexSource(
        name=statement.idxname,
        table=statement.relation.relname,
        method=statement.accessMethod or "btree",
        unique=statement.unique,
        columns=columns,
        included_columns=included_columns,
        expression=expression,
        predicate=predicate,
    )


def target_independent_routine(definition: str, namespace: str) -> str:
    """Remove only the imported workspace namespace from a routine identity."""

    try:
        statements = parse_sql(definition)
    except ParseError as error:
        raise SchemaSourceError(
            "The PostgreSQL routine definition could not be parsed"
        ) from error
    if len(statements) != 1 or not isinstance(
        statements[0].stmt, ast.CreateFunctionStmt
    ):
        raise SchemaSourceError("The PostgreSQL routine definition is not supported")
    statement = statements[0].stmt
    names = tuple(statement.funcname or ())
    if len(names) == 2 and names[0].sval == namespace:
        statement.funcname = (names[1],)
    elif len(names) != 1:
        raise SchemaSourceError("The routine belongs to a different namespace")
    return RawStream()(statement).strip()


def target_independent_trigger(definition: str, namespace: str) -> str:
    """Remove the imported namespace from a trigger target and local function."""

    try:
        statements = parse_sql(definition)
    except ParseError as error:
        raise SchemaSourceError(
            "The PostgreSQL trigger definition could not be parsed"
        ) from error
    if len(statements) != 1 or not isinstance(statements[0].stmt, ast.CreateTrigStmt):
        raise SchemaSourceError("The PostgreSQL trigger definition is not supported")
    statement = statements[0].stmt
    if statement.relation.schemaname not in {None, namespace}:
        raise SchemaSourceError("The trigger belongs to a different namespace")
    statement.relation.schemaname = None
    names = tuple(statement.funcname or ())
    if len(names) == 2 and names[0].sval == namespace:
        statement.funcname = (names[1],)
    return RawStream()(statement).strip()
