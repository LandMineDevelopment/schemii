"""Publish explicitly resolved conflicts or a reviewed live-only checkpoint."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import datetime

from schemii.common.backends import BackendUnavailableError
from schemii.common.backends.ddl import AdoptionSession
from schemii.common.backends.errors import GatewayError, MigrationStaleError
from schemii.common.backends.schema import SchemaModel
from schemii.common.connections.operations import (
    AuthorizedTarget,
    TargetBinding,
    TargetChangedError,
    TargetOperation,
)
from schemii.common.connections.service import LockedConnection, ProductConnectionAccess
from schemii.common.connections.store import WriteCheck
from schemii.schemii.ai.source_decision import ApprovedSource
from schemii.schemii.designs.store import DesignConflictError
from schemii.schemii.workspaces.store import WorkspaceNotFoundError, WorkspaceRepository

from .adoption import check_grant, require_adoption
from .errors import MigrationServiceError, migration_repository_conflict, migration_storage_error
from .execution import (
    TARGET_ERRORS,
    check_assistant_target,
    check_plan_target,
    matches_plan_target,
    migration_target_error,
)
from .models import (
    MigrationAdoptionRequest,
    MigrationDriftResolution,
    MigrationDriftResolutionRequest,
    MigrationPlan,
)
from .planner import reconcile_designs
from .repository import (
    MigrationConflictError,
    MigrationNotFoundError,
    MigrationRepository,
    MigrationStorageUnavailableError,
    PlanRecord,
    writer_authorization,
)
from .review import require_review, reviewed_plan


def _choices(plan: MigrationPlan, request: MigrationDriftResolutionRequest) -> dict[str, str]:
    if plan.status != "blocked" or not plan.conflicts:
        raise MigrationServiceError(
            409,
            "drift_plan_not_resolvable",
            "This migration plan is not awaiting drift resolution",
        )
    conflicts = {conflict.id: conflict for conflict in plan.conflicts}
    submitted: dict[str, str] = {item.conflict_id: item.resolution for item in request.resolutions}
    if submitted.keys() != conflicts.keys():
        raise MigrationServiceError(
            422,
            "incomplete_drift_resolutions",
            "Every server-generated conflict must be resolved exactly once",
            details={
                "requiredConflictIds": sorted(conflicts),
                "submittedConflictIds": sorted(submitted),
            },
        )
    for identifier, resolution in submitted.items():
        if resolution not in conflicts[identifier].allowed_resolutions:
            raise MigrationServiceError(
                422,
                "drift_resolution_not_allowed",
                "The selected resolution is not valid for this conflict",
                details={"conflictId": identifier, "resolution": resolution},
            )
    return submitted


def _check_catalog(record: PlanRecord, binding: TargetBinding, catalog: SchemaModel) -> None:
    authority = record.authority
    if (
        catalog.identity != binding.identity
        or catalog.engine != authority.live_catalog.engine
        or catalog.version != authority.live_catalog.version
        or catalog.database != authority.database
        or catalog.namespace != authority.namespace
    ):
        raise TargetChangedError()
    if catalog.fingerprint != record.plan.catalog_fingerprint:
        raise MigrationStaleError(catalog.fingerprint)


def reconcile_review(
    access: ProductConnectionAccess,
    repository: MigrationRepository,
    workspaces: WorkspaceRepository,
    record: PlanRecord,
    request: MigrationDriftResolutionRequest | MigrationAdoptionRequest,
    *,
    clock: Callable[[], datetime],
    expected: TargetBinding | None,
    sources: tuple[ApprovedSource, ...],
    check_turn: WriteCheck | None,
) -> MigrationDriftResolution:
    owner, authority, plan = record.owner_id, record.authority, record.plan
    operation = TargetOperation.MIGRATION_REVIEW

    def check_expiry() -> None:
        if plan.expires_at <= clock():
            raise MigrationServiceError(409, "migration_plan_expired", "Refresh the migration review")

    def check_workspace() -> None:
        workspace = workspaces.get(owner, plan.workspace_id)
        if not matches_plan_target(workspace, record):
            raise MigrationServiceError(
                409, "workspace_target_changed", "Workspace target changed after review"
            )
        if workspace.revision != plan.workspace_revision:
            raise MigrationServiceError(409, "workspace_changed", "The workspace changed after review")

    try:
        binding = check_plan_target(access, record, operation)

        def check_sources(locked: LockedConnection | None = None) -> None:
            check_assistant_target(access, binding, expected, locked=locked, sources=sources)

        check_sources()
        check_expiry()
        if request.expected_design_revision != plan.design_revision:
            raise MigrationServiceError(
                409,
                "design_changed",
                "The requested design revision does not match the drift review",
                details={"reviewedDesignRevision": plan.design_revision},
            )
        if isinstance(request, MigrationAdoptionRequest):
            require_adoption(record, request)
        else:
            submitted = _choices(plan, request)
        ddl = reviewed_plan(record, binding, request.review_digest)
        check_workspace()

        def authorize(locked: LockedConnection | None) -> None:
            if locked is None:
                # The memory writer holds the workspace claim guard. SQL reads
                # the workspace and its target on the writer's own cursor.
                check_workspace()
            _, permissions = access.check_permissions(
                owner,
                authority.connection_id,
                operation,
                expected=binding,
                locked=locked,
            )
            if isinstance(request, MigrationAdoptionRequest):
                check_grant(record, permissions)
            check_sources(locked)
            check_expiry()

        pin: LockedConnection | None = None
        published = False

        @contextmanager
        def review_access() -> Iterator[AuthorizedTarget]:
            try:
                with access.use_operation(
                    owner,
                    authority.connection_id,
                    operation,
                    expected=binding,
                    check_access=lambda: check_sources(pin),
                    recheck_pin=(lambda: pin) if isinstance(request, MigrationAdoptionRequest) else None,
                ) as target:
                    yield target
            except Exception:
                if not published:
                    raise
                # A final delivery check can deny the saved contents after the
                # transaction returned. Never invite a second publication.
                raise MigrationServiceError(
                    409,
                    "migration_adoption_committed_reload_required",
                    "Live changes were saved. Reload the workspace to see the result.",
                    details={"committed": True},
                ) from None

        with review_access() as target:
            if target.binding != binding or target.adapter.database != authority.database:
                raise TargetChangedError()
            check_sources()
            with target.adapter.session(authority.namespace) as session:
                if isinstance(request, MigrationAdoptionRequest):
                    check_grant(record, target.permissions)
                    if not isinstance(session, AdoptionSession):
                        raise BackendUnavailableError()
                    with session.lock_adoption(ddl) as inspect:

                        def publish(locked: LockedConnection | None) -> None:
                            nonlocal pin
                            authorize(locked)
                            pin = locked
                            try:
                                _check_catalog(record, binding, inspect())
                            finally:
                                pin = None
                            require_adoption(record, request)
                            require_review(record, binding, request.review_digest)
                            authorize(locked)

                        result = repository.reconcile_drift(
                            record=record,
                            expected_design_revision=request.expected_design_revision,
                            resolved_content=authority.merged_content,
                            live_content=authority.live_content,
                            resolutions=[],
                            authorize=writer_authorization(publish, check_turn),
                        )
                        published = True
                        return result
                catalog = session.inspect_catalog()
                _check_catalog(record, binding, catalog)
            authorize(None)

        reconciliation = reconcile_designs(
            authority.baseline_content,
            authority.desired_content,
            catalog,
            resolutions=submitted,
        )
        unresolved = [item for item in reconciliation.conflicts if item.id not in submitted]
        if unresolved or reconciliation.merged is None:
            raise MigrationServiceError(
                409,
                "drift_resolution_incomplete",
                "The selected changes do not produce a valid lossless design",
                details={"conflicts": [item.model_dump(mode="json", by_alias=True) for item in unresolved]},
            )
        return repository.reconcile_drift(
            record=record,
            expected_design_revision=request.expected_design_revision,
            resolved_content=reconciliation.merged,
            live_content=reconciliation.live,
            resolutions=[item.model_dump(mode="json", by_alias=True) for item in request.resolutions],
            authorize=writer_authorization(authorize, check_turn),
        )
    except TARGET_ERRORS as error:
        raise migration_target_error(error) from error
    except MigrationStaleError as error:
        raise MigrationServiceError(
            409,
            "catalog_changed",
            "PostgreSQL changed again. Refresh the migration review.",
            details={"currentCatalogFingerprint": error.current_fingerprint},
        ) from error
    except GatewayError as error:
        raise MigrationServiceError(
            502, "postgres_inspection_failed", str(error), retryable=True
        ) from error
    except DesignConflictError as error:
        raise MigrationServiceError(
            409,
            "design_changed",
            "The workspace design changed during reconciliation",
            details={"currentDesignRevision": error.current_revision},
        ) from error
    except (WorkspaceNotFoundError, MigrationNotFoundError) as error:
        raise MigrationServiceError(
            404, "migration_plan_not_found", "Refresh the migration review"
        ) from error
    except MigrationConflictError as error:
        raise migration_repository_conflict(error) from error
    except MigrationStorageUnavailableError as error:
        raise migration_storage_error(error) from error
