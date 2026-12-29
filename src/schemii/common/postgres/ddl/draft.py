"""Shared planning state, identifier rendering and dependency calculations."""

from __future__ import annotations

from dataclasses import dataclass
from typing import AbstractSet, Any, Iterable, Mapping

from pglast import ast, parse_sql
from pglast.parser import ParseError
from pglast.visitors import Visitor

from schemii.common.backends.ddl import MigrationWarning, TypeChangeDecision
from schemii.common.backends.design import (
    DesignColumn,
    DesignIndex,
    DesignRelationship,
    DesignTable,
    SchemiiDesignContent,
)

from ..gateway import quote_identifier
from ..query_analysis import referenced_relations
from ..schema_source import is_cte_reference
from .checks import equivalent_check_expressions
from .conversions import CompiledConversion
from .type_changes import classify_type_change


@dataclass(slots=True)
class PendingStep:
    phase: int
    kind: Any
    path: str
    operation: str
    sql: str
    destructive: bool = False
    requires_lock: bool = True
    data_movement: bool = False
    order: int = 0


@dataclass(slots=True)
class Draft:
    """Inputs and collected output for one ordered migration-planning pass."""

    namespace: str
    live: SchemiiDesignContent
    desired: SchemiiDesignContent
    empty_tables: AbstractSet[str]
    live_tables: dict[str, DesignTable]
    desired_tables: dict[str, DesignTable]
    desired_columns: dict[str, DesignColumn]
    type_changes: dict[str, TypeChangeDecision]
    column_views: dict[str, set[str]]
    safe_type_change_ids: set[str]
    conversions: Mapping[str, CompiledConversion]
    pending: list[PendingStep]
    blocking: list[MigrationWarning]


def qualified(namespace: str, name: str) -> str:
    return f"{quote_identifier(namespace)}.{quote_identifier(name)}"


def statement(source: str) -> str:
    return source.strip().rstrip(";") + ";"


def column_definition(column: DesignColumn) -> str:
    parts = [quote_identifier(column.name), column.data_type.strip()]
    if column.generated_expression is not None:
        parts.append(
            f"GENERATED ALWAYS AS ({column.generated_expression.strip()}) STORED"
        )
    elif column.identity is not None:
        identity = "ALWAYS" if column.identity == "always" else "BY DEFAULT"
        parts.append(f"GENERATED {identity} AS IDENTITY")
    elif column.default_expression is not None:
        parts.append(f"DEFAULT {column.default_expression.strip()}")
    if not column.nullable:
        if column.not_null_constraint_name is not None:
            parts.append(
                f"CONSTRAINT {quote_identifier(column.not_null_constraint_name)}"
            )
        parts.append("NOT NULL")
    return " ".join(parts)


def table_maps(
    content: SchemiiDesignContent,
) -> tuple[dict[str, DesignTable], dict[str, DesignColumn]]:
    tables = {table.id: table for table in content.tables}
    columns = {
        column.id: column for table in content.tables for column in table.columns
    }
    return tables, columns


def create_table(
    namespace: str, table: DesignTable, columns: dict[str, DesignColumn]
) -> str:
    definitions = [column_definition(column) for column in table.columns]
    for key in table.keys:
        names = ", ".join(
            quote_identifier(columns[item].name) for item in key.column_ids
        )
        kind = "PRIMARY KEY" if key.kind == "primary" else "UNIQUE"
        definitions.append(f"CONSTRAINT {quote_identifier(key.name)} {kind} ({names})")
    for check in table.checks:
        definitions.append(
            f"CONSTRAINT {quote_identifier(check.name)} CHECK ({check.expression.strip()})"
        )
    body = ",\n  ".join(definitions)
    return f"CREATE TABLE {qualified(namespace, table.name)} (\n  {body}\n);"


def create_index(
    namespace: str,
    table: DesignTable,
    index: DesignIndex,
    columns: dict[str, DesignColumn],
) -> str:
    entries = [quote_identifier(columns[item].name) for item in index.column_ids]
    if index.expression:
        entries.append(index.expression.strip())
    unique = "UNIQUE " if index.unique else ""
    sql = (
        f"CREATE {unique}INDEX {quote_identifier(index.name)} ON {qualified(namespace, table.name)} "
        f"USING {quote_identifier(index.method)} ({', '.join(entries)})"
    )
    if index.include_column_ids:
        included = ", ".join(
            quote_identifier(columns[item].name) for item in index.include_column_ids
        )
        sql += f" INCLUDE ({included})"
    if index.predicate:
        sql += f" WHERE {index.predicate.strip()}"
    return sql + ";"


def relationship_sql(
    namespace: str,
    relationship: DesignRelationship,
    tables: dict[str, DesignTable],
    columns: dict[str, DesignColumn],
) -> str:
    source = tables[relationship.source_table_id]
    target = tables[relationship.target_table_id]
    source_columns = ", ".join(
        quote_identifier(columns[item].name) for item in relationship.source_column_ids
    )
    target_columns = ", ".join(
        quote_identifier(columns[item].name) for item in relationship.target_column_ids
    )
    sql = (
        f"ALTER TABLE {qualified(namespace, source.name)} ADD CONSTRAINT "
        f"{quote_identifier(relationship.name)} FOREIGN KEY ({source_columns}) REFERENCES "
        f"{qualified(namespace, target.name)} ({target_columns}) "
        f"ON UPDATE {relationship.on_update} ON DELETE {relationship.on_delete}"
    )
    if relationship.deferrable:
        sql += " DEFERRABLE"
        if relationship.initially_deferred:
            sql += " INITIALLY DEFERRED"
    return sql + ";"


