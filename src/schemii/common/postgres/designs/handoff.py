"""Project the checked creation script's dependencies without exporting SQL."""

from __future__ import annotations

from collections import defaultdict

from schemii.common.backends.design import (
    CreationPlan,
    CreationStep,
    DesignValidationError,
    SchemiiDesignContent,
)

from ..dependencies import Dependencies
from ..type_analysis import type_family
from .export import StandaloneDefaultError, creation_sql
from .validation import validate_content


def _steps(facts: Dependencies, order: list[str]) -> tuple[CreationStep, ...]:
    content = facts.content
    positions = {owner: i for i, owner in enumerate(order, 1)}
    relations = {table.name: table.id for table in content.tables}
    relations.update({view.name: view.id for view in content.views})
    types = {item.name: item.id for item in content.types} | relations
    calls = {f.name: f.id for f in content.functions if not f.identity_arguments}
    required: dict[str, set[str]] = defaultdict(set)
    external: set[str] = set()

    # Columns and checks are created inline. Indexes and foreign keys have
    # their own statements, even when two tables reference each other.
    inline: dict[str, str] = {}
    for table in content.tables:
        inline.update((column.id, table.id) for column in table.columns)
        inline.update((check.id, table.id) for check in table.checks)
        for index in table.indexes:
            required[index.id].add(table.id)
    for fk in content.relationships:
        required[fk.id].update((fk.source_table_id, fk.target_table_id))
    for trigger in content.triggers:
        required[trigger.id].add(relations[trigger.relation_name])
        if trigger.id in facts.local_trigger_calls:
            required[trigger.id].add(calls[trigger.function_name])
        else:
            external.add(trigger.id)

    for key, uses in facts.objects.items():
        owner = inline.get(key, key)
        required[owner].update(uses.routines)
        required[owner].update(types[name] for name in uses.types if name in types)
        required[owner].update(
            relations[name] for name in uses.relations if name in relations
        )
        if uses.external:
            external.add(owner)

    return tuple(
        CreationStep(
            owner,
            tuple(sorted(positions[key] for key in required[owner])),
            owner in external,
        )
        for owner in order
    )


def creation_plan(
    document: SchemiiDesignContent, *, namespace: str | None = None
) -> CreationPlan:
    families = {
        column.id: type_family(column.data_type)
        for table in document.tables
        for column in table.columns
    }
    order: list[str] = []
    try:
        facts = validate_content(document, namespace)
        creation_sql(facts, include_drops=False, order=order)
    except StandaloneDefaultError as error:
        return CreationPlan(families, blocker=error.reason)
    except DesignValidationError as error:
        # A late failure (including the final statement check) invalidates
        # the whole order. Native paths, messages and SQL stay private.
        return CreationPlan(
            families, blocker=error.details.get("code") or "creation_blocked"
        )
    return CreationPlan(families, _steps(facts, order))
