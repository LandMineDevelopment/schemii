"""Check removals against physical bindings at each migration phase."""

from __future__ import annotations

from collections.abc import Iterator

from schemii.common.backends.design import (
    DesignCheckConstraint,
    DesignIndex,
    DesignTable,
    DesignValidationError,
)

from .dependencies import Dependencies


def _blocked(path: str, name: str) -> None:
    raise DesignValidationError(
        f"Cannot drop {name}. {path} depends on it. Remove that dependency "
        "in a separate migration first.",
        details={"object": path, "code": "dependent_object"},
    )


def _check_columns(
    live: Dependencies,
    desired: Dependencies,
    live_tables: dict[str, DesignTable],
) -> None:
    """Existing queries bind the old shape. New SQL sees the final shape."""
    if not live.reads and not desired.reads:
        return
    removed: dict[str, set[str]] = {}
    missing: dict[str, set[str]] = {}
    for table in desired.content.tables:
        before = live_tables.get(table.id)
        if not before:
            continue
        kept = {c.id for c in table.columns}
        dropped = {c.name for c in before.columns if c.id not in kept}
        if dropped:
            removed[before.name] = dropped
            missing[table.name] = dropped - {c.name for c in table.columns}
    if not removed:
        return

    for facts, candidates in ((live, removed), (desired, missing)):
        views = {v.id: v.name for v in facts.content.views}
        for owner in sorted(
            facts.reads,
            key=lambda key: facts.view_order[views[key]] if key in views else -1,
        ):
            if owner not in desired.objects:
                continue
            reads = facts.reads[owner]
            uses = facts.objects[owner]
            # A typed composite can be dereferenced without a FROM clause.
            for name in sorted(uses.types & candidates.keys()):
                fields = candidates[name] & reads.fields
                if fields:
                    _blocked(uses.path, f"{name}.{min(fields)}")
            for name, alias in sorted(reads.sources):
                for column in sorted(candidates.get(name, ())):
                    if reads.reads(alias, column, whole_rows=facts is live):
                        _blocked(uses.path, f"{name}.{column}")
                    # A new wildcard can legally shrink. Check its consumers
                    # against the resulting shape, in view dependency order.
                    if (
                        facts is desired
                        and owner in views
                        and reads.projects(alias, column)
                    ):
                        candidates.setdefault(views[owner], set()).add(column)


def _expressions(
    tables: list[DesignTable],
) -> Iterator[DesignCheckConstraint | DesignIndex]:
    for table in tables:
        yield from table.checks
        yield from table.indexes


def prepare_migration(
    live: Dependencies,
    desired: Dependencies,
    live_tables: dict[str, DesignTable],
) -> None:
    """Build both orders before emitting steps. Replacements cannot release late bindings."""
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
    if removed_relations or removed_types:
        # Changed tables are already validated. A removal also requires the
        # unchanged owners, including checks and indexes that survive the drop.
        for facts in (live, desired):
            for table in facts.content.tables:
                if table.id not in facts.objects:
                    facts.table_sources(table)
    live.prepare_sql()
    desired.prepare_sql()
    _check_columns(live, desired, live_tables)
    if not removed_relations and not removed_types:
        return

    missing_relations = removed_relations - desired.relations
    for fk in after.relationships:
        for key in (fk.source_table_id, fk.target_table_id):
            if key in removed_tables:
                _blocked(f"relationships.{fk.name}", removed_tables[key])
    early: set[str] = set()
    old_triggers = {trigger.id: trigger for trigger in before.triggers}
    for trigger in after.triggers:
        # A same-name table with a different ID still loses its old triggers.
        retained = old_triggers.get(trigger.id) == trigger
        if not retained:
            early.add(trigger.id)
        if trigger.relation_name in (
            removed_relations if retained else missing_relations
        ):
            _blocked(
                f"triggers.{trigger.relation_name}.{trigger.name}",
                trigger.relation_name,
            )

    # Changed constraints and indexes detach before tables and types. Their
    # new expressions must still be checked against the final prerequisites.
    old_expressions = {item.id: item for item in _expressions(before.tables)}
    early.update(
        item.id
        for item in _expressions(after.tables)
        if old_expressions.get(item.id) != item
    )
    for facts in (live, desired):
        relations = removed_relations if facts is live else missing_relations
        types = (
            removed_types if facts is live else removed_types - desired.types
        ) | relations
        for owner, uses in facts.objects.items():
            blocked = (uses.relations & relations) | (uses.types & types)
            if blocked and facts is live:
                remaining = desired.objects.get(owner)
                if not remaining:
                    continue
                if owner in early:
                    blocked &= remaining.types | remaining.relations
            if blocked:
                _blocked(uses.path, min(blocked))
