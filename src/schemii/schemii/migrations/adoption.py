"""Review evidence for adopting compatible changes without executing a migration."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

from schemii.common.backends.ddl import DDLPlan
from schemii.common.backends.design import SchemiiDesignContent
from schemii.common.connections.operations import TargetChangedError, TargetPermissions

from .errors import MigrationServiceError
from .models import AdoptionChange, MigrationAdoption, MigrationAdoptionRequest
from .planner import ReconciliationResult, _id_list, _item_map
from .repository import BaselineRecord, PlanRecord


def _segment(name: str) -> str:
    # Dots delimit path segments. An unquoted "order" describes the list itself.
    if name.isidentifier() and name != "order":
        return name
    return '"' + name.replace('"', '""') + '"'


def _label(item: dict[str, Any], tables: dict[str, str]) -> str:
    name = _segment(item.get("name") or item["id"])
    if "sourceTableId" in item:
        source = item["sourceTableId"]
        return f"{_segment(tables.get(source, source))}.{name}"
    if "relationName" in item:
        return f"{_segment(item['relationName'])}.{name}"
    if "identityArguments" in item:
        return f"{name}({item['identityArguments']})"
    return name


def _changes(
    before: Any,
    after: Any,
    old_tables: dict[str, str],
    new_tables: dict[str, str],
    path: str = "",
) -> Iterator[AdoptionChange]:
    """Compare actual saved values, including baseline-only deltas and order."""
    if before == after:
        return
    if isinstance(before, dict) and isinstance(after, dict):
        for key in dict.fromkeys((*before, *after)):
            child = f"{path}.{key}" if path else key
            yield from _changes(before.get(key), after.get(key), old_tables, new_tables, child)
    elif _id_list(before) and _id_list(after):
        old, new = _item_map(before), _item_map(after)
        for key in dict.fromkeys((*old, *new)):
            name = _label(new[key], new_tables) if key in new else _label(old[key], old_tables)
            yield from _changes(old.get(key), new.get(key), old_tables, new_tables, f"{path}.{name}")
        if [k for k in old if k in new] != [k for k in new if k in old]:
            yield AdoptionChange(
                object_path=f"{path}.order",
                before=[_label(item, old_tables) for item in old.values()],
                after=[_label(item, new_tables) for item in new.values()],
            )
    else:
        yield AdoptionChange(object_path=path, before=before, after=after)


def _delta(before: SchemiiDesignContent, after: SchemiiDesignContent) -> list[AdoptionChange]:
    return list(
        _changes(
            before.model_dump(mode="json", by_alias=True),
            after.model_dump(mode="json", by_alias=True),
            {table.id: table.name for table in before.tables},
            {table.id: table.name for table in after.tables},
        )
    )


def adoption_preview(
    baseline: BaselineRecord,
    desired: SchemiiDesignContent,
    reconciliation: ReconciliationResult,
    ddl: DDLPlan,
) -> MigrationAdoption | None:
    if (
        not baseline.complete
        or baseline.issues
        or not reconciliation.external_changes
        or reconciliation.conflicts
        or reconciliation.merged is None
        or not reconciliation.import_complete
        or ddl.steps
        or ddl.blockers
        or ddl.conversions
        or ddl.rebuild_table_ids
        or ddl.required_empty_tables
        or any(item.selected for item in ddl.rebuilds)
    ):
        return None
    design_changes = _delta(desired, reconciliation.merged)
    baseline_changes = _delta(baseline.content, reconciliation.live)
    if not design_changes or not baseline_changes:
        return None
    return MigrationAdoption(
        connection_id=baseline.connection_id,
        database=baseline.database,
        namespace=baseline.namespace,
        baseline_catalog_fingerprint=baseline.catalog.fingerprint,
        design_changes=design_changes,
        baseline_changes=baseline_changes,
    )


def require_adoption(record: PlanRecord, request: MigrationAdoptionRequest) -> None:
    plan = record.plan
    if (
        plan.adoption is None
        or plan.status != "reviewable"
        or not plan.complete
        or plan.drift_status != "compatible"
        or not plan.external_changes
        or not plan.requires_external_change_acknowledgement
        or plan.steps
        or plan.blocking_differences
        or plan.conflicts
        or plan.destructive
        or plan.apply_capable
        or plan.column_type_conversions
        or any(item.selected for item in plan.column_order_rebuilds)
        or record.authority.rebuild_table_ids
        or record.authority.required_empty_tables
        or record.authority.adoption_grant is None
    ):
        raise MigrationServiceError(
            409,
            "migration_adoption_unavailable",
            "Refresh the review. Only compatible external changes without SQL can be adopted.",
        )
    if request.confirm_external_changes is not True:
        raise MigrationServiceError(
            409,
            "external_changes_confirmation_required",
            "Acknowledge the reviewed design and baseline changes before adopting them.",
        )


def check_grant(record: PlanRecord, permissions: TargetPermissions) -> None:
    if (
        record.authority.adoption_grant != (permissions.role_id, permissions.grant_revision)
        or permissions.revoked
        or (record.observed_permissions is not None and record.observed_permissions.revoked)
    ):
        raise TargetChangedError()
