"""Compile an ordered change set and verify the schema before commit."""

from __future__ import annotations

import re
from typing import AbstractSet, Mapping, Sequence

from pglast import parse_sql
from pglast.enums import FunctionParameterMode
from pglast.parser import ParseError
from pglast.stream import RawStream, maybe_double_quote_name
from pglast.visitors import referenced_relations

from schemii.common.backends import TargetIdentity
from schemii.common.backends.ddl import (
    DDLComparison,
    DDLPlan,
    MigrationStep,
    MigrationWarning,
)
from schemii.common.backends.design import (
    DesignFunction,
    DesignTrigger,
    DesignValidationError,
    DesignView,
    SchemiiDesignContent,
)

from ..designs.validation import validate_table_sources
from ..gateway import quote_identifier
from .conversions import CompiledConversion
from .draft import (
    Draft,
    PendingStep,
    by_id,
    column_type_changes,
    dependent_views_by_table,
    qualified,
    statement,
    table_maps,
)
from .rebuilds import (
    ColumnOrderDifference,
    physical_column_order_mismatches,
    plan_physical_column_rebuilds,
)
from .tables import plan_relationship_changes, plan_table_changes


_CREATE_ROUTINE = re.compile(r"^\s*CREATE\s+(FUNCTION|PROCEDURE)\b", re.IGNORECASE)


def _routine_parameters_require_migration(
    before: DesignFunction, after: DesignFunction
) -> bool:
    """Check declarations omitted from the routine's identity/return metadata.

    In particular, RETURNS record hides the shape of OUT parameters. PostgreSQL
    also forbids changing existing input names and removing argument defaults.
    Body edits, changed default expressions, and naming unnamed inputs are safe
    with respect to this check.
    """
    old_parameters = parse_sql(before.definition)[0].stmt.parameters or ()
    new_parameters = parse_sql(after.definition)[0].stmt.parameters or ()
    if len(old_parameters) != len(new_parameters):
        return True
    input_modes = {
        FunctionParameterMode.FUNC_PARAM_DEFAULT,
        FunctionParameterMode.FUNC_PARAM_IN,
    }
    for old, new in zip(old_parameters, new_parameters):
        old_mode = (
            FunctionParameterMode.FUNC_PARAM_IN if old.mode in input_modes else old.mode
        )
        new_mode = (
            FunctionParameterMode.FUNC_PARAM_IN if new.mode in input_modes else new.mode
        )
        if old_mode != new_mode or RawStream()(old.argType) != RawStream()(new.argType):
            return True
        if old.name != new.name and (
            old.name is not None or old_mode not in input_modes
        ):
            return True
        if old.defexpr is not None and new.defexpr is None:
            return True
    return False


def _plan_type_changes(plan: Draft) -> None:
    live_types = by_id(plan.live.types)
    desired_types = by_id(plan.desired.types)
    for identifier in sorted(set(live_types) | set(desired_types)):
        before = live_types.get(identifier)
        after = desired_types.get(identifier)
        if before == after:
            continue
        if before is None and after is not None:
            plan.pending.append(
                PendingStep(
                    38,
                    "type",
                    f"types.{after.name}",
                    "create",
                    statement(after.definition),
                )
            )
        elif before is not None and after is None:
            plan.pending.append(
                PendingStep(
                    32,
                    "type",
                    f"types.{before.name}",
                    "drop",
                    f"DROP {'DOMAIN' if before.kind == 'domain' else 'TYPE'} {qualified(plan.namespace, before.name)};",
                    destructive=True,
                )
            )
        elif after is not None:
            plan.blocking.append(
                MigrationWarning(
                    code="type_replacement_unsupported",
                    message=f"Changing type {after.name} requires a specialized PostgreSQL type migration",
                    object_path=f"types.{after.name}",
                )
            )


