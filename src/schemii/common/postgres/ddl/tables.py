"""Table, column, constraint and relationship changes."""

from __future__ import annotations

from schemii.common.backends.ddl import MigrationWarning
from schemii.common.backends.design import DesignTable, SchemiiDesignContent

from ..gateway import quote_identifier
from ..rendering import (
    column_definition,
    constraint_sql,
    create_index,
    create_table,
    qualified,
    relationship_sql,
)
from .draft import (
    Draft,
    PendingStep,
    by_id,
    same_check,
    same_dependency_set,
    same_index,
)
from .expressions import same_default


def named_not_null_changes(
    before: DesignTable | None, after: DesignTable
) -> list[MigrationWarning]:
    """The catalog importer cannot attest to constraint names on reinspection."""
    columns = by_id(before.columns) if before is not None else {}
    blockers = []
    for new in after.columns:
        old = columns.get(new.id)
        previous = old.not_null_constraint_name if old is not None else None
        requested = new.not_null_constraint_name
        if previous != requested:
            blockers.append(
                MigrationWarning(
                    code="named_not_null_change_unsupported",
                    message=(
                        f"Cannot migrate {after.name}.{new.name}. PostgreSQL inspection "
                        f"cannot verify the NOT NULL constraint name {requested or previous!r}."
                    ),
                    object_path=f"tables.{after.name}.columns.{new.name}",
                )
            )
    return blockers


def tables_requiring_empty_for_required_columns(
    live: SchemiiDesignContent,
    desired: SchemiiDesignContent,
) -> frozenset[str]:
    """Return physical tables whose new required columns cannot populate rows."""

    live_tables = by_id(live.tables)
    desired_tables = by_id(desired.tables)
    required: set[str] = set()
    for table_id in set(live_tables) & set(desired_tables):
        before = live_tables[table_id]
        old_column_ids = {column.id for column in before.columns}
        for column in desired_tables[table_id].columns:
            if (
                column.id not in old_column_ids
                and not column.nullable
                and column.default_expression is None
                and column.identity is None
                and column.generated_expression is None
            ):
                required.add(before.name)
    return frozenset(required)


def plan_relationship_changes(plan: Draft) -> None:
    live_relationships = by_id(plan.live.relationships)
    desired_relationships = by_id(plan.desired.relationships)
    for identifier in sorted(set(live_relationships) | set(desired_relationships)):
        before = live_relationships.get(identifier)
        after = desired_relationships.get(identifier)
        rebuild = before is not None and (
            before.source_table_id in plan.rebuilt_ids
            or before.target_table_id in plan.rebuilt_ids
        )
        if before == after and not rebuild:
            # A type change at either end needs the same detachment as an edit.
            if before is None or (
                plan.safe_type_change_ids.isdisjoint(before.source_column_ids)
                and plan.safe_type_change_ids.isdisjoint(before.target_column_ids)
            ):
                continue
        if before is not None:
            table = plan.live_tables[before.source_table_id]
            plan.pending.append(
                PendingStep(
                    5 if rebuild else 10,
                    "relationship",
                    f"relationships.{before.name}",
                    "drop_for_physical_reorder" if rebuild else "drop",
                    f"ALTER TABLE {qualified(plan.namespace, table.name)} DROP CONSTRAINT {quote_identifier(before.name)};",
                    destructive=after is None,
                )
            )
        if after is not None:
            plan.pending.append(
                PendingStep(
                    70,
                    "relationship",
                    f"relationships.{after.name}",
                    "restore_after_physical_reorder" if rebuild else "create",
                    relationship_sql(
                        plan.namespace, after, plan.desired_tables, plan.desired_columns
                    ),
                )
            )


