"""Server-owned migration planning, drift reconciliation, and execution orchestration."""

from __future__ import annotations

import hashlib
import json
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

from schemii.common.backends import BackendUnavailableError, registry
from schemii.common.backends.ddl import (
    AdoptionSession, DDLDialect, DDLPlanningError, DDLRequest, DDLSession, MigrationWarning,
)
from schemii.common.backends.design import DesignValidationError, SchemiiDesignContent, design_fingerprint
from schemii.common.backends.errors import GatewayError
from schemii.common.backends.schema import SchemaModel
from schemii.common.connections.operations import TargetBinding, TargetChangedError, TargetOperation
from schemii.common.connections.service import LockedConnection, ProductConnectionAccess
from schemii.common.connections.store import WriteCheck
from schemii.common.metadata.limit_events import LimitEventRecorder
from schemii.schemii.ai.source_decision import ApprovedSource, check_approved_sources
from schemii.schemii.designs.importer import import_catalog
from schemii.schemii.designs.history import design_change_summary
from schemii.schemii.designs.models import (
    DesignBaselineResetPreview,
    DesignBaselineResetRequest,
    DesignHistoryBaseline,
    DesignHistoryMutation,
    DesignHistoryState,
    DesignHistoryTransitionRequest,
    DesignWorkspaceSnapshot,
    SchemiiDesign, SchemiiDesignReplace,
)
from schemii.schemii.designs.store import (
    DesignConflictError,
    DesignHistoryBoundaryError,
    DesignMutationBlockedError,
    DesignRepository,
    DesignWorkspaceNotFoundError,
)
from schemii.schemii.workspaces.store import (
    WorkspaceDesignBootstrap,
    WorkspaceImportBaseline,
    WorkspaceImportBaselineStore,
    WorkspaceImportTargetChangedError,
    WorkspaceNotFoundError,
    WorkspaceRepository,
)
from schemii.schemii.workspaces.models import SchemiiWorkspace, WorkspaceCreateRecord

from .adoption import adoption_preview, check_grant
from .errors import MigrationServiceError, migration_repository_conflict, migration_storage_error
from .execution import (
    TARGET_ERRORS,
    MigrationExecutionCoordinator,
    check_assistant_target,
    check_plan_target,
    matches_plan_target,
    migration_target_error,
)
from .models import (
    ColumnTypeAnalysis,
    ColumnTypeAnalysisRequest,
    MigrationAdoptionRequest,
    MigrationDriftResolution,
    MigrationDriftResolutionRequest,
    MigrationExecution,
    MigrationExecutionCreate,
    MigrationPlan,
    MigrationPlanCreate,
    MigrationReconciliationRequest,
)
from .planner import import_warnings, reconcile_designs
from .reconciliation import reconcile_review
from .review import review_digest
from .transfer import transfer_design
from .transfer_models import TransferInputs, TransferPreview, TransferRequest, TransferResult
from .repository import (
    BaselineRecord, ExecutionRecord,
    MigrationConflictError,
    MigrationNotFoundError,
    MigrationRepository,
    MigrationStorageUnavailableError,
    PlanAuthority,
    PlanRecord,
    lock_migration_target,
    writer_authorization,
)


def _install_workspace_execution_guards(
    workspaces: WorkspaceRepository,
    repository: MigrationRepository,
) -> None:
    workspace_guard = getattr(workspaces, "add_mutation_guard", None)
    if not callable(workspace_guard):
        workspace_guard = getattr(workspaces, "set_mutation_guard", None)
    if callable(workspace_guard):
        workspace_guard(repository.blocks_workspace_lifecycle)
    claim_guard = getattr(workspaces, "execution_claim_guard", None)
    install_claim_guard = getattr(repository, "set_workspace_claim_guard", None)
    if callable(claim_guard) and callable(install_claim_guard):
        install_claim_guard(claim_guard)


