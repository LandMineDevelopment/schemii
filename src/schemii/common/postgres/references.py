"""PostgreSQL names and column reads bound by authored SQL syntax."""

from __future__ import annotations

from collections import defaultdict

from pglast import ast, parse_sql, scan
from pglast.enums import ConstrType
from pglast.parser import ParseError
from pglast.visitors import Visitor


def _cte(ancestors, node: ast.RangeVar) -> ast.CommonTableExpr | None:
    """Scope CTEs to their SELECT, including only earlier siblings in a nonrecursive WITH."""
    if node.schemaname:
        return None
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
                    return cte
        ancestors = ancestors.parent
    return None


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


# pg_proc inputs of type regclass (2205) and regtype (2206). Only an unknown
# literal is coerced here. Text arguments such as to_regclass are late-bound.
_REGCLASS_FIRST = frozenset(
    """
    brin_summarize_new_values brin_summarize_range brin_desummarize_range
    pg_index_has_property pg_index_column_has_property nextval currval setval
    pg_sequence_last_value pg_get_sequence_data pg_nextoid pg_relation_is_updatable
    pg_column_is_updatable pg_get_replica_identity_index regclassout regclasssend
    pg_relation_size pg_total_relation_size pg_table_size pg_indexes_size
    pg_relation_filenode pg_relation_filepath table_to_xml table_to_xmlschema
    table_to_xml_and_xmlschema gin_clean_pending_list pg_extension_config_dump
    pg_relation_is_publishable pg_partition_tree pg_partition_ancestors pg_partition_root
""".split()
)
_REGTYPE_FIRST = {"pg_basetype", "regtypeout", "regtypesend"}


def object_inputs(
    domains: dict[str, ast.TypeName], namespace: str | None
) -> dict[tuple[str, ...], str]:
    """Domains share their base type's input function, regardless of declaration order."""
    children: dict[tuple[str, ...], list[str]] = defaultdict(list)
    for name, base in domains.items():
        children[tuple(part.sval for part in base.names or ())].append(name)
    inputs: dict[tuple[str, ...], str] = {
        (kind,): kind for kind in ("regclass", "regtype")
    }
    inputs.update({("pg_catalog", kind): kind for kind in inputs.values()})
    pending = list(inputs)
    while pending:
        key = pending.pop()
        for name in children.pop(key, ()):
            aliases: list[tuple[str, ...]] = [(name,)]
            if namespace:
                aliases.append((namespace, name))
            for alias in aliases:
                inputs[alias] = inputs[key]
                pending.append(alias)
    return inputs


class SourceReferences(Visitor):
    def __init__(self) -> None:
        self.types: set[tuple[str, ...]] = set()
        self.relations: set[tuple[str, ...]] = set()
        self.inputs: set[tuple[tuple[str, ...], str | None]] = set()
        self.routine_calls: set[tuple[str, ...]] = set()
        self.unary_calls: set[tuple[str, ...]] = set()
        self.bare_calls: set[str] = set()

    def _binding(self, parts, arg):
        if isinstance(arg, ast.A_Const) and arg.isnull:
            return
        value = arg.val if isinstance(arg, ast.A_Const) else None
        self.inputs.add((parts, value.sval if isinstance(value, ast.String) else None))

    def bindings(self, inputs):
        # Resolve against each schema separately. Identical SQL on either
        # side of a migration can have a different domain definition.
        for parts, value in self.inputs:
            if kind := inputs.get(parts):
                yield kind, _bound_name(kind, value)

    def _coerce(self, declared, value):
        parts = tuple(part.sval for part in declared.names or ())
        self._binding(parts, None if declared.arrayBounds else value)

    def visit_ColumnDef(self, ancestors, node):
        for constraint in node.constraints or ():
            if constraint.contype == ConstrType.CONSTR_DEFAULT and isinstance(
                constraint.raw_expr, ast.A_Const
            ):
                self._coerce(node.typeName, constraint.raw_expr)

    visit_CreateDomainStmt = visit_ColumnDef

    def visit_FunctionParameter(self, ancestors, node):
        if isinstance(node.defexpr, ast.A_Const):
            self._coerce(node.argType, node.defexpr)

    def visit_TypeCast(self, ancestors, node):
        self._coerce(node.typeName, node.arg)

    def visit_CreateTrigStmt(self, ancestors, node):
        # EXECUTE FUNCTION stores its target as names, without a FuncCall.
        if len(node.funcname) == 1:
            self.bare_calls.add(node.funcname[0].sval)

    def visit_FuncCall(self, ancestors, node):
        if len(node.funcname) == 1:
            self.bare_calls.add(node.funcname[0].sval)
        parts = tuple(part.sval for part in node.funcname)
        self.routine_calls.add(parts)
        args = node.args or ()
        if not args:
            return
        name = parts[-1] if parts[:-1] in ((), ("pg_catalog",)) else None
        if len(args) == 1:
            self.unary_calls.add(parts)
        if (
            len(args) == 1
            and name not in _REGCLASS_FIRST
            and name not in _REGTYPE_FIRST
        ):
            # A type cast can also use function syntax. Only matching object
            # input types in this design will bind an argument.
            self._binding(parts, args[0])
        elif name in _REGCLASS_FIRST or name in _REGTYPE_FIRST:
            kind = "regclass" if name in _REGCLASS_FIRST else "regtype"
            for index in (0, 2) if name == "pg_nextoid" else (0,):
                if index < len(args) and isinstance(args[index], ast.A_Const):
                    self._binding((kind,), args[index])

    def visit_TypeName(self, ancestors, node):
        if node.names:
            self.types.add(tuple(part.sval for part in node.names))