def _plan_function_changes(plan: Draft) -> None:
    live_functions = by_id(plan.live.functions)
    desired_functions = by_id(plan.desired.functions)
    for identifier in sorted(set(live_functions) | set(desired_functions)):
        before: DesignFunction | None = live_functions.get(identifier)
        after: DesignFunction | None = desired_functions.get(identifier)
        if before == after:
            continue
        if before is not None and after is not None:
            # A stable design ID does not make a new PostgreSQL identity a
            # replacement. Do not leave the old routine behind or implicitly
            # drop it without analyzing dependents and preserving privileges.
            if (before.kind, before.name, before.identity_arguments) != (
                after.kind,
                after.name,
                after.identity_arguments,
            ):
                plan.blocking.append(
                    MigrationWarning(
                        code="routine_identity_change_unsupported",
                        message=(
                            f"Changing the name, kind, or input types of {before.name} "
                            "requires a dependency-aware routine migration; restore the "
                            "original identity before applying this design."
                        ),
                        object_path=f"functions.{after.name}({after.identity_arguments})",
                    )
                )
                continue
            if before.return_type != after.return_type:
                plan.blocking.append(
                    MigrationWarning(
                        code="routine_return_type_change_unsupported",
                        message=(
                            f"Changing the return type of {before.name} requires a "
                            "dependency-aware drop and recreation; restore the original "
                            "return type before applying this design."
                        ),
                        object_path=f"functions.{after.name}({after.identity_arguments})",
                    )
                )
                continue
            if _routine_parameters_require_migration(before, after):
                plan.blocking.append(
                    MigrationWarning(
                        code="routine_parameter_change_unsupported",
                        message=(
                            f"Changing parameter declarations of {before.name} requires "
                            "a dependency-aware routine migration; restore the original "
                            "parameter declarations before applying this design."
                        ),
                        object_path=f"functions.{after.name}({after.identity_arguments})",
                    )
                )
                continue
        if before is not None and after is None:
            kind = "PROCEDURE" if before.kind == "procedure" else "FUNCTION"
            plan.pending.append(
                PendingStep(
                    18,
                    before.kind,
                    f"functions.{before.name}({before.identity_arguments})",
                    "drop",
                    f"DROP {kind} {qualified(plan.namespace, before.name)}({before.identity_arguments.strip()});",
                    destructive=True,
                )
            )
        if after is not None:
            source = statement(after.definition)
            operation = "create"
            if before is not None:
                source = _CREATE_ROUTINE.sub(
                    lambda match: f"CREATE OR REPLACE {match.group(1).upper()}",
                    source,
                    count=1,
                )
                operation = "replace"
            plan.pending.append(
                PendingStep(
                    55,
                    after.kind,
                    f"functions.{after.name}({after.identity_arguments})",
                    operation,
                    source,
                )
            )


def _plan_view_changes(plan: Draft) -> None:
    live_views = by_id(plan.live.views)
    desired_views = by_id(plan.desired.views)
    for identifier in sorted(set(live_views) | set(desired_views)):
        before: DesignView | None = live_views.get(identifier)
        after: DesignView | None = desired_views.get(identifier)
        if before == after:
            continue
        if (
            before is not None
            and after is not None
            and (before.kind, before.name) != (after.kind, after.name)
        ):
            plan.blocking.append(
                MigrationWarning(
                    code="view_identity_change_unsupported",
                    message=(
                        f"Changing the name or kind of view {before.name} requires a "
                        "dependency-aware view migration; restore the original name "
                        "and kind before applying this design."
                    ),
                    object_path=f"views.{after.name}",
                )
            )
            continue
        if before is not None and after is None:
            kind = "MATERIALIZED VIEW" if before.kind == "materialized_view" else "VIEW"
            plan.pending.append(
                PendingStep(
                    14,
                    before.kind,
                    f"views.{before.name}",
                    "drop",
                    f"DROP {kind} {qualified(plan.namespace, before.name)};",
                    destructive=True,
                )
            )
        if after is not None:
            if after.kind == "materialized_view" and before is not None:
                plan.blocking.append(
                    MigrationWarning(
                        code="materialized_view_replacement_unsupported",
                        message=f"Replacing materialized view {after.name} requires preservation analysis",
                        object_path=f"views.{after.name}",
                    )
                )
                continue
            # Resolve actual PostgreSQL identifiers and query-local CTEs. A
            # source in a different schema may legitimately have this name.
            name = maybe_double_quote_name(after.name)
            local = f"{maybe_double_quote_name(plan.namespace)}.{name}"
            try:
                sources = referenced_relations(after.definition)
            except ParseError:
                plan.blocking.append(
                    MigrationWarning(
                        code="invalid_view_definition",
                        message=f"PostgreSQL could not parse the query for {after.name}.",
                        object_path=f"views.{after.name}",
                    )
                )
                continue
            if name in sources or any(
                source == local or source.endswith(f".{local}") for source in sources
            ):
                plan.blocking.append(
                    MigrationWarning(
                        code="recursive_reference",
                        message=(
                            f"View {after.name} refers to itself. Choose a different "
                            "source table or view before applying this migration."
                        ),
                        object_path=f"views.{after.name}",
                    )
                )
                continue
            prefix = (
                "CREATE OR REPLACE VIEW"
                if before is not None
                else (
                    "CREATE MATERIALIZED VIEW"
                    if after.kind == "materialized_view"
                    else "CREATE VIEW"
                )
            )
            sql = f"{prefix} {qualified(plan.namespace, after.name)} AS\n{after.definition.strip().rstrip(';')}"
            if after.kind == "materialized_view":
                sql += "\nWITH DATA" if after.populate_on_create else "\nWITH NO DATA"
            plan.pending.append(
                PendingStep(
                    75,
                    after.kind,
                    f"views.{after.name}",
                    "replace" if before else "create",
                    sql + ";",
                )
            )