@dataclass(frozen=True)
class _AuthorizedImport:
    """Recheck after workspace locks, before committing the atomic baseline."""

    connections: ProductConnectionAccess
    repository: MigrationRepository
    binding: TargetBinding
    assistant_target: TargetBinding | None
    sources: tuple[ApprovedSource, ...]
    check_turn: WriteCheck | None

    def create_import_baseline(self, **values: Any) -> None:
        cursor = values["metadata_cursor"]
        # Workspace creation already holds the target row. Read its complete
        # identity on that transaction after the remaining workspace locks.
        locked = None if cursor is None else lock_migration_target(
            cursor, values.get("connection_owner_id") or values["owner_id"], values["connection_id"],
        )
        self.connections.check_operation(
            values["owner_id"], values["connection_id"],
            TargetOperation.INSPECT_CATALOG, expected=self.binding, locked=locked,
        )
        if self.assistant_target is not None:
            self.connections.check_operation(
                values["owner_id"], values["connection_id"],
                TargetOperation.AI_READ, expected=self.assistant_target, locked=locked,
            )
            check_approved_sources(self.connections, values["owner_id"], self.sources, locked=locked)
        self.repository.create_import_baseline(**values, check_turn=self.check_turn)


def _create_import_workspace(
    workspaces: WorkspaceRepository,
    baselines: WorkspaceImportBaselineStore,
    owner_id: str,
    request: WorkspaceCreateRecord,
    connection_revision: int,
    catalog: SchemaModel,
) -> SchemiiWorkspace:
    """Build and persist one imported design through its atomic repository boundary."""

    # The initial desired design and baseline share source identities. Only
    # subsequent inspections need to align new IDs against an existing design.
    imported = import_catalog(catalog)
    try:
        return workspaces.create_import(
            owner_id,
            request,
            bootstrap=WorkspaceDesignBootstrap(
                content=imported.content,
                layout=imported.layout,
                import_summary=imported.summary,
            ),
            baseline=WorkspaceImportBaseline(
                connection_revision=connection_revision,
                content=imported.content,
                catalog=catalog,
                complete=imported.summary.complete,
                issues=[
                    warning.model_dump(mode="json", by_alias=True)
                    for warning in import_warnings(imported)
                ],
            ),
            baselines=baselines,
        )
    except WorkspaceImportTargetChangedError as error:
        raise MigrationServiceError(
            409,
            "connection_changed_during_import",
            str(error),
            details={
                "expectedRevision": error.expected_revision,
                "currentRevision": error.current_revision,
                "expectedDatabase": error.expected_database,
            },
        ) from error
    except MigrationStorageUnavailableError as error:
        raise migration_storage_error(error) from error


