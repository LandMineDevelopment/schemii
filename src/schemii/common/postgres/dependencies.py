"""PostgreSQL dependencies shared by creation scripts and migration planning."""

from __future__ import annotations

import json
from graphlib import CycleError, TopologicalSorter

from pglast import parse_sql
from pglast.parser import ParseError

from schemii.common.backends.design import (
    DesignColumn,
    DesignTable,
    DesignValidationError,
    SchemiiDesignContent,
)

from .schema_source import (
    SchemaSourceError,
    TypeReferences,
    ViewReads,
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


class Dependencies:
    """One schema version. Resolve unqualified sources against the design first."""

    def __init__(self, content: SchemiiDesignContent, namespace: str | None):
        self.content = content
        self.namespace = namespace
        self.types = {item.name for item in content.types}
        self.views = {view.name for view in content.views}
        self.relations = self.views | {table.name for table in content.tables}
        self.reads: dict[str, ViewReads] = {}
        self.external: dict[str, set[str]] = {}
        self.type_uses: dict[str, set[str]] = {}
        self._columns: dict[
            tuple[str, str | None, bool], tuple[set[str], set[str]]
        ] = {}
        graph: dict[str, set[str]] = {}
        for item in content.types:
            try:
                statement = parse_type_statement(item.definition)
                contract = analyze_type_definition(statement)
                if (contract.name, contract.kind) != (item.name, item.kind):
                    raise ValueError("The declared type identity changed")
                refs = TypeReferences()
                refs(statement)
            except (ValueError, RecursionError) as error:
                raise DesignValidationError(
                    f"Cannot generate SQL for types.{item.name}. {error}",
                    details={"object": f"types.{item.name}"},
                ) from error
            uses = self.type_uses[item.id] = self._resolve_types(item.id, refs.types)
            graph[item.name] = uses & self.types
        self.type_order = _order(graph, "types")

    def _local(self, parts: tuple[str, ...]) -> bool:
        return len(parts) == 1 or parts[-2] == self.namespace

    def _prerequisite(self, owner: str, kind: str, parts: tuple[str, ...]) -> None:
        # A parsed identifier may contain a newline or a psql command. Keep
        # each note on one line, with escaped, separately delimited name parts.
        name = ".".join(json.dumps(part) for part in parts)
        suffix = " on search_path" if len(parts) == 1 else ""
        self.external.setdefault(owner, set()).add(f"{kind} {name}{suffix}")

    def _resolve_types(self, owner: str, references: set[tuple[str, ...]]) -> set[str]:
        uses: set[str] = set()
        for parts in references:
            name = parts[-1]
            if self._local(parts):
                uses.add(name)
                if name in self.types or name in self.relations:
                    continue
            if (len(parts) == 1 and is_catalog_type(name)) or (
                len(parts) > 1 and parts[-2] == "pg_catalog"
            ):
                continue
            self._prerequisite(owner, "type", parts)
        return uses

    def column_types(self, table: DesignTable, column: DesignColumn) -> set[str]:
        """Validate each distinct column source once and retain its type references."""
        source = (column.data_type, column.default_expression, bool(column.identity))
        if source not in self._columns:
            try:
                refs = validate_column_source(*source)
            except SchemaSourceError as error:
                raise DesignValidationError(
                    f"Cannot generate SQL for {table.name}.{column.name}. {error}.",
                    details={
                        "table": table.name,
                        "column": column.name,
                        "object": f"tables.{table.name}.columns.{column.name}",
                    },
                ) from error
            uses = self._resolve_types(column.id, refs)
            self._columns[source] = (uses, self.external.get(column.id, set()))
        uses, notes = self._columns[source]
        if notes:
            self.external[column.id] = notes
            self.external.setdefault(table.id, set()).update(notes)
        return uses

    def prepare_sql(self, previous: Dependencies | None = None) -> None:
        """Enforce phase constraints and physical cycles only when generating SQL."""
        for item in self.content.types:
            composite = self.type_uses[item.id] & self.relations
            if composite:
                raise DesignValidationError(
                    f"Cannot create domain {item.name} before its row type "
                    f"{min(composite)}. Domains over designed relations are unsupported.",
                    details={"object": f"types.{item.name}"},
                )
        cache = (
            {v.definition: previous.reads[v.name] for v in previous.content.views}
            if previous
            else {}
        )
        graph: dict[str, set[str]] = {}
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
            reads = self.reads[view.name] = cache[view.definition]
            for parts in reads.relations:
                if not self._local(parts) or parts[-1] not in self.relations:
                    self._prerequisite(view.id, "relation", parts)
            types = self.type_uses[view.id] = self._resolve_types(view.id, reads.types)
            graph[view.name] = self.views & (
                types | {name for name, _ in reads.sources}
            )
        self.view_order = _order(graph, "views")

    def sql(self, owner: str, statement: str) -> str:
        notes = sorted(self.external.get(owner, ()))
        header = "".join(f"-- External prerequisite: {note}\n" for note in notes)
        return header + statement


def check_drops(live: Dependencies, desired: Dependencies) -> None:
    """A late replacement cannot release a dependency before an early drop."""
    before, after = live.content, desired.content
    kept_views = {v.id for v in after.views}
    kept_types = {t.id for t in after.types}
    kept_tables = {table.id for table in after.tables}
    removed_tables = {
        table.id: table.name for table in before.tables if table.id not in kept_tables
    }
    removed_relations = set(removed_tables.values()) | {
        v.name for v in before.views if v.id not in kept_views
    }
    removed_types = {t.name for t in before.types if t.id not in kept_types}
    missing_relations = removed_relations - desired.relations
    missing_types = removed_types - desired.types

    def check(path: str, blocked: set[str]) -> None:
        if blocked:
            name = min(blocked)
            raise DesignValidationError(
                f"Cannot drop {name}. {path} depends on it. Remove that dependency "
                "in a separate migration first.",
                details={"object": path, "code": "dependent_object"},
            )

    if not removed_relations and not removed_types and not (live.reads and kept_views):
        return
    kept_columns = {c.id for table in after.tables for c in table.columns}
    if live.reads and kept_views:
        dropped = {
            table.name: {c.name for c in table.columns if c.id not in kept_columns}
            for table in before.tables
            if table.id in kept_tables
        }
        for view in before.views:
            if view.id not in kept_views:
                continue
            reads = live.reads[view.name]
            for name, alias in sorted(reads.sources):
                for missing in sorted(dropped.get(name, ())):
                    if reads.reads(alias, missing):
                        check(f"views.{view.name}", {f"{name}.{missing}"})

    if not removed_relations and not removed_types:
        return
    for fk in after.relationships:
        for key in (fk.source_table_id, fk.target_table_id):
            if key in removed_tables:
                check(f"relationships.{fk.name}", {removed_tables[key]})
    for trigger in after.triggers:
        check(
            f"triggers.{trigger.relation_name}.{trigger.name}",
            {trigger.relation_name} & missing_relations,
        )

    kept_routines = {routine.id for routine in after.functions}
    for facts in (live, desired):
        relations = removed_relations if facts is live else missing_relations
        types = (removed_types if facts is live else missing_types) | relations
        for view in facts.content.views:
            if view.id in kept_views:
                sources = {name for name, _ in facts.reads[view.name].sources}
                check(f"views.{view.name}", sources & relations)
                check(f"views.{view.name}", facts.type_uses[view.id] & types)
        for item in facts.content.types:
            if item.id in kept_types:
                check(f"types.{item.name}", facts.type_uses[item.id] & types)
        for table in facts.content.tables:
            for column in table.columns:
                if column.id in kept_columns:
                    check(
                        f"tables.{table.name}.columns.{column.name}",
                        facts.column_types(table, column) & types,
                    )
        for routine in facts.content.functions:
            if routine.id in kept_routines:
                path = f"functions.{routine.name}"
                try:
                    refs = TypeReferences()
                    refs(parse_sql(routine.definition))
                except (ParseError, RecursionError) as error:
                    raise DesignValidationError(
                        f"Cannot verify type dependencies for {path}.",
                        details={"object": path},
                    ) from error
                check(
                    path,
                    {parts[-1] for parts in refs.types if facts._local(parts)} & types,
                )
