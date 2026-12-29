"""Shared planning state and dependency calculations."""

from __future__ import annotations

from dataclasses import dataclass
from typing import AbstractSet, Any, Iterable, Mapping

from pglast.parser import ParseError

from schemii.common.backends.ddl import MigrationWarning, TypeChangeDecision
from schemii.common.backends.design import (
    DesignColumn,
    DesignIndex,
    DesignTable,
    SchemiiDesignContent,
)

from ..dependencies import Dependencies
from ..schema_source import SchemaSourceError, physical_relations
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
    owner: str | None = None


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
    column_readers: dict[str, set[str]]
    safe_type_change_ids: set[str]
    conversions: Mapping[str, CompiledConversion]
    live_dependencies: Dependencies
    desired_dependencies: Dependencies
    pending: list[PendingStep]
    blocking: list[MigrationWarning]
    rebuilt_ids: set[str]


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


def dependent_queries_by_table(
    namespace: str,
    live: SchemiiDesignContent,
    desired: SchemiiDesignContent,
) -> dict[tuple[str, str], set[str]]:
    """A physical rebuild drops columns before it drops or replaces routines."""
    dependencies: dict[tuple[str, str], set[str]] = {}
    queries = dict.fromkeys(
        ("views", view.name, view.definition) for view in (*live.views, *desired.views)
    )
    queries.update(
        dict.fromkeys(("routines", fn.name, fn.definition) for fn in live.functions)
    )
    for kind, name, definition in queries:
        try:
            reads = physical_relations(
                definition, namespace, routine=kind == "routines"
            )
        except (ParseError, RecursionError, SchemaSourceError):
            # The compiler will report the invalid query. Never offer a rebuild
            # on a table whose dependencies could not be checked.
            return {
                (table.name, kind): {name} for table in (*live.tables, *desired.tables)
            }
        for table, _ in reads.sources:
            dependencies.setdefault((table, kind), set()).add(name)
    return dependencies


def dependent_queries_by_column(
    live: Dependencies,
    desired: Dependencies,
    changing: AbstractSet[str],
) -> dict[str, set[str]]:
    """Match both sides of a rename. Physical rebuilds still use the whole table."""
    candidates: dict[str, set[tuple[str, str]]] = {}
    for table in (*live.content.tables, *desired.content.tables):
        for column in table.columns:
            if column.id in changing:
                candidates.setdefault(table.name, set()).add((column.name, column.id))
    result: dict[str, set[str]] = {}
    for facts in (live, desired):
        labels = {view.id: f"view {view.name}" for view in facts.content.views}
        if facts is live:
            labels.update(
                {fn.id: f"routine {fn.name}" for fn in facts.content.functions}
            )
        for owner, reads in facts.reads.items():
            if owner not in labels:
                continue
            for table_name, alias in reads.sources:
                for column_name, column_id in candidates.get(table_name, ()):
                    if reads.reads(alias, column_name):
                        result.setdefault(column_id, set()).add(labels[owner])
    return result