class MigrationService:
    """Own every validation decision from target inspection through reconciliation."""

    def __init__(
        self,
        *,
        repository: MigrationRepository,
        connection_access: ProductConnectionAccess,
        workspaces: WorkspaceRepository,
        designs: DesignRepository,
        plan_ttl: timedelta = timedelta(minutes=15),
        execution_lease_ttl: timedelta = timedelta(minutes=2),
        limit_events: LimitEventRecorder | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        if plan_ttl <= timedelta(0):
            raise ValueError("migration plan TTL must be positive")
        if execution_lease_ttl <= timedelta(0):
            raise ValueError("migration execution lease TTL must be positive")
        self._repository = repository
        self._connections = connection_access
        self._workspaces = workspaces
        self._designs = designs
        self._plan_ttl = plan_ttl
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._execution_waker: Callable[[], None] | None = None
        self._execution_coordinator = MigrationExecutionCoordinator(
            repository=repository,
            connection_access=connection_access,
            workspaces=workspaces,
            designs=designs,
            lease_ttl=execution_lease_ttl,
            limit_events=limit_events,
            clock=self._clock,
        )
        _install_workspace_execution_guards(self._workspaces, self._repository)

    def set_connection_access(self, connection_access: ProductConnectionAccess) -> None:
        """Set the product-scoped access used by this service and its worker."""

        self._connections = connection_access
        self._execution_coordinator.set_connection_access(connection_access)

    @property
    def execution_coordinator(self) -> MigrationExecutionCoordinator:
        return self._execution_coordinator

    def set_execution_waker(self, waker: Callable[[], None] | None) -> None:
        self._execution_waker = waker

    def create_import_workspace(
        self,
        owner_id: str,
        request: WorkspaceCreateRecord,
        binding: TargetBinding,
        catalog: SchemaModel,
        *,
        expected: TargetBinding | None = None,
        sources: tuple[ApprovedSource, ...] = (),
        check_turn: WriteCheck | None = None,
    ) -> SchemiiWorkspace:
        """Atomically persist one inspected catalog as a targeted design baseline."""

        try:
            if (
                request.connection_id is None
                or (request.connection_owner_id or owner_id) != binding.identity.owner_id
                or binding.product != "schemii"
                or binding.identity.resource.backend != catalog.engine
                or catalog.identity != binding.identity
                or request.database != catalog.database
                or request.namespace != catalog.namespace
            ):
                raise TargetChangedError()
            self._connections.check_operation(
                owner_id, request.connection_id, TargetOperation.INSPECT_CATALOG, expected=binding,
            )
            return _create_import_workspace(
                self._workspaces,
                _AuthorizedImport(self._connections, self._repository, binding, expected, sources, check_turn),
                owner_id,
                request,
                binding.identity.revision,
                catalog,
            )
        except TARGET_ERRORS as error:
            raise migration_target_error(error) from error

    def design_history_state(self, owner_id: str, workspace_id: str) -> DesignHistoryState:
        """Return the durable cursor relative to the server-owned sync point."""

        self._workspace(owner_id, workspace_id)
        baseline, _ = self._design_baseline(owner_id, workspace_id)
        return self._designs.history_state(owner_id, workspace_id, baseline)

    def design_snapshot(
        self,
        owner_id: str,
        workspace_id: str,
    ) -> DesignWorkspaceSnapshot:
        """Return all editable-design client state from one repository snapshot."""

        self._workspace(owner_id, workspace_id)
        baseline, _ = self._design_baseline(owner_id, workspace_id)
        return self._designs.snapshot(owner_id, workspace_id, baseline)

    def undo_design(
        self,
        owner_id: str,
        workspace_id: str,
        request: DesignHistoryTransitionRequest,
    ) -> DesignHistoryMutation:
        return self._move_design_history(owner_id, workspace_id, request, "undo")

    def redo_design(
        self,
        owner_id: str,
        workspace_id: str,
        request: DesignHistoryTransitionRequest,
    ) -> DesignHistoryMutation:
        return self._move_design_history(owner_id, workspace_id, request, "redo")

    def preview_baseline_reset(
        self, owner_id: str, workspace_id: str
    ) -> DesignBaselineResetPreview:
        """Derive the exact metadata-only reset without mutating either database."""

        self._workspace(owner_id, workspace_id)
        design = self._design(owner_id, workspace_id)
        baseline, target = self._design_baseline(owner_id, workspace_id)
        if not baseline.complete:
            raise MigrationServiceError(
                409,
                "baseline_reset_incomplete",
                "The PostgreSQL baseline is incomplete and cannot be restored losslessly",
            )
        summary = design_change_summary(design.content, target)
        if summary.change_count == 0:
            raise MigrationServiceError(
                409,
                "design_already_at_baseline",
                "The desired design already matches its baseline",
            )
        digest = self._baseline_reset_digest(
            workspace_id, design.revision, design.fingerprint, baseline, summary
        )
        return DesignBaselineResetPreview(
            design_revision=design.revision,
            baseline=baseline,
            summary=summary,
            review_digest=digest,
        )

    def reset_design_to_baseline(
        self,
        owner_id: str,
        workspace_id: str,
        request: DesignBaselineResetRequest,
    ) -> DesignHistoryMutation:
        """Apply exactly the reviewed reset to desired metadata; PostgreSQL is untouched."""

        preview = self.preview_baseline_reset(owner_id, workspace_id)
        if (
            request.expected_design_revision != preview.design_revision
            or request.baseline_id != preview.baseline.id
            or request.baseline_revision != preview.baseline.revision
            or request.review_digest != preview.review_digest
        ):
            raise MigrationServiceError(
                409,
                "baseline_reset_review_changed",
                "The design or baseline changed after the reset was reviewed",
                details={
                    "currentDesignRevision": preview.design_revision,
                    "currentBaselineId": preview.baseline.id,
                    "currentBaselineRevision": preview.baseline.revision,
                },
            )
        _, target = self._design_baseline(owner_id, workspace_id)
        try:
            self._designs.replace(
                owner_id,
                workspace_id,
                SchemiiDesignReplace(
                    expected_design_revision=request.expected_design_revision,
                    content=target,
                ),
                operation_kind="baseline_reset",
                expected_baseline_id=(
                    None if preview.baseline.kind == "workspace_start" else preview.baseline.id
                ),
            )
        except DesignConflictError as error:
            raise MigrationServiceError(
                409,
                "design_changed",
                "The desired design changed after the reset was reviewed",
                details={"currentDesignRevision": error.current_revision},
            ) from error
        except DesignMutationBlockedError as error:
            raise MigrationServiceError(409, "design_mutation_blocked", str(error)) from error
        except DesignValidationError as error:
            code = "baseline_changed" if error.details.get("reason") == "baseline_changed" else "invalid_design"
            raise MigrationServiceError(409, code, str(error), details=error.details) from error
        return self._history_mutation(owner_id, workspace_id)

    def transfer_design(
        self, owner_id: str, source_id: str, request: TransferRequest,
        *, check_session: WriteCheck | None = None,
    ) -> TransferPreview | TransferResult:
        source = self._workspace(owner_id, source_id)
        if source.connection_id is not None or source_id == request.target_workspace_id:
            raise MigrationServiceError(409, "detached_design_required", "Choose a detached source design.")
        original = self._design(owner_id, source_id)
        if original.revision != request.expected_design_revision:
            raise MigrationServiceError(409, "design_changed", "Reload the saved source and review again.")
        target = self._review_target(
            owner_id, request.target_workspace_id, request.expected_target_workspace_revision,
            request.expected_target_design_revision,
        )
        return transfer_design(
            TransferInputs(source, original, *target), request, access=self._connections,
            repository=self._repository, workspaces=self._workspaces, designs=self._designs,
            clock=self._clock, ttl=self._plan_ttl, check_session=check_session,
        )

    def _review_target(
        self, owner_id: str, workspace_id: str, workspace_revision: int, design_revision: int,
    ) -> tuple[SchemiiWorkspace, SchemiiDesign, BaselineRecord]:
        workspace = self._workspace(owner_id, workspace_id)
        if workspace.revision != workspace_revision:
            raise MigrationServiceError(409, "workspace_changed", "The workspace changed. Refresh the review.")
        if (
            workspace.connection_id is None
            or workspace.database is None
            or workspace.namespace is None
        ):
            raise MigrationServiceError(
                409,
                "database_design_required",
                "Migrations are available only in editable designs created from PostgreSQL",
            )
        try:
            execution_unsettled = self._repository.blocks_workspace_lifecycle(
                owner_id, workspace_id
            )
        except MigrationStorageUnavailableError as error:
            raise migration_storage_error(error) from error
        if execution_unsettled:
            raise MigrationServiceError(
                409,
                "migration_execution_active",
                "Finish or reconcile the current migration execution before creating another review",
            )
        design = self._design(owner_id, workspace_id)
        if design.revision != design_revision:
            raise MigrationServiceError(
                409,
                "design_changed",
                "The desired design changed after it was opened",
                details={"currentDesignRevision": design.revision},
            )

        try:
            baseline = self._repository.current_baseline(owner_id, workspace_id)
        except MigrationStorageUnavailableError as error:
            raise migration_storage_error(error) from error
        if baseline is None:
            raise MigrationServiceError(
                409,
                "migration_baseline_missing",
                "The database-derived workspace is missing its original PostgreSQL baseline",
                details={"workspaceId": workspace_id},
            )
        if (
            baseline.owner_id != owner_id or baseline.workspace_id != workspace_id
            or baseline.connection_id != workspace.connection_id
            or baseline.database != workspace.database or baseline.namespace != workspace.namespace
            or (baseline.connection_owner_id or owner_id) != (workspace.connection_owner_id or owner_id)
        ):
            raise MigrationServiceError(409, "workspace_target_changed", "The workspace PostgreSQL identity differs from its baseline")
        return workspace, design, baseline

    def create_plan(
        self,
        owner_id: str,
        workspace_id: str,
        request: MigrationPlanCreate,
        *,
        expected: TargetBinding | None = None,
        sources: tuple[ApprovedSource, ...] = (),
        check_turn: WriteCheck | None = None,
    ) -> MigrationPlan:
        """An assistant-supplied binding also requires AI read access throughout review."""
        workspace, design, baseline = self._review_target(
            owner_id, workspace_id, request.expected_workspace_revision, request.expected_design_revision,
        )
        assert workspace.connection_id and workspace.database and workspace.namespace

        # Admission checks run before the target is yielded and again on
        # the resolved binding after a gateway wait.
        binding = expected

        def check_assistant(locked: LockedConnection | None = None) -> None:
            if binding is not None:
                check_assistant_target(self._connections, binding, expected, locked=locked, sources=sources)
            elif sources:
                raise TargetChangedError()

        operation = TargetOperation.MIGRATION_REVIEW
        try:
            with self._connections.use_operation(
                owner_id, workspace.connection_id, operation, expected=expected,
                check_access=check_assistant,
            ) as target:
                binding = target.binding
                if (
                    target.adapter.database != workspace.database
                    or binding.identity.owner_id != (workspace.connection_owner_id or owner_id)
                ):
                    raise MigrationServiceError(
                        409,
                        "workspace_target_changed",
                        "The connection no longer targets the workspace database",
                    )
                check_assistant()
                with target.adapter.session(workspace.namespace) as session:
                    if not isinstance(session, DDLSession):
                        raise BackendUnavailableError()
                    catalog = session.inspect_catalog()
                    if (
                        catalog.identity != binding.identity
                        or catalog.database != workspace.database
                        or catalog.namespace != workspace.namespace
                    ):
                        raise TargetChangedError()
                    if (
                        request.expected_catalog_fingerprint is not None
                        and request.expected_catalog_fingerprint != catalog.fingerprint
                    ):
                        raise MigrationServiceError(
                            409,
                            "catalog_changed",
                            "PostgreSQL changed after the catalog shown in the browser",
                            details={"currentCatalogFingerprint": catalog.fingerprint},
                        )

                    reconciliation = reconcile_designs(
                        baseline.content,
                        design.content,
                        catalog,
                    )
                    merged = reconciliation.merged or design.content
                    ddl = session.plan_ddl(DDLRequest(
                        catalog=catalog,
                        live=reconciliation.live,
                        desired=merged,
                        conversions=tuple(request.column_type_conversions),
                        rebuild_table_ids=(
                            tuple(request.rebuild_table_ids) if request.rebuild_table_ids is not None else None
                        ),
                    ))
                    if (
                        ddl.binding != binding or ddl.namespace != workspace.namespace
                        or ddl.catalog_fingerprint != catalog.fingerprint
                        or ddl.live != reconciliation.live or ddl.desired != merged
                    ):
                        raise TargetChangedError()
                    adoption = (
                        adoption_preview(baseline, design.content, reconciliation, ddl)
                        if isinstance(session, AdoptionSession) else None
                    )
                permissions = target.permissions
                connection_revision = binding.identity.revision
                self._connections.check_operation(
                    owner_id, workspace.connection_id, operation, expected=binding,
                )
                check_assistant()
        except TARGET_ERRORS as error:
            raise migration_target_error(error) from error
        except DDLPlanningError as error:
            raise MigrationServiceError(
                502 if error.retryable else 409, error.code, str(error), retryable=error.retryable,
            ) from error
        except GatewayError as error:
            raise MigrationServiceError(502, "postgres_inspection_failed", str(error), retryable=True) from error

        warnings = list(reconciliation.warnings)
        if reconciliation.external_changes:
            warnings.insert(
                0,
                MigrationWarning(
                    code="compatible_external_changes",
                    message=(
                        f"PostgreSQL contains {len(reconciliation.external_changes)} compatible "
                        "external change(s). They will be preserved and incorporated into the workspace."
                    ),
                    object_path="schema",
                ),
            )
        blocking = list(ddl.blockers)
        destructive = any(step.destructive for step in ddl.steps)
        if destructive and not request.allow_destructive:
            blocking.append(
                MigrationWarning(
                    code="destructive_review_required",
                    message="Enable destructive changes to review and authorize this complete migration",
                    object_path="schema",
                )
            )
        if reconciliation.conflicts:
            blocking.append(
                MigrationWarning(
                    code="external_change_conflict",
                    message=(
                        f"Resolve {len(reconciliation.conflicts)} conflict(s) between the "
                        "workspace and PostgreSQL before applying"
                    ),
                    object_path="schema",
                )
            )

        drift_status = (
            "conflicting"
            if reconciliation.conflicts
            else "compatible"
            if reconciliation.external_changes
            else "none"
        )
        complete = not reconciliation.conflicts and not ddl.blockers
        merged_fingerprint = design_fingerprint(merged)
        reviewable = complete and not blocking
        now = self._clock()
        authority = PlanAuthority(
            baseline_content=baseline.content,
            desired_content=design.content,
            merged_content=merged,
            live_content=reconciliation.live,
            live_catalog=catalog,
            allow_destructive=request.allow_destructive,
            connection_id=workspace.connection_id,
            connection_owner_id=binding.identity.owner_id,
            connection_revision=connection_revision,
            target_binding=binding,
            target_identity=ddl.target_identity,
            adoption_grant=(permissions.role_id, permissions.grant_revision) if adoption else None,
            database=workspace.database,
            namespace=workspace.namespace,
            required_empty_tables=ddl.required_empty_tables,
            rebuild_table_ids=ddl.rebuild_table_ids,
        )
        fields = dict(
            id=f"mpl_{secrets.token_hex(16)}",
            workspace_id=workspace_id,
            status="reviewable" if reviewable else "blocked",
            workspace_revision=workspace.revision,
            design_revision=design.revision,
            design_fingerprint=design.fingerprint,
            baseline_revision=baseline.revision,
            catalog_fingerprint=catalog.fingerprint,
            merged_design_fingerprint=merged_fingerprint,
            drift_status=drift_status,
            complete=complete,
            apply_capable=reviewable and bool(ddl.steps),
            adoption=adoption,
            destructive=destructive,
            column_type_conversions=ddl.conversions,
            requires_external_change_acknowledgement=bool(reconciliation.external_changes),
            column_order_rebuilds=ddl.rebuilds,
            steps=ddl.steps,
            external_changes=reconciliation.external_changes,
            conflicts=reconciliation.conflicts,
            warnings=warnings,
            blocking_differences=blocking,
            created_at=now,
            expires_at=now + self._plan_ttl,
        )
        plan = MigrationPlan.model_validate(fields | {"review_digest": review_digest(fields, authority, baseline.id)})

        def authorize_review(locked: LockedConnection | None = None) -> None:
            self._connections.check_operation(
                owner_id, binding.identity.profile_id, operation, expected=binding, locked=locked,
                expected_permissions=permissions if adoption else None,
            )
            check_assistant(locked)

        try:
            check_assistant()
            stored = self._repository.create_plan(
                PlanRecord(
                    owner_id=owner_id,
                    baseline_id=baseline.id,
                    plan=plan,
                    authority=authority,
                    observed_permissions=permissions if adoption else None,
                ),
                authorize=writer_authorization(authorize_review, check_turn),
            )
            authorize_review()
            return stored
        except TARGET_ERRORS as error:
            raise migration_target_error(error) from error
        except MigrationConflictError as error:
            raise migration_repository_conflict(error) from error
        except MigrationStorageUnavailableError as error:
            raise migration_storage_error(error) from error

    def analyze_column_type(self, owner_id: str, workspace_id: str, request: ColumnTypeAnalysisRequest) -> ColumnTypeAnalysis:
        workspace = self._workspace(owner_id, workspace_id)
        try:
            baseline = self._repository.current_baseline(owner_id, workspace_id) if workspace.connection_id else None
        except MigrationStorageUnavailableError as error:
            raise migration_storage_error(error) from error
        source = next((column for table in baseline.content.tables for column in table.columns if column.id == request.column_id), None) if baseline else None
        if baseline is None or source is None:
            return ColumnTypeAnalysis(requires_conversion=False, source_type=None, target_type=request.target_type, reason="This column has no live baseline to convert.")
        dialect = registry.dialect(baseline.catalog.engine, baseline.catalog.version)
        if not isinstance(dialect, DDLDialect):
            raise MigrationServiceError(409, "database_design_required", "This design does not support migrations")
        decision = dialect.assess_type_change(source.data_type, request.target_type)
        return ColumnTypeAnalysis(requires_conversion=decision.disposition == "blocked", source_type=source.data_type, target_type=request.target_type, reason=decision.reason)

    def get_plan(self, owner_id: str, plan_id: str) -> MigrationPlan:
        record = self._plan(owner_id, plan_id)
        plan = record.plan
        try:
            operation = TargetOperation.MIGRATION_REVIEW
            binding = check_plan_target(self._connections, record, operation)
            if plan.status in {"reviewable", "blocked"} and plan.expires_at <= self._clock():
                return plan.model_copy(update={"status": "expired", "apply_capable": False, "adoption": None})
            if plan.adoption:
                if plan.status != "reviewable":
                    return plan.model_copy(update={"adoption": None})
                _, permissions = self._connections.check_permissions(
                    owner_id, record.authority.connection_id, operation, expected=binding,
                )
                check_grant(record, permissions)
                key = owner_id, plan.workspace_id
                workspace = self._workspace(*key)
                design = self._design(*key)
                baseline = self._repository.current_baseline(*key)
                if (
                    not matches_plan_target(workspace, record) or workspace.revision != plan.workspace_revision
                    or design.revision != plan.design_revision or design.fingerprint != plan.design_fingerprint
                    or baseline is None or baseline.id != record.baseline_id
                    or baseline.revision != plan.baseline_revision
                    or baseline.catalog.fingerprint != plan.adoption.baseline_catalog_fingerprint
                    or self._repository.blocks_workspace_lifecycle(*key)
                ):
                    return plan.model_copy(update={"adoption": None})
        except TARGET_ERRORS as error:
            raise migration_target_error(error) from error
        except MigrationStorageUnavailableError as error:
            raise migration_storage_error(error) from error
        return plan

    def resolve_drift(
        self,
        owner_id: str,
        plan_id: str,
        request: MigrationDriftResolutionRequest | MigrationAdoptionRequest,
        *,
        expected: TargetBinding | None = None,
        sources: tuple[ApprovedSource, ...] = (),
        check_turn: WriteCheck | None = None,
    ) -> MigrationDriftResolution:
        record = self._plan(owner_id, plan_id)
        return reconcile_review(
            self._connections, self._repository, self._workspaces, record, request,
            clock=self._clock, expected=expected, sources=sources, check_turn=check_turn,
        )

    def create_execution(
        self,
        owner_id: str,
        plan_id: str,
        request: MigrationExecutionCreate,
        *,
        expected: TargetBinding | None = None,
        sources: tuple[ApprovedSource, ...] = (),
        check_turn: WriteCheck | None = None,
    ) -> MigrationExecution:
        """Durably reserve one immutable plan and wake the execution worker."""
        record = self._plan(owner_id, plan_id)
        reservation = self._execution_coordinator.reserve(
            owner_id, record, request, expected=expected, sources=sources, check_turn=check_turn,
        )
        if self._execution_waker is not None:
            self._execution_waker()
        return reservation.record.execution

    def get_execution(self, owner_id: str, execution_id: str) -> MigrationExecution:
        try:
            return self._repository.get_execution(owner_id, execution_id).execution
        except MigrationNotFoundError as error:
            raise MigrationServiceError(404, "migration_execution_not_found", str(error)) from error

    def list_executions(self, owner_id: str, workspace_id: str, limit: int) -> list[MigrationExecution]:
        self._workspace(owner_id, workspace_id)
        return self._repository.list_executions(owner_id, workspace_id, limit)

    def list_recoverable_executions(self, limit: int = 100) -> list[ExecutionRecord]:
        """Return queued or abandoned target attempts visible to recovery."""

        return self._execution_coordinator.list_recoverable(limit)

    def reconcile_execution(
        self,
        owner_id: str,
        execution_id: str,
        request: MigrationReconciliationRequest,
        *,
        expected: TargetBinding | None = None,
        sources: tuple[ApprovedSource, ...] = (),
        check_turn: WriteCheck | None = None,
    ) -> MigrationExecution:
        return self._execution_coordinator.reconcile(
            owner_id,
            execution_id,
            request,
            expected=expected,
            sources=sources,
            check_turn=check_turn,
        )

    def _move_design_history(
        self,
        owner_id: str,
        workspace_id: str,
        request: DesignHistoryTransitionRequest,
        action: str,
    ) -> DesignHistoryMutation:
        self._workspace(owner_id, workspace_id)
        try:
            mover = self._designs.undo if action == "undo" else self._designs.redo
            mover(owner_id, workspace_id, request.expected_design_revision)
        except DesignConflictError as error:
            raise MigrationServiceError(
                409,
                "design_changed",
                "The desired design changed before the history action completed",
                details={"currentDesignRevision": error.current_revision},
            ) from error
        except DesignHistoryBoundaryError as error:
            raise MigrationServiceError(409, f"nothing_to_{action}", str(error)) from error
        except DesignMutationBlockedError as error:
            raise MigrationServiceError(409, "design_mutation_blocked", str(error)) from error
        return self._history_mutation(owner_id, workspace_id)

    def _history_mutation(
        self,
        owner_id: str,
        workspace_id: str,
    ) -> DesignHistoryMutation:
        snapshot = self.design_snapshot(owner_id, workspace_id)
        return DesignHistoryMutation.model_validate(
            snapshot.model_dump(mode="python")
        )

    def _design_baseline(
        self, owner_id: str, workspace_id: str
    ) -> tuple[DesignHistoryBaseline, SchemiiDesignContent]:
        try:
            target = self._repository.current_baseline(owner_id, workspace_id)
        except MigrationStorageUnavailableError as error:
            raise migration_storage_error(error) from error
        if target is not None:
            return (
                DesignHistoryBaseline(
                    kind="postgresql",
                    id=target.id,
                    revision=target.revision,
                    design_revision=target.design_revision,
                    label=f"PostgreSQL baseline · revision {target.revision}",
                    fingerprint=design_fingerprint(target.content),
                    complete=target.complete,
                ),
                target.content.model_copy(deep=True),
            )
        initial_revision, initial = self._designs.initial_content(owner_id, workspace_id)
        return (
            DesignHistoryBaseline(
                kind="workspace_start",
                id="workspace_start",
                revision=0,
                design_revision=initial_revision,
                label="Workspace starting point",
                fingerprint=design_fingerprint(initial),
                complete=True,
            ),
            initial,
        )

    @staticmethod
    def _baseline_reset_digest(
        workspace_id: str,
        design_revision: int,
        design_fingerprint_value: str,
        baseline: DesignHistoryBaseline,
        summary: Any,
    ) -> str:
        document = {
            "workspaceId": workspace_id,
            "designRevision": design_revision,
            "designFingerprint": design_fingerprint_value,
            "baseline": baseline.model_dump(mode="json", by_alias=True),
            "summary": summary.model_dump(mode="json", by_alias=True),
        }
        return hashlib.sha256(
            json.dumps(document, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()

    def _workspace(self, owner_id: str, workspace_id: str):
        try:
            return self._workspaces.get(owner_id, workspace_id)
        except WorkspaceNotFoundError as error:
            raise MigrationServiceError(404, "workspace_not_found", str(error)) from error

    def _design(self, owner_id: str, workspace_id: str):
        try:
            return self._designs.get(owner_id, workspace_id)
        except DesignWorkspaceNotFoundError as error:
            raise MigrationServiceError(404, "workspace_not_found", str(error)) from error

    def _plan(self, owner_id: str, plan_id: str) -> PlanRecord:
        try:
            return self._repository.get_plan(owner_id, plan_id)
        except MigrationNotFoundError as error:
            raise MigrationServiceError(404, "migration_plan_not_found", str(error)) from error