def _plan_table_column_changes(
    plan: Draft,
    before: DesignTable,
    after: DesignTable,
    active_name: str,
) -> None:
    before_columns = by_id(before.columns)
    after_columns = by_id(after.columns)
    for column_id in sorted(set(before_columns) | set(after_columns)):
        old = before_columns.get(column_id)
        new = after_columns.get(column_id)
        path_name = new.name if new is not None else before_columns[column_id].name
        path = f"tables.{after.name}.columns.{path_name}"
        if old is None and new is not None:
            cannot_populate = (
                not new.nullable
                and new.default_expression is None
                and new.identity is None
                and new.generated_expression is None
            )
            if cannot_populate and before.name not in plan.empty_tables:
                plan.blocking.append(
                    MigrationWarning(
                        code="required_column_population_required",
                        message=(
                            f"Adding required column {after.name}.{new.name} needs a default, "
                            "identity, generated expression, or an empty live table"
                        ),
                        object_path=path,
                    )
                )
                continue
            plan.pending.append(
                PendingStep(
                    45,
                    "column",
                    path,
                    "add",
                    f"ALTER TABLE {qualified(plan.namespace, active_name)} ADD COLUMN {column_definition(new)};",
                    owner=new.id,
                    data_movement=bool(
                        new.default_expression is not None
                        or new.identity is not None
                        or new.generated_expression is not None
                    ),
                )
            )
            continue
        if old is not None and new is None:
            plan.pending.append(
                PendingStep(
                    20,
                    "column",
                    path,
                    "drop",
                    f"ALTER TABLE {qualified(plan.namespace, active_name)} DROP COLUMN {quote_identifier(old.name)};",
                    destructive=True,
                    data_movement=True,
                )
            )
            continue
        assert old is not None and new is not None
        current_column_name = old.name
        if old.name != new.name:
            plan.pending.append(
                PendingStep(
                    42,
                    "column",
                    path,
                    "rename",
                    f"ALTER TABLE {qualified(plan.namespace, active_name)} RENAME COLUMN {quote_identifier(old.name)} TO {quote_identifier(new.name)};",
                )
            )
            current_column_name = new.name
        type_change = plan.type_changes.get(column_id)
        conversion = plan.conversions.get(column_id)
        if (
            type_change and type_change.disposition == "safe"
        ) or conversion is not None:
            dependent_generated = sorted(
                column.name
                for column in after.columns
                if column_id in column.generated_source_column_ids
            )
            dependent_views = sorted(plan.column_views.get(column_id, ()))
            if dependent_generated or dependent_views:
                dependencies = [
                    *(
                        f"generated column {after.name}.{name}"
                        for name in dependent_generated
                    ),
                    *(f"view {name}" for name in dependent_views),
                ]
                plan.blocking.append(
                    MigrationWarning(
                        code="column_type_dependency_requires_review",
                        message=(
                            f"Changing {after.name}.{new.name} requires rebuilding "
                            + ", ".join(dependencies)
                        ),
                        object_path=path,
                    )
                )
            else:
                if conversion is not None:
                    plan.pending.append(
                        PendingStep(
                            5,
                            "table",
                            f"tables.{before.name}",
                            "lock_for_conversion",
                            f"LOCK TABLE {qualified(plan.namespace, before.name)} IN ACCESS EXCLUSIVE MODE;",
                        )
                    )
                    if conversion.guard_sql:
                        plan.pending.append(
                            PendingStep(
                                46,
                                "column",
                                path,
                                "validate_conversion",
                                conversion.guard_sql,
                            )
                        )
                    if old.default_expression is not None:
                        plan.pending.append(
                            PendingStep(
                                47,
                                "column",
                                path,
                                "drop_default_for_conversion",
                                f"ALTER TABLE {qualified(plan.namespace, active_name)} ALTER COLUMN {quote_identifier(current_column_name)} DROP DEFAULT;",
                            )
                        )
                plan.pending.append(
                    PendingStep(
                        48,
                        "column",
                        path,
                        "alter_type",
                        (
                            f"ALTER TABLE {qualified(plan.namespace, active_name)} ALTER COLUMN "
                            f"{quote_identifier(current_column_name)} TYPE {conversion.target_type if conversion else new.data_type.strip()}"
                            + (f" USING {conversion.expression}" if conversion else "")
                            + ";"
                        ),
                        owner=new.id,
                        destructive=bool(
                            conversion and conversion.review.strategy == "custom"
                        ),
                        data_movement=True,
                    )
                )
        elif type_change and type_change.disposition == "blocked":
            plan.blocking.append(
                MigrationWarning(
                    code="column_type_conversion_required",
                    message=(
                        f"Changing {after.name}.{new.name} from {old.data_type} to "
                        f"{new.data_type} requires a reviewed USING expression: "
                        f"{type_change.reason}"
                    ),
                    object_path=path,
                )
            )
        if (
            old.identity != new.identity
            or old.generated_expression != new.generated_expression
            or not same_dependency_set(
                old.generated_source_column_ids,
                new.generated_source_column_ids,
            )
        ):
            plan.blocking.append(
                MigrationWarning(
                    code="column_generation_change_unsupported",
                    message=f"Changing generated or identity behavior for {after.name}.{new.name} is not yet lossless",
                    object_path=path,
                )
            )
        if (
            not same_default(old, new)
            or (conversion is not None and old.default_expression is not None)
        ) and new.generated_expression is None:
            if new.default_expression is None:
                action = "DROP DEFAULT"
            else:
                action = f"SET DEFAULT {new.default_expression.strip()}"
            plan.pending.append(
                PendingStep(
                    50,
                    "column",
                    path,
                    "alter_default",
                    f"ALTER TABLE {qualified(plan.namespace, active_name)} ALTER COLUMN {quote_identifier(current_column_name)} {action};",
                    owner=new.id if new.default_expression is not None else None,
                )
            )
        if old.nullable != new.nullable:
            action = "DROP NOT NULL" if new.nullable else "SET NOT NULL"
            plan.pending.append(
                PendingStep(
                    52,
                    "column",
                    path,
                    "alter_nullability",
                    f"ALTER TABLE {qualified(plan.namespace, active_name)} ALTER COLUMN {quote_identifier(current_column_name)} {action};",
                    data_movement=not new.nullable,
                )
            )


