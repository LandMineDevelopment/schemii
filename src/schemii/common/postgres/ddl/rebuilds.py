"""Physical column order checks, staging and reconstruction."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from typing import AbstractSet, Sequence

from schemii.common.backends.ddl import MigrationWarning
from schemii.common.backends.design import (
    DesignCheckConstraint,
    DesignKeyConstraint,
    SchemiiDesignContent,
)

from ..gateway import quote_identifier
from ..rendering import (
    column_definition,
    constraint_sql,
    create_index,
    qualified,
    relationship_sql,
    statement,
)
from .conversions import quote_literal
from .draft import (
    Draft,
    PendingStep,
    by_id,
    dependent_views_by_table,
)
from .expressions import uses_sequence


@dataclass(frozen=True, slots=True)
class ColumnOrderDifference:
    """One logical display order that differs from PostgreSQL physical order."""

    table_id: str
    table_name: str
    current_order: tuple[str, ...]
    desired_order: tuple[str, ...]
    blocking_reasons: tuple[str, ...] = ()


def column_order_differences(
    namespace: str,
    live: SchemiiDesignContent,
    desired: SchemiiDesignContent,
) -> list[ColumnOrderDifference]:
    """Find physical-order differences without treating them as schema deltas."""

    live_tables = by_id(live.tables)
    desired_tables = by_id(desired.tables)
    live_relationships = by_id(live.relationships)
    desired_relationships = by_id(desired.relationships)
    live_triggers = by_id(live.triggers)
    desired_triggers = by_id(desired.triggers)
    differences: list[ColumnOrderDifference] = []
    views_by_table = None
    for table_id in sorted(set(live_tables) & set(desired_tables)):
        before = live_tables[table_id]
        after = desired_tables[table_id]
        current_ids = tuple(column.id for column in before.columns)
        desired_ids = tuple(column.id for column in after.columns)
        if current_ids == desired_ids:
            continue
        reasons: list[str] = []
        before_columns = by_id(before.columns)
        after_columns = by_id(after.columns)
        if set(current_ids) != set(desired_ids):
            reasons.append(
                "Apply this table's column additions or removals before rebuilding its physical order."
            )
        elif any(before_columns[item] != after_columns[item] for item in current_ids):
            reasons.append(
                "Apply this table's column edits before rebuilding its physical order."
            )
        if before.name != after.name:
            reasons.append(
                "Apply the table rename before rebuilding its physical order."
            )
        if (
            before.keys != after.keys
            or before.checks != after.checks
            or before.indexes != after.indexes
        ):
            reasons.append(
                "Apply this table's constraint and index edits before rebuilding its physical order."
            )
        for relationship_id in sorted(
            set(live_relationships) | set(desired_relationships)
        ):
            old_relationship = live_relationships.get(relationship_id)
            new_relationship = desired_relationships.get(relationship_id)
            involved = any(
                relationship is not None
                and table_id
                in {relationship.source_table_id, relationship.target_table_id}
                for relationship in (old_relationship, new_relationship)
            )
            if involved and old_relationship != new_relationship:
                reasons.append(
                    "Apply foreign-key edits involving this table before rebuilding its physical order."
                )
                break
        for trigger_id in sorted(set(live_triggers) | set(desired_triggers)):
            old_trigger = live_triggers.get(trigger_id)
            new_trigger = desired_triggers.get(trigger_id)
            involved = any(
                trigger is not None
                and trigger.relation_name in {before.name, after.name}
                for trigger in (old_trigger, new_trigger)
            )
            if involved and old_trigger != new_trigger:
                reasons.append(
                    "Apply trigger edits on this table before rebuilding its physical order."
                )
                break
        if views_by_table is None:
            views_by_table = dependent_views_by_table(namespace, live, desired)
        dependent_views = sorted(views_by_table.get(before.name, ()))
        if dependent_views:
            reasons.append(
                "Rebuild or remove dependent views first: " + ", ".join(dependent_views)
            )
        if any(column.generated_expression is not None for column in after.columns):
            reasons.append(
                "Physical reordering of generated columns is not yet lossless."
            )
        try:
            if any(
                column.default_expression is not None
                and uses_sequence(column.default_expression)
                for column in after.columns
            ):
                reasons.append(
                    "Serial-sequence defaults must be converted to identity columns before physical reordering."
                )
        except ValueError:
            reasons.append(
                "Cannot verify sequence dependencies before physical reordering."
            )
        differences.append(
            ColumnOrderDifference(
                table_id=table_id,
                table_name=after.name,
                current_order=tuple(column.name for column in before.columns),
                desired_order=tuple(column.name for column in after.columns),
                blocking_reasons=tuple(dict.fromkeys(reasons)),
            )
        )
    return differences


def physical_column_order_mismatches(
    live: SchemiiDesignContent,
    desired: SchemiiDesignContent,
    table_ids: AbstractSet[str],
) -> list[str]:
    """Return selected tables whose inspected physical order missed the review."""

    live_tables = by_id(live.tables)
    desired_tables = by_id(desired.tables)
    mismatches: list[str] = []
    for table_id in sorted(table_ids):
        before = live_tables.get(table_id)
        after = desired_tables.get(table_id)
        if (
            before is None
            or after is None
            or [item.id for item in before.columns]
            != [item.id for item in after.columns]
        ):
            mismatches.append(after.name if after is not None else table_id)
    return mismatches


def _append_column_order_rebuild(
    plan: Draft,
    table_id: str,
    *,
    contains_data: bool,
) -> None:
    """Rebuild one unchanged table's columns in place inside the migration transaction."""

    pending, namespace = plan.pending, plan.namespace
    live, desired = plan.live, plan.desired
    live_tables, desired_tables = plan.live_tables, plan.desired_tables
    desired_columns = plan.desired_columns
    before = live_tables[table_id]
    after = desired_tables[table_id]
    table_path = f"tables.{after.name}.column_order"
    qualified_table = qualified(namespace, before.name)
    pending.append(
        PendingStep(
            1,
            "table",
            table_path,
            "lock_for_physical_reorder",
            f"LOCK TABLE {qualified_table} IN ACCESS EXCLUSIVE MODE;",
            data_movement=contains_data,
        )
    )
    backup_name = (
        f"schemii_reorder_{hashlib.sha256(table_id.encode('utf-8')).hexdigest()[:20]}"
    )
    column_names = ", ".join(quote_identifier(column.name) for column in before.columns)
    if contains_data:
        pending.append(
            PendingStep(
                2,
                "table",
                table_path,
                "stage_rows_for_physical_reorder",
                (
                    f"CREATE TEMP TABLE {quote_identifier(backup_name)} ON COMMIT DROP AS "
                    f"SELECT {column_names} FROM {qualified_table};"
                ),
                data_movement=True,
            )
        )

    for relationship in live.relationships:
        if table_id not in {relationship.source_table_id, relationship.target_table_id}:
            continue
        source = live_tables[relationship.source_table_id]
        pending.append(
            PendingStep(
                5,
                "relationship",
                f"relationships.{relationship.name}",
                "drop_for_physical_reorder",
                (
                    f"ALTER TABLE {qualified(namespace, source.name)} DROP CONSTRAINT "
                    f"{quote_identifier(relationship.name)};"
                ),
            )
        )
    for trigger in live.triggers:
        if trigger.relation_name != before.name:
            continue
        pending.append(
            PendingStep(
                6,
                "trigger",
                f"triggers.{before.name}.{trigger.name}",
                "drop_for_physical_reorder",
                f"DROP TRIGGER {quote_identifier(trigger.name)} ON {qualified_table};",
            )
        )
    for index in before.indexes:
        pending.append(
            PendingStep(
                7,
                "index",
                f"tables.{before.name}.indexes.{index.name}",
                "drop_for_physical_reorder",
                f"DROP INDEX {qualified(namespace, index.name)};",
            )
        )
    original_constraints: list[DesignKeyConstraint | DesignCheckConstraint] = [
        *before.keys,
        *before.checks,
    ]
    for item in original_constraints:
        pending.append(
            PendingStep(
                8,
                "constraint",
                f"tables.{before.name}.constraints.{item.name}",
                "drop_for_physical_reorder",
                f"ALTER TABLE {qualified_table} DROP CONSTRAINT {quote_identifier(item.name)};",
            )
        )
    for ordinal, column in enumerate(before.columns):
        pending.append(
            PendingStep(
                9,
                "column",
                f"tables.{before.name}.columns.{column.name}",
                "remove_for_physical_reorder",
                f"ALTER TABLE {qualified_table} DROP COLUMN {quote_identifier(column.name)};",
                destructive=contains_data,
                data_movement=contains_data,
                order=ordinal,
            )
        )
    if contains_data:
        pending.append(
            PendingStep(
                10,
                "table",
                table_path,
                "clear_staged_rows_for_physical_reorder",
                f"TRUNCATE TABLE {qualified_table};",
                destructive=True,
                data_movement=True,
            )
        )
    for ordinal, column in enumerate(after.columns):
        pending.append(
            PendingStep(
                40,
                "column",
                f"tables.{after.name}.columns.{column.name}",
                "restore_in_physical_order",
                f"ALTER TABLE {qualified_table} ADD COLUMN {column_definition(column)};",
                data_movement=contains_data,
                order=ordinal,
            )
        )
    if contains_data:
        identity_override = (
            " OVERRIDING SYSTEM VALUE"
            if any(column.identity is not None for column in after.columns)
            else ""
        )
        pending.append(
            PendingStep(
                45,
                "table",
                table_path,
                "restore_rows_after_physical_reorder",
                (
                    f"INSERT INTO {qualified_table} ({column_names}){identity_override} "
                    f"SELECT {column_names} FROM pg_temp.{quote_identifier(backup_name)};"
                ),
                data_movement=True,
            )
        )
    for column in after.columns:
        if column.identity is None:
            continue
        sequence_lookup = (
            f"pg_get_serial_sequence({quote_literal(qualified(namespace, after.name))}, "
            f"{quote_literal(column.name)})::regclass"
        )
        pending.append(
            PendingStep(
                46,
                "column",
                f"tables.{after.name}.columns.{column.name}",
                "synchronize_identity_after_physical_reorder",
                (
                    f"SELECT setval({sequence_lookup}, "
                    f"COALESCE(GREATEST(MAX({quote_identifier(column.name)}), 1), 1), "
                    f"MAX({quote_identifier(column.name)}) IS NOT NULL) FROM {qualified_table};"
                ),
                data_movement=contains_data,
            )
        )
    rebuilt_constraints: list[DesignKeyConstraint | DesignCheckConstraint] = [
        *after.keys,
        *after.checks,
    ]
    for item in rebuilt_constraints:
        pending.append(
            PendingStep(
                60,
                "constraint",
                f"tables.{after.name}.constraints.{item.name}",
                "restore_after_physical_reorder",
                constraint_sql(namespace, after, item, desired_columns),
            )
        )
    for index in after.indexes:
        pending.append(
            PendingStep(
                65,
                "index",
                f"tables.{after.name}.indexes.{index.name}",
                "restore_after_physical_reorder",
                create_index(namespace, after, index, desired_columns),
            )
        )
    for relationship in desired.relationships:
        if table_id not in {relationship.source_table_id, relationship.target_table_id}:
            continue
        pending.append(
            PendingStep(
                70,
                "relationship",
                f"relationships.{relationship.name}",
                "restore_after_physical_reorder",
                relationship_sql(
                    namespace, relationship, desired_tables, desired_columns
                ),
            )
        )
    for trigger in desired.triggers:
        if trigger.relation_name != after.name:
            continue
        pending.append(
            PendingStep(
                80,
                "trigger",
                f"triggers.{after.name}.{trigger.name}",
                "restore_after_physical_reorder",
                statement(trigger.definition),
            )
        )


def plan_physical_column_rebuilds(
    plan: Draft,
    rebuild_table_ids: AbstractSet[str],
    populated_rebuild_table_ids: AbstractSet[str],
    differences: Sequence[ColumnOrderDifference] | None,
) -> None:
    """Plan selected physical-order rebuilds before ordinary object deltas."""

    if not rebuild_table_ids:
        return
    if differences is None:
        differences = column_order_differences(plan.namespace, plan.live, plan.desired)
    order_differences = {item.table_id: item for item in differences}
    for table_id in sorted(rebuild_table_ids):
        difference = order_differences.get(table_id)
        if difference is None:
            plan.blocking.append(
                MigrationWarning(
                    code="physical_column_order_not_available",
                    message="This table no longer has a physical column-order difference to rebuild.",
                    object_path=f"tables.{table_id}.column_order",
                )
            )
            continue
        if difference.blocking_reasons:
            plan.blocking.append(
                MigrationWarning(
                    code="physical_column_order_rebuild_blocked",
                    message=" ".join(difference.blocking_reasons),
                    object_path=f"tables.{difference.table_name}.column_order",
                )
            )
            continue
        _append_column_order_rebuild(
            plan,
            table_id,
            contains_data=table_id in populated_rebuild_table_ids,
        )
