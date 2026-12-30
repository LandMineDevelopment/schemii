"""PostgreSQL dependencies shared by creation scripts and migration planning."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from graphlib import CycleError, TopologicalSorter

from pglast import ast, parse_sql
from pglast.parser import ParseError

from schemii.common.backends.design import (
    DesignFunction,
    DesignTable,
    DesignTrigger,
    DesignValidationError,
    SchemiiDesignContent,
)

from .gateway import literal_namespace
from .references import QueryReads, SourceReferences, object_inputs
from .rendering import LocalNames
from .schema_source import (
    SchemaSourceError,
    expression_column_names,
    physical_relations,
    validate_column_source,
)
from .type_analysis import (
    analyze_type_definition,
    is_catalog_type,
    parse_type_statement,
)


def _order(graph: dict[str, set[str]], category: str) -> dict[str, int]:
    """Insert names and edges deterministically. Never recurse down a long chain."""
    sorter: TopologicalSorter[str] = TopologicalSorter()
    for name in sorted(graph):
        sorter.add(name, *sorted(graph[name]))
    try:
        return {name: rank for rank, name in enumerate(sorter.static_order())}
    except CycleError as error:
        # graphlib follows successors. Report the path in "depends on" order.
        cycle = list(reversed(error.args[1]))
        name = cycle[0]
        path = " -> ".join(cycle)
        if len(path) > 1600:
            path = " -> ".join([*cycle[:12], "...", *cycle[-3:]])
        recursive = category == "views" and len(cycle) == 2
        reason = (
            f"View {name} refers to itself. Choose a different source table or view. Dependency path"
            if recursive
            else f"Unsupported dependency cycle in {category}"
        )
        raise DesignValidationError(
            f"Cannot generate SQL. {reason}: {path}.",
            details={
                "object": f"{category}.{name}",
                "code": "recursive_reference" if recursive else "dependency_cycle",
                "cycle": cycle,
            },
        ) from error


@dataclass(slots=True)
class ObjectDependencies:
    path: str
    types: set[str] = field(default_factory=set)
    relations: set[str] = field(default_factory=set)
    routines: set[str] = field(default_factory=set)
    external_routine: bool = False
    external: set[str] = field(default_factory=set)
    unsupported: str | None = None
    ambiguous: str | None = None


class Dependencies:
    """Resolve each SQL owner against one schema version, retaining missing names."""

    def __init__(
        self,
        content: SchemiiDesignContent,
        namespace: str | None,
        *,
        previous: Dependencies | None = None,
    ):
        if namespace is not None and not literal_namespace(namespace):
            raise DesignValidationError(
                "Cannot generate SQL. Choose a literal PostgreSQL destination schema "
                "of at most 63 bytes, without a search_path alias.",
                details={"object": "namespace"},
            )
        self.content = content
        self.namespace = namespace
        self._previous = previous
        self.names = LocalNames(namespace, content)
        self.types = {t.name for t in content.types}
        self.bare_references: dict[str, set[str]] = {}
        # A newly authored expression may still call a type being dropped.
        self._cast_types = self.types | previous.types if previous else self.types
        self.views = {view.name for view in content.views}
        self.tables = {table.name for table in content.tables}
        self.relations = self.views | self.tables
        self.indexes = {i.name for table in content.tables for i in table.indexes}
        self.indexes.update(k.name for table in content.tables for k in table.keys)
        self.reads: dict[str, QueryReads] = {}
        self.objects: dict[str, ObjectDependencies] = {}
        self.parameters: dict[str, tuple] = {}
        self._routines: dict[str, set[str]] = {}
        for routine in content.functions:
            if routine.kind == "function":
                self._routines.setdefault(routine.name, set()).add(routine.id)
        # Already qualified calls still have prerequisites, but only bare
        # references need a destination prefix during SQL rendering.
        self.trigger_targets: dict[str, str] = {}
        self.local_trigger_calls: set[str] = set()
        self._trigger_functions = {
            f.name: f for f in content.functions if not f.identity_arguments
        }
        self._declarations: dict[
            tuple[type, str],
            tuple[ast.CreateFunctionStmt | ast.CreateTrigStmt, SourceReferences],
        ] = {}
        self._columns: dict[tuple[str, str | None, bool], SourceReferences] = {}
        self._table_owners: dict[str, list[ObjectDependencies]] = {}
        domains: dict[str, ast.TypeName] = {}
        definitions = []
        for item in content.types:
            try:
                statement = parse_type_statement(item.definition)
                contract = analyze_type_definition(statement)
                if (contract.name, contract.kind) != (item.name, item.kind):
                    raise ValueError("The declared type identity changed")
                refs = SourceReferences()
                refs(statement)
                if isinstance(statement, ast.CreateDomainStmt):
                    domains[item.name] = statement.typeName
                definitions.append((item, refs))
            except (ValueError, RecursionError) as error:
                raise DesignValidationError(
                    f"Cannot generate SQL for types.{item.name}. {error}",
                    details={"object": f"types.{item.name}"},
                ) from error
        self.inputs = object_inputs(domains, namespace)
        graph: dict[str, set[str]] = {}
        for item, refs in definitions:
            uses = self.record(item.id, f"types.{item.name}", refs)
            graph[item.name] = uses.types & self.types
        self.type_order = _order(graph, "types")

    def record(
        self, owner: str, path: str, refs: SourceReferences
    ) -> ObjectDependencies:
        uses = self.objects.setdefault(owner, ObjectDependencies(path))
        # Without target type resolution require the entire local overload
        # set. Never infer calls from quoted function bodies or literal values.
        for parts in refs.routine_calls:
            if len(parts) == 1 or parts[:-1] == (self.namespace,):
                uses.routines.update(self._routines.get(parts[-1], ()))
                if len(parts) == 1 or parts[-1] in self.names.calls:
                    continue
            if parts[:-1] != ("pg_catalog",):
                uses.external_routine = True
        bare = refs.bare_calls & self.names.calls
        bare.update(p[0] for p in refs.types if len(p) == 1 and p[0] in self.names.types)
        if bare:
            self.bare_references.setdefault(path, set()).update(bare)

        def resolve(kind: str, parts: tuple[str, ...]) -> None:
            name = parts[-1]
            if len(parts) == 1 or parts[-2] == self.namespace:
                (uses.relations if kind == "relation" else uses.types).add(name)
                if name in self.relations or (kind == "type" and name in self.types):
                    # pg_catalog precedes the destination. Offline generation
                    # cannot tell which pg_* names exist on the target version.
                    if len(parts) == 1 and (
                        name.startswith("pg_")
                        or (kind == "type" and is_catalog_type(name))
                    ):
                        uses.ambiguous = min(uses.ambiguous or name, name)
                    return
            if kind == "type" and (
                (
                    len(parts) == 1
                    and (
                        is_catalog_type(name)
                        or name in {"trigger", "record", "void", "event_trigger"}
                    )
                )
                or (len(parts) > 1 and parts[-2] == "pg_catalog")
            ):
                return
            # Escape newlines and delimit name parts separately in SQL comments.
            label = ".".join(json.dumps(part) for part in parts)
            suffix = " on search_path" if len(parts) == 1 else ""
            uses.external.add(f"{kind} {label}{suffix}")

        for parts in refs.types:
            resolve("type", parts)
        # A one-argument call can be the PostgreSQL function form of a
        # cast. Preserve its designed type even for NULL and ordinary domains.
        for parts in refs.unary_calls:
            if parts[-1] in self._cast_types and (
                len(parts) == 1 or parts[-2] == self.namespace
            ):
                uses.types.add(parts[-1])
        for parts in refs.relations:
            resolve("relation", parts)
        for kind, binding in refs.bindings(self.inputs):
            if binding is None:
                uses.unsupported = min(uses.unsupported or kind, kind)
            else:
                # An OID input is a string literal, not an identifier location.
                # Require its explicit schema instead of editing literal data.
                if kind == "regtype" and len(binding) == 1 and binding[0] in self.names.types:
                    uses.ambiguous = binding[0]
                resolve("relation" if kind == "regclass" else "type", binding)
        if isinstance(refs, QueryReads):
            self.reads[owner] = refs
        return uses

    def table_sources(self, table: DesignTable) -> set[str]:
        """Resolve types, object bindings and column reads in the validation pass."""
        available = {column.name for column in table.columns}
        path = f"tables.{table.name}"
        inline = self.objects[table.id] = ObjectDependencies(path)
        owners = self._table_owners[table.name] = []

        def expression(
            owner: str, label: str, value: str | None, *, keys: bool = False
        ) -> None:
            if value is None:
                return
            refs = SourceReferences()
            try:
                expression_column_names(
                    value, table.name, available, index_keys=keys, references=refs
                )
            except SchemaSourceError as error:
                raise DesignValidationError(
                    f"Cannot generate SQL for {label}. {error}.",
                    details={"table": table.name, "category": label, "object": label},
                ) from error
            self.record(owner, label, refs)

        for column in table.columns:
            label = f"{path}.columns.{column.name}"
            source = (
                column.data_type,
                column.default_expression,
                bool(column.identity),
            )
            if source not in self._columns:
                try:
                    self._columns[source] = validate_column_source(*source)
                except SchemaSourceError as error:
                    raise DesignValidationError(
                        f"Cannot generate SQL for {table.name}.{column.name}. {error}.",
                        details={
                            "table": table.name,
                            "column": column.name,
                            "object": label,
                        },
                    ) from error
            owners.append(self.record(column.id, label, self._columns[source]))
            expression(column.id, label, column.generated_expression)
        for check in table.checks:
            expression(check.id, f"{path}.checks.{check.name}", check.expression)
            owners.append(self.objects[check.id])
        for owner in owners:
            inline.external.update(owner.external)
        for index in table.indexes:
            label = f"{path}.indexes.{index.name}"
            expression(index.id, label, index.expression, keys=True)
            expression(index.id, label, index.predicate)
            if index.id in self.objects:
                owners.append(self.objects[index.id])
        return available

    def _declaration(self, item: DesignFunction | DesignTrigger) -> ObjectDependencies:
        """Read a routine signature or trigger condition once per plan. String
        bodies and trigger arguments are data, never additional SQL to parse.
        """
        source = item.definition
        if isinstance(item, DesignFunction):
            path = f"functions.{item.name}"
            expected: type[ast.CreateFunctionStmt | ast.CreateTrigStmt] = (
                ast.CreateFunctionStmt
            )
        else:
            path = f"triggers.{item.relation_name}.{item.name}"
            expected = ast.CreateTrigStmt
        key = (expected, source)
        if key not in self._declarations:
            try:
                parsed = parse_sql(source)
            except (ParseError, RecursionError):
                parsed = ()
            if len(parsed) != 1 or not isinstance(parsed[0].stmt, expected):
                raise DesignValidationError(
                    f"Cannot verify PostgreSQL dependencies for {path}. Expected one declaration.",
                    details={"object": path},
                )
            statement = parsed[0].stmt
            # PostgreSQL binds SQL-standard bodies at definition time. Quoted
            # bodies remain opaque, even if the string contains a SELECT.
            refs = (
                QueryReads(self.namespace)
                if isinstance(statement, ast.CreateFunctionStmt) and statement.sql_body
                else SourceReferences()
            )
            refs(statement)
            self._declarations[key] = statement, refs
        statement, refs = self._declarations[key]
        if isinstance(statement, ast.CreateFunctionStmt) and isinstance(
            item, DesignFunction
        ):
            matches = (
                len(statement.funcname) == 1
                and statement.funcname[0].sval == item.name
                and statement.is_procedure == (item.kind == "procedure")
            )
            self.parameters[item.id] = statement.parameters or ()
        elif isinstance(statement, ast.CreateTrigStmt) and isinstance(
            item, DesignTrigger
        ):
            matches = (
                statement.trigname == item.name
                and not statement.relation.catalogname
                and not statement.relation.schemaname
                and statement.relation.relname == item.relation_name
            )
            parts = tuple(part.sval for part in statement.funcname)
            target = self._trigger_functions.get(parts[-1])
            if target and (len(parts) == 1 or parts[:-1] == (self.namespace,)):
                if target.kind != "function" or (target.return_type or "").lower() != "trigger":
                    raise DesignValidationError(
                        f"Cannot create {path}. Its function must return trigger.",
                        details={"object": path, "code": "unsupported_dependency"},
                    )
                self.trigger_targets[item.id] = target.id
                if len(parts) == 1:
                    self.local_trigger_calls.add(item.id)
        else:
            matches = False
        if not matches:
            raise DesignValidationError(
                f"Cannot generate SQL for {path}. The declared identity changed.",
                details={"object": path},
            )
        return self.record(item.id, path, refs)

    def ambiguous_imports(self, overlaps: tuple[str, ...]) -> list[tuple[str, str]]:
        """Catalog-first deparsing can hide an explicit pg_catalog qualifier."""
        if not overlaps:
            return []
        for routine in self.content.functions:
            self._declaration(routine)
        for trigger in self.content.triggers:
            self._declaration(trigger)
        for view in self.content.views:
            refs = physical_relations(view.definition, self.namespace)
            self.record(view.id, f"views.{view.name}", refs)
        collisions = set(overlaps)
        return [
            (path, name)
            for path, names in self.bare_references.items()
            for name in sorted(names & collisions)
        ]

    def prepare_sql(self) -> None:
        """Check phase boundaries and order only physical, non-deferred references."""
        previous = self._previous
        if previous:
            self._declarations.update(previous._declarations)
        for routine in self.content.functions:
            uses = self._declaration(routine)
            unavailable = (uses.types | uses.relations) & self.views
            if unavailable:
                raise DesignValidationError(
                    f"Cannot schedule {uses.path}. It depends on view {min(unavailable)}, "
                    "but routines are created before views and dropped after them.",
                    details={"object": uses.path, "code": "unsupported_dependency"},
                )
        for trigger in self.content.triggers:
            self._declaration(trigger)
        for item in self.content.types:
            uses = self.objects[item.id]
            composite = (uses.types | uses.relations) & self.relations
            if composite:
                raise DesignValidationError(
                    f"Cannot create domain {item.name} before its prerequisite "
                    f"{min(composite)}. Domains over designed relations are unsupported.",
                    details={"object": uses.path},
                )

        graph: dict[str, set[str]] = {name: set() for name in self.tables}
        for table, owners in self._table_owners.items():
            for owner in owners:
                required = owner.types | owner.relations
                unavailable = required & self.views
                if unavailable:
                    label = owner.path.removeprefix("tables.").replace(".columns.", ".")
                    raise DesignValidationError(
                        f"Cannot generate SQL for {label}. It requires view {min(unavailable)} "
                        "before tables and indexes can be created.",
                        details={
                            "object": owner.path,
                            "code": "unsupported_dependency",
                        },
                    )
                graph[table].update(required & self.tables)
        self.table_order = (
            _order(graph, "tables") if any(graph.values()) else dict.fromkeys(graph, 0)
        )

        cache = (
            {v.definition: previous.reads[v.id] for v in previous.content.views}
            if previous
            else {}
        )
        graph = {}
        for view in self.content.views:
            try:
                if view.definition not in cache:
                    cache[view.definition] = physical_relations(
                        view.definition, self.namespace
                    )
            except (ParseError, SchemaSourceError, RecursionError) as error:
                raise DesignValidationError(
                    f"Cannot generate SQL. PostgreSQL could not parse the query for {view.name}.",
                    details={
                        "object": f"views.{view.name}",
                        "code": "invalid_view_definition",
                    },
                ) from error
            uses = self.record(view.id, f"views.{view.name}", cache[view.definition])
            graph[view.name] = self.views & (uses.types | uses.relations)
        self.view_order = _order(graph, "views")
        for owner in self.objects.values():
            if owner.ambiguous:
                raise DesignValidationError(
                    f"Cannot generate SQL for {owner.path}. Qualify {owner.ambiguous} "
                    "with its schema to distinguish it from a pg_catalog object.",
                    details={"object": owner.path, "code": "ambiguous_binding"},
                )
            index_refs = owner.relations & self.indexes
            if index_refs:
                raise DesignValidationError(
                    f"Cannot generate SQL for {owner.path}. A dependency on index "
                    f"{min(index_refs)} cannot be scheduled across index rebuilds.",
                    details={"object": owner.path, "code": "unsupported_dependency"},
                )
            if owner.unsupported:
                raise DesignValidationError(
                    f"Cannot generate SQL for {owner.path}. Use a literal object name for "
                    f"{owner.unsupported} so its dependency can be verified.",
                    details={"object": owner.path, "code": "unsupported_dependency"},
                )

    def sql(self, owner: str, statement: str) -> str:
        uses = self.objects.get(owner)
        statement = self.names.bind(statement, uses.path if uses else owner)
        if not uses or not uses.external:
            return statement
        header = "".join(
            f"-- External prerequisite: {note}\n" for note in sorted(uses.external)
        )
        return header + statement