def _plan_trigger_changes(plan: Draft) -> None:
    live_triggers = by_id(plan.live.triggers)
    desired_triggers = by_id(plan.desired.triggers)
    for identifier in sorted(set(live_triggers) | set(desired_triggers)):
        before: DesignTrigger | None = live_triggers.get(identifier)
        after: DesignTrigger | None = desired_triggers.get(identifier)
        if before == after:
            continue
        if before is not None:
            plan.pending.append(
                PendingStep(
                    11,
                    "trigger",
                    f"triggers.{before.relation_name}.{before.name}",
                    "drop",
                    f"DROP TRIGGER {quote_identifier(before.name)} ON {qualified(plan.namespace, before.relation_name)};",
                    destructive=after is None,
                )
            )
        if after is not None:
            plan.pending.append(
                PendingStep(
                    80,
                    "trigger",
                    f"triggers.{after.relation_name}.{after.name}",
                    "create",
                    statement(after.definition),
                )
            )


def _finalize_migration_plan(
    plan: Draft,
) -> tuple[list[MigrationStep], list[MigrationWarning]]:
    """Deduplicate phase/SQL pairs, then order phases before assigning indices.

    Planner phase bands are: 1–10 for locks, rebuild staging, and dependency
    detachment; 11–35 for removing or renaming existing objects; 38–45 for
    creating types, tables, and columns; 46–52 for conversion checks and column
    alterations; 55–65 for routines, constraints, and indexes; and 70–80 for
    recreating relationships, views, and triggers. Within a phase, stable paths
    and operation names make output deterministic.
    """

    unique_pending: dict[tuple[int, str], PendingStep] = {}
    for item in plan.pending:
        unique_pending.setdefault((item.phase, item.sql), item)
    ordered = sorted(
        unique_pending.values(),
        key=lambda item: (item.phase, item.order, item.path, item.operation),
    )
    steps = [
        MigrationStep(
            index=index,
            object_kind=item.kind,
            object_path=item.path,
            operation=item.operation,
            sql=item.sql,
            destructive=item.destructive,
            requires_lock=item.requires_lock,
            data_movement=item.data_movement,
        )
        for index, item in enumerate(ordered, start=1)
    ]
    return steps, plan.blocking


def compile_migration_steps(
    namespace: str,
    live: SchemiiDesignContent,
    desired: SchemiiDesignContent,
    *,
    empty_tables: AbstractSet[str] = frozenset(),
    rebuild_table_ids: AbstractSet[str] = frozenset(),
    populated_rebuild_table_ids: AbstractSet[str] = frozenset(),
    column_type_conversions: Mapping[str, CompiledConversion] | None = None,
    order_differences: Sequence[ColumnOrderDifference] | None = None,
) -> tuple[list[MigrationStep], list[MigrationWarning]]:
    """Compile a conservative exact delta from reviewed live to merged desired.

    The passes are grouped by object kind for review. Their phase numbers define
    execution order; equal-phase ties retain the historical path/operation order
    during finalization. Physical column rebuilds are collected first because
    they share those same phase numbers with ordinary changes.
    """

    live_tables = by_id(live.tables)
    # Legacy saved designs can predate source validation. Never offer their
    # unresolved SQL, even if another change in the same plan is valid.
    for table in desired.tables:
        if table == live_tables.get(table.id):
            continue
        try:
            validate_table_sources(table)
        except DesignValidationError as error:
            return [], [
                MigrationWarning(
                    code="invalid_table_definition",
                    message=str(error),
                    object_path=f"tables.{table.name}",
                )
            ]
    desired_tables, desired_columns = table_maps(desired)
    type_changes = column_type_changes(live_tables, desired_tables)
    conversions = column_type_conversions or {}
    safe_type_change_ids = {
        column_id
        for column_id, decision in type_changes.items()
        if decision.disposition == "safe" or column_id in conversions
    }
    plan = Draft(
        namespace=namespace,
        live=live,
        desired=desired,
        empty_tables=empty_tables,
        live_tables=live_tables,
        desired_tables=desired_tables,
        desired_columns=desired_columns,
        type_changes=type_changes,
        dependent_views=dependent_views_by_table(namespace, live, desired)
        if safe_type_change_ids or conversions
        else {},
        safe_type_change_ids=safe_type_change_ids,
        conversions=conversions,
        pending=[],
        blocking=[],
    )
    plan_physical_column_rebuilds(
        plan, rebuild_table_ids, populated_rebuild_table_ids, order_differences
    )
    plan_relationship_changes(plan)
    plan_table_changes(plan)
    _plan_type_changes(plan)
    _plan_function_changes(plan)
    _plan_view_changes(plan)
    _plan_trigger_changes(plan)
    return _finalize_migration_plan(plan)


def compare_ddl(plan: DDLPlan, inspected: SchemiiDesignContent) -> DDLComparison:
    """Verify the logical delta separately from explicitly selected physical order."""
    remaining, blockers = compile_migration_steps(
        plan.namespace, inspected, plan.desired
    )
    mismatches = physical_column_order_mismatches(
        inspected,
        plan.desired,
        frozenset(plan.rebuild_table_ids),
    )
    return DDLComparison(len(remaining), tuple(blockers), tuple(mismatches))


def matches_legacy_target(identity: TargetIdentity, database: str) -> bool:
    """Pre-binding plans used a versioned host/port/database profile only."""
    resource = identity.resource
    return (
        resource.backend == "postgresql"
        and resource.generation is None
        and len(resource.parts) == 3
        and resource.parts[2] == database
    )