def constraint_sql(
    namespace: str, table: DesignTable, item: Any, columns: dict[str, DesignColumn]
) -> str:
    if hasattr(item, "kind"):
        names = ", ".join(
            quote_identifier(columns[value].name) for value in item.column_ids
        )
        kind = "PRIMARY KEY" if item.kind == "primary" else "UNIQUE"
        definition = f"{kind} ({names})"
    else:
        definition = f"CHECK ({item.expression.strip()})"
    return (
        f"ALTER TABLE {qualified(namespace, table.name)} ADD CONSTRAINT "
        f"{quote_identifier(item.name)} {definition};"
    )


def by_id(values: Iterable[Any]) -> dict[str, Any]:
    return {value.id: value for value in values}


def same_dependency_set(left: Iterable[str], right: Iterable[str]) -> bool:
    return set(left) == set(right)


def _same_except_dependency_order(left: Any, right: Any, *fields: str) -> bool:
    if type(left) is not type(right):
        return False
    left_value = left.model_dump(mode="json")
    right_value = right.model_dump(mode="json")
    for field in fields:
        left_value[field] = sorted(left_value[field])
        right_value[field] = sorted(right_value[field])
    return left_value == right_value


def same_check(left: Any, right: Any, column_types: Mapping[str, str]) -> bool:
    if type(left) is not type(right):
        return False
    left_value = left.model_dump(mode="json")
    right_value = right.model_dump(mode="json")
    left_expression = left_value.pop("expression")
    right_expression = right_value.pop("expression")
    left_value["column_ids"] = sorted(left_value["column_ids"])
    right_value["column_ids"] = sorted(right_value["column_ids"])
    return left_value == right_value and equivalent_check_expressions(
        left_expression, right_expression, column_types
    )


def same_index(left: DesignIndex, right: DesignIndex) -> bool:
    return _same_except_dependency_order(
        left,
        right,
        "expression_source_column_ids",
        "predicate_column_ids",
    )


def column_type_changes(
    live_tables: dict[str, DesignTable],
    desired_tables: dict[str, DesignTable],
) -> dict[str, TypeChangeDecision]:
    changes: dict[str, TypeChangeDecision] = {}
    for table_id in set(live_tables) & set(desired_tables):
        before_columns = by_id(live_tables[table_id].columns)
        after_columns = by_id(desired_tables[table_id].columns)
        for column_id in set(before_columns) & set(after_columns):
            old_type = before_columns[column_id].data_type
            new_type = after_columns[column_id].data_type
            if old_type == new_type:
                continue
            decision = classify_type_change(old_type, new_type)
            if decision.disposition != "equivalent":
                changes[column_id] = decision
    return changes


def dependent_views_by_table(
    namespace: str,
    live: SchemiiDesignContent,
    desired: SchemiiDesignContent,
) -> dict[str, set[str]]:
    """Index both versions of a view without reparsing it for each column."""
    dependencies: dict[str, set[str]] = {}
    views = dict.fromkeys(
        (view.name, view.definition) for view in (*live.views, *desired.views)
    )
    for name, definition in views:
        for schema, table in referenced_relations(
            definition, current_namespace=namespace
        ):
            if schema == namespace:
                dependencies.setdefault(table, set()).add(name)
    return dependencies


class _ViewReads(Visitor):
    """Find possible reads, including implicit join keys and whole rows."""

    def __init__(self, namespace: str) -> None:
        self.namespace = namespace
        self.sources: set[tuple[str, str]] = set()
        self.columns: dict[str, set[str]] = {}
        self.whole: set[str] = set()

    def visit_RangeVar(self, ancestors, node):
        if node.schemaname in (None, self.namespace) and not is_cte_reference(
            ancestors, node
        ):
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

    def reads(self, alias: str, column: str) -> bool:
        # Unqualified reads may resolve to any matching source. A reference
        # to the source alias itself can consume the whole composite row.
        bare = self.columns.get("", set())
        return (
            "" in self.whole
            or alias in self.whole
            or alias in bare
            or column in bare
            or column in self.columns.get(alias, set())
        )


def dependent_views_by_column(
    namespace: str,
    live: SchemiiDesignContent,
    desired: SchemiiDesignContent,
    changing: AbstractSet[str],
) -> dict[str, set[str]]:
    """Match both sides of a rename. Physical rebuilds still use the whole table."""
    candidates: dict[str, set[tuple[str, str]]] = {}
    for table in (*live.tables, *desired.tables):
        for column in table.columns:
            if column.id in changing:
                candidates.setdefault(table.name, set()).add((column.name, column.id))
    result: dict[str, set[str]] = {}
    views = dict.fromkeys(
        (view.name, view.definition) for view in (*live.views, *desired.views)
    )
    for name, definition in views:
        reads = _ViewReads(namespace)
        try:
            reads(parse_sql(definition))
        except ParseError:
            # Unknown server syntax is not proof that a conversion is safe.
            for column_id in changing:
                result.setdefault(column_id, set()).add(name)
            continue
        for table_name, alias in reads.sources:
            for column_name, column_id in candidates.get(table_name, ()):
                if reads.reads(alias, column_name):
                    result.setdefault(column_id, set()).add(name)
    return result