def _plan_table_constraint_changes(
    plan: Draft,
    before: DesignTable,
    after: DesignTable,
    active_name: str,
) -> None:
    check_types = {}
    if before.checks and after.checks:
        old_names = {column.id: column.name for column in before.columns}
        check_types = {
            column.name: column.data_type
            for column in after.columns
            if old_names.get(column.id) == column.name
            and column.id not in plan.type_changes
        }
    for category, before_items, after_items in (
        ("keys", before.keys, after.keys),
        ("checks", before.checks, after.checks),
    ):
        old_map = by_id(before_items)
        new_map = by_id(after_items)
        for item_id in sorted(set(old_map) | set(new_map)):
            old = old_map.get(item_id)
            new = new_map.get(item_id)
            if old == new or (
                category == "checks"
                and old is not None
                and new is not None
                and same_check(old, new, check_types)
            ):
                continue
            if old is not None:
                plan.pending.append(
                    PendingStep(
                        15,
                        "constraint",
                        f"tables.{after.name}.{category}.{old.name}",
                        "drop",
                        f"ALTER TABLE {qualified(plan.namespace, active_name)} DROP CONSTRAINT {quote_identifier(old.name)};",
                        destructive=new is None,
                    )
                )
            if new is not None:
                plan.pending.append(
                    PendingStep(
                        60,
                        "constraint",
                        f"tables.{after.name}.{category}.{new.name}",
                        "create",
                        constraint_sql(
                            plan.namespace, after, new, plan.desired_columns
                        ),
                        owner=new.id,
                    )
                )


def _plan_table_index_changes(
    plan: Draft,
    before: DesignTable,
    after: DesignTable,
) -> None:
    old_indexes = by_id(before.indexes)
    new_indexes = by_id(after.indexes)
    for index_id in sorted(set(old_indexes) | set(new_indexes)):
        old = old_indexes.get(index_id)
        new = new_indexes.get(index_id)
        if old == new or (old is not None and new is not None and same_index(old, new)):
            continue
        if old is not None:
            plan.pending.append(
                PendingStep(
                    12,
                    "index",
                    f"tables.{after.name}.indexes.{old.name}",
                    "drop",
                    f"DROP INDEX {qualified(plan.namespace, old.name)};",
                    destructive=new is None,
                )
            )
        if new is not None:
            plan.pending.append(
                PendingStep(
                    65,
                    "index",
                    f"tables.{after.name}.indexes.{new.name}",
                    "create",
                    create_index(plan.namespace, after, new, plan.desired_columns),
                    owner=new.id,
                )
            )


def plan_table_changes(plan: Draft) -> None:
    for identifier in sorted(set(plan.live_tables) | set(plan.desired_tables)):
        before = plan.live_tables.get(identifier)
        after = plan.desired_tables.get(identifier)
        if before is None and after is not None:
            plan.pending.append(
                PendingStep(
                    40,
                    "table",
                    f"tables.{after.name}",
                    "create",
                    create_table(plan.namespace, after, plan.desired_columns),
                    owner=after.id,
                    order=plan.desired_dependencies.table_order[after.name],
                )
            )
            for index in after.indexes:
                plan.pending.append(
                    PendingStep(
                        65,
                        "index",
                        f"tables.{after.name}.indexes.{index.name}",
                        "create",
                        create_index(
                            plan.namespace, after, index, plan.desired_columns
                        ),
                        owner=index.id,
                    )
                )
            continue
        if before is not None and after is None:
            plan.pending.append(
                PendingStep(
                    30,
                    "table",
                    f"tables.{before.name}",
                    "drop",
                    f"DROP TABLE {qualified(plan.namespace, before.name)};",
                    order=-plan.live_dependencies.table_order[before.name],
                    destructive=True,
                    data_movement=True,
                )
            )
            continue
        assert before is not None and after is not None
        active_name = before.name
        if before.name != after.name:
            plan.pending.append(
                PendingStep(
                    35,
                    "table",
                    f"tables.{before.name}",
                    "rename",
                    f"ALTER TABLE {qualified(plan.namespace, before.name)} RENAME TO {quote_identifier(after.name)};",
                )
            )
            active_name = after.name

        _plan_table_column_changes(plan, before, after, active_name)
        _plan_table_constraint_changes(plan, before, after, active_name)
        _plan_table_index_changes(plan, before, after)
