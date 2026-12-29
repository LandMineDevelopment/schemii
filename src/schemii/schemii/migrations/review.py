"""Stable evidence binding a migration approval to its immutable plan."""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict
from typing import Any, Mapping

from schemii.common.backends import registry
from schemii.common.backends.ddl import DDLDialect, DDLPlan
from schemii.common.backends.design import SchemiiDesignContent, design_fingerprint
from schemii.common.backends.schema import SchemaModel
from schemii.common.connections.operations import TargetBinding

from .errors import MigrationServiceError
from .planner import catalog_design, preserve_column_display_order
from .repository import ExecutionRecord, PlanAuthority, PlanRecord


def review_digest(
    fields: Mapping[str, Any], authority: PlanAuthority, baseline_id: str
) -> str:
    """Bind the reviewed statements and their lock inputs to the inspected target."""
    if authority.target_binding is None or not authority.target_identity:
        raise MigrationServiceError(
            409,
            "migration_review_changed",
            "Refresh the migration review to verify its target",
        )

    def documents(name: str) -> list[dict[str, Any]]:
        return [item.model_dump(mode="json", by_alias=True) for item in fields[name]]

    document = {
        "version": 3,
        "targetBinding": asdict(authority.target_binding),
        "targetIdentity": authority.target_identity,
        "liveDesignFingerprint": design_fingerprint(authority.live_content),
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
    # Leave the signed document of existing DDL approvals and recovery receipts
    # intact. Only an explicit adoption review authorizes this checkpoint.
    if adoption := fields.get("adoption"):
        document["adoption"] = {
            "preview": adoption.model_dump(mode="json", by_alias=True),
            "grant": authority.adoption_grant,
            "baselineFingerprint": design_fingerprint(authority.baseline_content),
            "expiresAt": fields["expires_at"].isoformat(),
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


def require_review(
    record: PlanRecord, binding: TargetBinding, confirmed_digest: str
) -> dict[str, Any]:
    """Require an intact approval before reservation and again before dispatch."""
    plan, authority = record.plan, record.authority
    if (
        confirmed_digest != plan.review_digest
        or authority.target_binding != binding
        or not isinstance(authority.target_identity, dict)
        or review_digest(dict(plan), authority, record.baseline_id)
        != plan.review_digest
        or plan.catalog_fingerprint != authority.live_catalog.fingerprint
        or plan.merged_design_fingerprint
        != design_fingerprint(authority.merged_content)
        or plan.design_fingerprint != design_fingerprint(authority.desired_content)
    ):
        raise MigrationServiceError(
            409,
            "migration_review_changed",
            "Refresh the migration review to verify its target and steps",
        )
    return authority.target_identity


def reviewed_ddl(
    record: PlanRecord, receipt: ExecutionRecord, binding: TargetBinding
) -> DDLPlan:
    """Reconstruct only the approved provider plan. Never accept client statements."""
    plan = record.plan
    ddl = reviewed_plan(record, binding, receipt.confirmed_review_digest)
    if (
        receipt.owner_id != record.owner_id
        or receipt.execution.workspace_id != plan.workspace_id
        or receipt.execution.plan_id != plan.id
        or plan.blocking_differences
        or plan.conflicts
        or (
            any(step.destructive for step in plan.steps)
            and not (record.authority.allow_destructive and receipt.destructive_confirmed)
        )
        or (plan.external_changes and not receipt.external_changes_confirmed)
    ):
        raise MigrationServiceError(
            409, "migration_review_changed", "Migration review digest does not match"
        )
    return ddl


def reviewed_plan(record: PlanRecord, binding: TargetBinding, digest: str) -> DDLPlan:
    plan, authority = record.plan, record.authority
    identity = require_review(record, binding, digest)
    return DDLPlan(
        binding=binding,
        target_identity=identity,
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


def _result_mismatch(details: dict[str, Any]) -> MigrationServiceError:
    return MigrationServiceError(
        409,
        "migration_result_mismatch",
        "PostgreSQL did not produce the complete reviewed schema; the transaction was rolled back",
        details=details,
    )


def verified_design(
    ddl: DDLPlan, catalog: SchemaModel, dialect: DDLDialect
) -> SchemiiDesignContent:
    """Prove the catalog represents the approved result, including physical order."""
    try:
        inspected_candidate, issues, complete = catalog_design(catalog, ddl.desired)
    except MigrationServiceError as error:
        if error.code != "unsupported_design_import":
            raise
        # Failure to represent the inspected result rejects the precommit
        # verification just like any other difference from the approved plan.
        raise _result_mismatch(error.details) from error
    comparison = dialect.compare_ddl(ddl, inspected_candidate)
    candidate = preserve_column_display_order(inspected_candidate, ddl.desired)
    if (
        not complete
        or issues
        or comparison.remaining_step_count
        or comparison.blockers
        or comparison.physical_order_mismatches
    ):
        raise _result_mismatch(
            {
                "remainingStepCount": comparison.remaining_step_count,
                "issues": [
                    item.model_dump(mode="json", by_alias=True) for item in issues
                ],
                "blockers": [
                    item.model_dump(mode="json", by_alias=True)
                    for item in comparison.blockers
                ],
                "physicalOrderMismatches": list(comparison.physical_order_mismatches),
            },
        )
    return candidate


def bound_intent(receipt: ExecutionRecord) -> dict[str, Any] | None:
    """Identify the transaction before interpreting either commit or rollback."""
    intended = receipt.intended_result
    execution = receipt.execution
    if (
        not isinstance(intended, dict)
        or not execution.transaction_id
        or intended.get("transactionId") != execution.transaction_id
        or intended.get("executionId") != execution.id
        or intended.get("reviewDigest") != receipt.confirmed_review_digest
    ):
        return None
    return intended


def verified_result(
    record: PlanRecord, receipt: ExecutionRecord, binding: TargetBinding
) -> tuple[SchemaModel, SchemiiDesignContent] | None:
    """Recover only a complete receipt from this execution of the reviewed plan."""
    intended = bound_intent(receipt)
    if (
        intended is None
        or receipt.execution.completed_step_count != len(record.plan.steps)
        or not receipt.target_identity
        or receipt.target_identity != record.authority.target_identity
    ):
        return None
    live = record.authority.live_catalog
    dialect = registry.dialect(live.engine, live.version)
    if not isinstance(dialect, DDLDialect):
        return None
    try:
        ddl = reviewed_ddl(record, receipt, binding)
        catalog = dialect.load_schema(
            json.dumps(intended["catalog"], ensure_ascii=False)
        )
        content = SchemiiDesignContent.model_validate(intended["content"])
        if (
            catalog.engine != live.engine
            or catalog.version != live.version
            or catalog.database != live.database
            or catalog.namespace != live.namespace
            or catalog.fingerprint != intended["catalogFingerprint"]
            or design_fingerprint(content) != intended["designFingerprint"]
        ):
            return None
        candidate = verified_design(ddl, catalog, dialect)
        if candidate != content:
            return None
    except (MigrationServiceError, KeyError, ValueError, TypeError):
        return None
    return catalog, candidate
