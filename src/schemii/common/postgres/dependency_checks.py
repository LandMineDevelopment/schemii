"""Check removals against physical bindings at each migration phase."""

from __future__ import annotations

from pglast import parse_sql
from pglast.parser import ParseError

from schemii.common.backends.design import DesignTable, DesignValidationError

from .dependencies import Dependencies
from .schema_source import SourceReferences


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
    """A surviving view still binds the old shape. New SQL sees the final shape."""
    if not desired.reads:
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

    kept_views = {v.id for v in desired.content.views}
    for facts, candidates in ((live, removed), (desired, missing)):
        for view in facts.content.views:
            if view.id not in kept_views:
                continue
            reads = facts.reads[view.name]
            for name, alias in sorted(reads.sources):
                for column in sorted(candidates.get(name, ())):
                    if reads.reads(alias, column, whole_rows=facts is live):
                        _blocked(f"views.{view.name}", f"{name}.{column}")


def _routine_types(facts: Dependencies, kept: set[str]) -> None:
    for routine in facts.content.functions:
        if routine.id not in kept:
            continue
        path = f"functions.{routine.name}"
        try:
            refs = SourceReferences()
            refs(parse_sql(routine.definition))
        except (ParseError, RecursionError) as error:
            raise DesignValidationError(
                f"Cannot verify type dependencies for {path}.",
                details={"object": path},
            ) from error
        facts.record(routine.id, path, refs)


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
            _routine_types(facts, {routine.id for routine in after.functions})
    live.prepare_sql()
    desired.prepare_sql(live)
    _check_columns(live, desired, live_tables)
    if not removed_relations and not removed_types:
        return

    missing_relations = removed_relations - desired.relations
    for fk in after.relationships:
        for key in (fk.source_table_id, fk.target_table_id):
            if key in removed_tables:
                _blocked(f"relationships.{fk.name}", removed_tables[key])
    old_triggers = {trigger.id: trigger for trigger in before.triggers}
    for trigger in after.triggers:
        # A same-name table with a different ID still loses its old triggers.
        retained = old_triggers.get(trigger.id) == trigger
        if trigger.relation_name in (
            removed_relations if retained else missing_relations
        ):
            _blocked(
                f"triggers.{trigger.relation_name}.{trigger.name}",
                trigger.relation_name,
            )

    # Changed constraints and indexes detach before tables and types. Their
    # new expressions must still be checked against the final prerequisites.
    early = {check.id for table in after.tables for check in table.checks}
    early.update(index.id for table in after.tables for index in table.indexes)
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