# Alias names are local to a SELECT. The empty alias denotes unqualified reads.
_Source = tuple[int, str]


class QueryReads(SourceReferences):
    """Follow named reads through wildcard projections without expanding a schema."""

    def __init__(self, namespace: str | None) -> None:
        super().__init__()
        self.namespace = namespace
        self.sources: set[tuple[str, _Source]] = set()
        self.columns: dict[_Source, set[str]] = defaultdict(set)
        self.whole: set[_Source] = set()
        self.fields: set[str] = set()
        self._outputs: dict[_Source, set[_Source]] = defaultdict(set)
        self._projected: set[_Source] = set()
        self._named: set[str] = set()
        self._positional: set[_Source] = set()
        self._aliases: dict[int, set[str]] = defaultdict(set)

    def visit_SelectStmt(self, ancestors, node):
        # Resolve qualified, correlated reads at the closest visible alias.
        pending = list(node.fromClause or ())
        while pending:
            item = pending.pop()
            if isinstance(item, ast.RangeTableSample):
                pending.append(item.relation)
            elif getattr(item, "alias", None):
                self._aliases[id(node)].add(item.alias.aliasname)
            elif isinstance(item, ast.RangeVar):
                self._aliases[id(node)].add(item.relname)
            elif isinstance(item, ast.JoinExpr):
                pending.extend((item.larg, item.rarg))

    def _source(self, ancestors, node, default="") -> _Source:
        select = ancestors.find_nearest(ast.SelectStmt)
        scope = id(select.node if select else self.root)
        key = (scope, node.alias.aliasname if node.alias else default)
        self._outputs[key].add((scope, ""))
        # Non-SELECT statements in SQL-standard routines can write by position.
        if not select or (node.alias and node.alias.colnames):
            self._positional.add(key)
        return key

    def projection(self, query, consumer: _Source | None = None):
        # Explicit expressions are visited directly. Only a projected star
        # can pass a name from the outer query through to the inner source.
        pending = [query]
        while pending:
            stmt = pending.pop()
            if not isinstance(stmt, ast.SelectStmt):
                continue
            if stmt.larg:
                # Set operations combine columns by position, including
                # branches that use different names for the same output.
                if consumer is not None:
                    self._positional.add(consumer)
                pending.extend((stmt.larg, stmt.rarg))
            for target in stmt.targetList or ():
                value = target.val
                if consumer is None and target.name:
                    self._named.add(target.name)
                if isinstance(value, ast.ColumnRef) and isinstance(
                    value.fields[-1], ast.A_Star
                ):
                    alias = value.fields[-2].sval if len(value.fields) > 1 else ""
                    source = (id(stmt), alias)
                elif isinstance(value, ast.A_Indirection) and isinstance(
                    value.indirection[0], ast.A_Star
                ):
                    if isinstance(value.arg, ast.ColumnRef):
                        source = (id(stmt), value.arg.fields[-1].sval)
                    elif isinstance(value.arg, ast.TypeCast):
                        source = (id(value), "")
                    else:
                        continue
                else:
                    continue
                if consumer is None:
                    self._projected.add(source)
                else:
                    self._outputs[source].add(consumer)

    def visit_RangeVar(self, ancestors, node):
        key = self._source(ancestors, node, node.relname)
        cte = _cte(ancestors, node)
        if cte:
            if cte.aliascolnames:
                self._positional.add(key)
            self.projection(cte.ctequery, key)
            return
        parts = (node.catalogname, node.schemaname, node.relname)
        self.relations.add(tuple(part for part in parts if part is not None))
        if node.schemaname in (None, self.namespace):
            self.sources.add((node.relname, key))

    def visit_RangeSubselect(self, ancestors, node):
        self.projection(node.subquery, self._source(ancestors, node))

    def visit_A_Indirection(self, ancestors, node):
        # A typed row is its own source, even in a RETURN with no FROM.
        # Keep its wildcard distinct from unrelated tables in the SELECT.
        if isinstance(node.arg, ast.TypeCast):
            parts = tuple(part.sval for part in node.arg.typeName.names or ())
            if parts and (len(parts) == 1 or parts[-2] == self.namespace):
                key = (id(node), "")
                self.sources.add((parts[-1], key))
                field = node.indirection[0]
                if isinstance(field, ast.A_Star):
                    self.whole.add(key)
                elif isinstance(field, ast.String) and field.sval is not None:
                    self.columns[key].add(field.sval)
        # A projected row can be renamed by each subquery. Keep explicit field
        # reads even when the final query is allowed to re-expand a wildcard.
        for part in node.indirection:
            if isinstance(part, ast.String) and part.sval is not None:
                self.fields.add(part.sval)

    def visit_ColumnRef(self, ancestors, node):
        *prefix, field = node.fields
        owner = prefix[-1].sval if prefix else ""
        parent = ancestors.node
        indirect = (
            isinstance(parent, ast.A_Indirection)
            and not prefix
            and isinstance(parent.indirection[0], (ast.String, ast.A_Star))
        )
        while ancestors:
            stmt = ancestors.node
            if isinstance(stmt, ast.SelectStmt):
                # (i).field may dereference a row alias or a composite column.
                if (
                    indirect
                    and isinstance(field, ast.String)
                    and field.sval in self._aliases[id(stmt)]
                ):
                    owner, field = field.sval, parent.indirection[0]
                key = (id(stmt), owner)
                if isinstance(field, ast.A_Star):
                    self.whole.add(key)
                    break
                self.columns[key].add(field.sval)
                if owner in self._aliases[id(stmt)]:
                    break
            if isinstance(stmt, ast.CommonTableExpr):
                break
            ancestors = ancestors.parent

    def visit_JoinExpr(self, ancestors, node):
        select = ancestors.find_nearest(ast.SelectStmt)
        scope = id(select.node if select else self.root)
        key = (scope, "")
        if node.alias:
            self._outputs[key].add((scope, node.alias.aliasname))
        if node.isNatural or node.alias:
            self.whole.add(key)
        for field in node.usingClause or ():
            self.columns[key].add(field.sval)

    def _consumers(self, source: _Source):
        # Recursive CTEs can feed their own output.
        pending = [source]
        seen: set[_Source] = set()
        while pending:
            key = pending.pop()
            if key in seen:
                continue
            seen.add(key)
            yield key
            pending.extend(self._outputs.get(key, ()))

    def projects(self, source: _Source, column: str) -> bool:
        return column not in self._named and not self._projected.isdisjoint(
            self._consumers(source)
        )

    def reads(self, source: _Source, column: str, *, whole_rows: bool = True) -> bool:
        # Renamed positional projections cannot safely be mapped after a drop.
        for key in self._consumers(source):
            scope, alias = key
            if key in self._positional or column in self.columns.get(key, ()):
                return True
            if whole_rows and key in self.whole:
                return True
            if (whole_rows or column in self.fields) and alias in self.columns.get(
                (scope, ""), ()
            ):
                return True
        return False
