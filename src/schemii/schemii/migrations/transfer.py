"""Copy detached objects into an existing design without creating a migration approval."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from dataclasses import asdict, replace
from datetime import datetime, timedelta, timezone

from schemii.common.backends import BackendUnavailableError, TargetOperation
from schemii.common.backends.ddl import (
    AdoptionSession, DDLPlan, DDLPlanningError, DDLRequest, DDLSession, MigrationWarning,
)
from schemii.common.backends.design import (
    DesignValidationError, SchemiiDesignContent, design_fingerprint,
)
from schemii.common.backends.errors import GatewayError, MigrationStaleError
from schemii.common.backends.schema import SchemaModel
from schemii.common.connections.operations import (
    AuthorizedTarget, TargetChangedError, TargetPermissions,
)
from schemii.common.connections.service import LockedConnection, ProductConnectionAccess
from schemii.common.connections.store import WriteCancelledError, WriteCheck
from schemii.schemii.designs.identity import aligned_content, identities
from schemii.schemii.designs.service import DesignService
from schemii.schemii.designs.store import DesignRepository
from schemii.schemii.workspaces.store import WorkspaceNotFoundError, WorkspaceRepository

from .adoption import _delta
from .errors import MigrationServiceError, migration_repository_conflict, migration_storage_error
from .execution import TARGET_ERRORS, migration_target_error
from .planner import _identifier, reconcile_designs
from .reconciliation import publish_transfer
from .repository import MigrationConflictError, MigrationRepository, MigrationStorageUnavailableError
from .transfer_models import (
    TransferConfirm, TransferInputs, TransferPreview, TransferRequest, TransferResult, TransferReview,
)


def _union(inputs: TransferInputs) -> SchemiiDesignContent:
    """Share identical complete objects. Never reconcile competing detached edits by guessing."""
    current = inputs.current.content
    editor = DesignService.authored(current)
    editor.dialect.validate_design(inputs.original.content)
    if not identities(inputs.baseline.content).items() <= identities(current).items():
        raise DesignValidationError(
            "The destination has pending deletions or renames. Resolve them in its migration review first."
        )

    def new_id(old: str) -> str:
        # Stable across nodes and a fresh review, independent of IDs in either workspace.
        return _identifier(old.split("_", 1)[0], inputs.target.id, inputs.current.revision, inputs.source.id, old)

    aligned = aligned_content(inputs.original.content, current, new_id=new_id)
    document = current.model_dump(mode="json")
    for category, incoming in aligned.model_dump(mode="json").items():
        existing = {item["id"]: item for item in document[category]}
        for item in incoming:
            previous = existing.get(item["id"])
            if previous is None:
                document[category].append(item)
            elif previous != item:
                raise DesignValidationError(
                    f"{category}.{item['name']} differs in the destination. "
                    "Rename the source object or reconcile the two definitions before copying."
                )
    return editor.edit(SchemiiDesignContent.model_validate(document))


def _digest(
    inputs: TransferInputs, permissions: TargetPermissions, fence: DDLPlan,
    impact: DDLPlan, preview: TransferReview,
) -> str:
    """A stateless stale-state check. Authorization always comes from the current grant."""
    baseline = inputs.baseline
    document = {
        "version": 1,
        "sourceRevision": inputs.source.revision,
        "sourceFingerprint": inputs.original.fingerprint,
        "destinationFingerprint": inputs.current.fingerprint,
        "candidate": design_fingerprint(impact.desired),
        "baseline": [baseline.id, baseline.revision, baseline.connection_revision,
                     baseline.catalog.fingerprint, design_fingerprint(baseline.content)],
        "binding": asdict(fence.binding),
        "grant": asdict(replace(permissions, lifetime=None)),
        "physical": fence.target_identity,
        "catalog": fence.catalog_fingerprint,
        "live": design_fingerprint(fence.live),
        "rebuilds": [item.model_dump(mode="json") for item in impact.rebuilds],
        "review": preview.model_dump(mode="json"),
    }
    return hashlib.sha256(json.dumps(document, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _preview(
    inputs: TransferInputs, target: AuthorizedTarget, session: DDLSession,
    catalog: SchemaModel, expires: datetime,
) -> tuple[TransferPreview, DDLPlan, SchemiiDesignContent]:
    baseline, current = inputs.baseline, inputs.current.content
    if (
        catalog.identity != target.binding.identity or catalog.database != baseline.database
        or catalog.namespace != baseline.namespace or catalog.engine != baseline.catalog.engine
        or catalog.version != baseline.catalog.version
    ):
        raise TargetChangedError()
    blocking: list[MigrationWarning] = []

    def block(code: str, message: str) -> None:
        blocking.append(MigrationWarning(code=code, message=message, object_path="schema"))

    try:
        candidate = _union(inputs)
        if candidate == current:
            block("nothing_to_copy", "The source has no new objects to copy to this destination.")
    except DesignValidationError as error:
        block("design_conflict", str(error)[:2048])
        candidate = current
    except ValueError:
        block("invalid_copy", "The combined design exceeds editor limits. Copy a smaller design.")
        candidate = current

    review = reconcile_designs(baseline.content, candidate, catalog)
    summary = inputs.target.import_summary
    if (
        not baseline.complete or baseline.issues or not summary or not summary.complete
        or summary.issues or not review.import_complete or review.warnings
    ):
        block("incomplete_import", "Use a destination with a complete catalog import and baseline.")
    source_warnings = list(getattr(inputs.source, "portable_warnings", []))
    if source_warnings:
        block("source_coverage", "Review the source warnings and use a complete design before copying.")
    drift = bool(review.external_changes or catalog.fingerprint != baseline.catalog.fingerprint)
    if drift or review.conflicts:
        block("destination_drift", "Resolve changes in the destination migration review before copying.")

    def plan(desired: SchemiiDesignContent) -> DDLPlan:
        result = session.plan_ddl(DDLRequest(catalog, review.live, desired, rebuild_table_ids=()))
        if (
            result.binding != target.binding or result.namespace != baseline.namespace
            or result.catalog_fingerprint != catalog.fingerprint or result.live != review.live
            or result.desired != desired or not result.target_identity
        ):
            raise TargetChangedError()
        return result

    # A live-to-live plan retains the physical namespace incarnation and has
    # no SQL. Only this read-only plan may enter lock_adoption.
    fence = plan(review.live)
    if (
        fence.steps or fence.blockers or fence.conversions or fence.rebuilds
        or fence.rebuild_table_ids or fence.required_empty_tables
    ):
        block("unsafe_catalog", "The live schema cannot be locked losslessly. Review the destination first.")
    impact = plan(review.merged or candidate)
    if not impact.target_identity.items() <= fence.target_identity.items():
        raise TargetChangedError()
    blocking.extend(impact.blockers)
    if (
        impact.conversions or impact.rebuilds or impact.rebuild_table_ids or impact.required_empty_tables
        or any(step.destructive or step.data_movement for step in impact.steps)
    ):
        block("unsafe_plan", "Resolve destructive changes, conversions or rebuilds in the destination first.")
    permissions = target.permissions
    details = TransferReview(
        source_workspace_id=inputs.source.id, source_design_revision=inputs.original.revision,
        source_warnings=source_warnings, target_workspace_id=inputs.target.id,
        target_workspace_revision=inputs.target.revision, target_design_revision=inputs.current.revision,
        connection_id=baseline.connection_id, database=baseline.database, namespace=baseline.namespace,
        permissions=[
            "Migration review allowed via a granted connection." if permissions.role_id
            else "Migration review allowed via your own connection.",
            "PostgreSQL write privileges are unverified. A separate migration review is required to apply SQL.",
        ],
        existing_changes=_delta(baseline.content, current), copy_changes=_delta(current, candidate),
        drift_status="conflicting" if review.conflicts else "compatible" if drift else "none",
        external_changes=review.external_changes, conflicts=review.conflicts,
        steps=list(impact.steps), warnings=review.warnings, blocking_differences=blocking,
        can_confirm=not blocking, expires_at=expires,
    )
    digest = _digest(inputs, permissions, fence, impact, details)
    return TransferPreview.model_validate(dict(details, review_digest=digest)), fence, candidate


def transfer_design(
    inputs: TransferInputs, request: TransferRequest, *, access: ProductConnectionAccess,
    repository: MigrationRepository, workspaces: WorkspaceRepository, designs: DesignRepository,
    clock: Callable[[], datetime], ttl: timedelta, check_session: WriteCheck | None,
) -> TransferPreview | TransferResult:
    baseline = inputs.baseline
    owner, profile = baseline.owner_id, baseline.connection_id
    operation = TargetOperation.MIGRATION_REVIEW
    pin: LockedConnection | None = None
    published = False
    expires = request.expires_at if isinstance(request, TransferConfirm) else clock() + ttl

    def check_expiry() -> None:
        now = clock()
        if not now < expires <= now + ttl:
            raise MigrationServiceError(409, "design_transfer_expired", "Review the copy again before saving.")

    check_expiry()
    if isinstance(request, TransferConfirm) and request.confirm_copy is not True:
        raise MigrationServiceError(409, "copy_confirmation_required", "Confirm the reviewed design copy.")
    try:
        with access.use_operation(owner, profile, operation, recheck_pin=lambda: pin) as target:
            binding, permissions = target.binding, target.permissions
            if (
                binding.actor_id != owner or binding.product != "schemii"
                or binding.identity.profile_id != profile
                or binding.identity.owner_id != (baseline.connection_owner_id or owner)
                or target.adapter.database != baseline.database or permissions.revoked
            ):
                raise TargetChangedError()

            def authorize() -> None:
                confirmed = access.check_permissions(
                    owner, profile, operation, expected=binding, locked=pin, expected_permissions=permissions,
                )
                if confirmed != (binding, permissions) or permissions.revoked:
                    raise TargetChangedError()
                if check_session is not None:
                    check_session(pin.cursor if pin else None)
                check_expiry()

            with target.adapter.session(baseline.namespace) as session:
                if not isinstance(session, DDLSession) or not isinstance(session, AdoptionSession):
                    raise BackendUnavailableError()
                catalog = session.inspect_catalog()
                preview, fence, candidate = _preview(inputs, target, session, catalog, expires.astimezone(timezone.utc))
                authorize()
                if not isinstance(request, TransferConfirm):
                    return preview

                def check_confirmation() -> None:
                    if (
                        request.confirm_copy is not True or not preview.can_confirm
                        or request.review_digest != preview.review_digest or request.expires_at != expires
                        or request.expected_design_revision != preview.source_design_revision
                        or request.target_workspace_id != preview.target_workspace_id
                        or request.expected_target_workspace_revision != preview.target_workspace_revision
                        or request.expected_target_design_revision != preview.target_design_revision
                    ):
                        raise MigrationServiceError(
                            409, "design_transfer_changed", "The copy review changed. Preview it again before saving.",
                        )

                check_confirmation()
                with session.lock_adoption(fence) as inspect:
                    def publish(locked: LockedConnection | None) -> None:
                        nonlocal pin
                        pin = locked
                        try:
                            authorize()
                            live = inspect()
                            if (
                                live.identity != binding.identity or live.database != baseline.database
                                or live.namespace != baseline.namespace or live.engine != catalog.engine
                                or live.version != catalog.version or live.fingerprint != fence.catalog_fingerprint
                            ):
                                raise MigrationStaleError(live.fingerprint)
                            authorize()
                            check_confirmation()
                        finally:
                            pin = None

                    result = publish_transfer(repository, workspaces, designs, inputs, candidate, publish)
                    published = True
                    return TransferResult(
                        workspace_id=result.workspace_id, design_revision=result.revision,
                        design_fingerprint=result.fingerprint,
                    )
    except Exception as error:
        if published:
            raise MigrationServiceError(
                409, "design_transfer_committed_reload_required",
                "The copy was saved. Reload the destination to see it.", details={"committed": True},
            ) from None
        if isinstance(error, WriteCancelledError):
            raise MigrationServiceError(409, "design_transfer_cancelled", "The design copy was cancelled.") from error
        if isinstance(error, TARGET_ERRORS):
            raise migration_target_error(error) from error
        if isinstance(error, MigrationStaleError):
            raise MigrationServiceError(409, "catalog_changed", "PostgreSQL changed. Review the copy again.") from error
        if isinstance(error, DDLPlanningError):
            raise MigrationServiceError(
                502 if error.retryable else 409, error.code, str(error), retryable=error.retryable,
            ) from error
        if isinstance(error, GatewayError):
            raise MigrationServiceError(502, "postgres_inspection_failed", str(error), retryable=True) from error
        if isinstance(error, WorkspaceNotFoundError):
            raise MigrationServiceError(404, "workspace_not_found", "Reload the design list.") from error
        if isinstance(error, MigrationConflictError):
            raise migration_repository_conflict(error) from error
        if isinstance(error, MigrationStorageUnavailableError):
            raise migration_storage_error(error) from error
        raise
