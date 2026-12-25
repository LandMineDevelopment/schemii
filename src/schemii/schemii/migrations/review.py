"""Stable evidence binding a migration approval to its immutable plan."""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict
from typing import Any, Mapping

from schemii.common.backends.ddl import DDLPlan
from schemii.common.backends.design import design_fingerprint
from schemii.common.connections.operations import TargetBinding

from .errors import MigrationServiceError
from .repository import ExecutionRecord, PlanAuthority, PlanRecord


def review_digest(
    fields: Mapping[str, Any], authority: PlanAuthority, baseline_id: str
) -> str:
    """Keep the v2 review format identical when reconstructing a queued plan."""
    assert authority.target_binding is not None

    def documents(name: str) -> list[dict[str, Any]]:
        return [item.model_dump(mode="json", by_alias=True) for item in fields[name]]

    document = {
        "version": 2,
        "targetBinding": asdict(authority.target_binding),
        "planId": fields["id"],
        "workspaceId": fields["workspace_id"],
        "workspaceRevision": fields["workspace_revision"],
        "designRevision": fields["design_revision"],
        "designFingerprint": fields["design_fingerprint"],
        "baselineId": baseline_id,
        "baselineRevision": fields["baseline_revision"],
        "catalogFingerprint": fields["catalog_fingerprint"],
        "mergedDesignFingerprint": fields["merged_design_fingerprint"],
        "connectionId": authority.connection_id,
        "connectionRevision": authority.connection_revision,
        "database": authority.database,
        "namespace": authority.namespace,
        "allowDestructive": authority.allow_destructive,
        "columnTypeConversions": documents("column_type_conversions"),
        "rebuildTableIds": sorted(authority.rebuild_table_ids),
        "requiredEmptyTables": sorted(authority.required_empty_tables),
        "columnOrderRebuilds": documents("column_order_rebuilds"),
        "steps": documents("steps"),
        "externalChanges": documents("external_changes"),
        "conflicts": documents("conflicts"),
        "warnings": documents("warnings"),
        "blockingDifferences": documents("blocking_differences"),
    }
    return hashlib.sha256(
        json.dumps(
            document,
            ensure_ascii=False,
            allow_nan=False,
            separators=(",", ":"),
            sort_keys=True,
        ).encode("utf-8")
    ).hexdigest()


def reviewed_ddl(
    record: PlanRecord, receipt: ExecutionRecord, binding: TargetBinding
) -> DDLPlan:
    """Reconstruct only the approved provider plan. Never accept client statements."""
    plan, authority = record.plan, record.authority
    if authority.target_binding is not None:
        authority.target_binding.require_current(binding)
    if (
        receipt.confirmed_review_digest != plan.review_digest
        or (
            authority.target_binding is not None
            and review_digest(dict(plan), authority, record.baseline_id)
            != plan.review_digest
        )
        or plan.catalog_fingerprint != authority.live_catalog.fingerprint
        or plan.merged_design_fingerprint
        != design_fingerprint(authority.merged_content)
        or plan.design_fingerprint != design_fingerprint(authority.desired_content)
        or plan.blocking_differences
        or plan.conflicts
        or (
            any(step.destructive for step in plan.steps)
            and not (authority.allow_destructive and receipt.destructive_confirmed)
        )
        or (plan.external_changes and not receipt.external_changes_confirmed)
    ):
        raise MigrationServiceError(
            409, "migration_review_changed", "Migration review digest does not match"
        )
    return DDLPlan(
        binding=binding,
        namespace=authority.namespace,
        catalog_fingerprint=plan.catalog_fingerprint,
        live=authority.live_content,
        desired=authority.merged_content,
        steps=tuple(plan.steps),
        conversions=tuple(plan.column_type_conversions),
        rebuilds=tuple(plan.column_order_rebuilds),
        required_empty_tables=authority.required_empty_tables,
        rebuild_table_ids=authority.rebuild_table_ids,
        blockers=tuple(plan.blocking_differences),
    )
