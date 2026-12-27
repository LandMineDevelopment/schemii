"""Reconstruct one server-reviewed change and commit it only through its receipt."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from uuid import UUID, uuid4

from schemii.common.api.errors import ApiProblem
from schemii.common.backends import TargetOperation
from schemii.common.backends.budgets import ReadBudget
from schemii.common.backends.design import DefinitionDesign
from schemii.common.backends.files import WorkingError
from schemii.common.backends.registry import file_namespace
from schemii.common.backends.working import WorkingWrite
from schemii.common.backends.working_import import (
    ImportBatch,
    ImportPlan,
    WorkingImportSession,
)
from schemii.common.backends.working_plans import RebuildPlan, RebuildSession
from schemii.common.connections.file_http import budget_options
from schemii.common.connections.operations import TargetPermissions
from schemii.schemii.console.working_service import WorkingOutcomes
from schemii.schemii.designs.delivery import RevisionGuard
from schemii.schemii.designs.service import review_definitions
from schemii.schemii.working_claims import WorkingAttempt
from schemii.schemii.workspaces.snapshot_models import SnapshotWorkspaceSummary
from schemii.schemii.workspaces.store import (
    WorkspaceConflictError,
    WorkspaceNotFoundError,
)

from .working_models import (
    ApplyRequest,
    Batch,
    DispositionRequest,
    Preview,
    Result,
    ReviewRequest,
)
from .working_repository import WorkingRepository, WorkingReview


def _batch(operation: TargetOperation, body: Batch | None) -> ImportBatch | None:
    if (operation is TargetOperation.BULK_IMPORT) != (body is not None):
        raise WorkingError("working_invalid")
    return body.decode() if body is not None else None


@dataclass(frozen=True, slots=True, repr=False)
class AssistantApproval:
    """The exact role and extra checks required by a reviewed assistant action."""

    permissions: TargetPermissions
    pin: Callable[[object], None]
    operations = (
        TargetOperation.AI_READ,
        TargetOperation.AI_WRITE,
        TargetOperation.INSPECT_CATALOG,
        TargetOperation.INSPECT_READABLE,
        TargetOperation.MIGRATION_REVIEW,
        TargetOperation.MIGRATION_APPLY,
    )


@dataclass(frozen=True, slots=True, repr=False)
class _Prepared:
    """Only this request holds the reviewed inputs and the selected role."""

    review: WorkingReview
    guard: RevisionGuard
    saved: SnapshotWorkspaceSummary
    permissions: TargetPermissions
    design: DefinitionDesign
    plan: ImportPlan | RebuildPlan
    also: tuple[TargetOperation, ...]

    def preview(self) -> Preview:
        plan = self.plan
        rebuild = isinstance(plan, RebuildPlan)
        return Preview(
            review_id=self.review.id,
            digest=self.review.digest,
            workspace_id=self.saved.id,
            revision=self.saved.revision,
            operation=self.review.operation.value,
            destructive=self.review.destructive,
            table=plan.table if rebuild else plan.batch.table,
            columns=plan.columns if rebuild else plan.batch.columns,
            rows=plan.rows if rebuild else len(plan.batch.rows),
            additions=plan.additions if rebuild else (),
            required_bytes=plan.required_bytes if rebuild else None,
        )

    def confirm(self) -> None:
        """A review can outlive both the saved revision and the live grant."""
        self.guard.confirm(self.saved)
        workspaces = self.guard.workspaces
        binding = self.saved.binding
        workspaces.connections.check_operation(
            workspaces.actor,
            binding.identity.profile_id,
            TargetOperation.MIGRATION_REVIEW
            if self.review.destructive
            else self.review.operation,
            expected=binding,
            expected_permissions=self.permissions,
            also=self.also,
            write_session=workspaces.session,
            **budget_options(self.guard.budget),
        )

    def _check_workspace(self) -> None:
        # Provider callbacks also run after the native writer wait. Keep
        # definitive rollbacks on the receipt path when the revision changed.
        try:
            self.guard.confirm(self.saved)
        except (WorkspaceConflictError, WorkspaceNotFoundError):
            raise WorkingError("working_stale") from None
        except ApiProblem:
            raise WorkingError("working_denied") from None

    def run(self, write: WorkingWrite) -> None:
        workspaces = self.guard.workspaces
        binding = self.saved.binding
        with (
            workspaces.connections.use_operation(
                workspaces.actor,
                binding.identity.profile_id,
                self.review.operation,
                expected=binding,
                expected_permissions=self.permissions,
                also=self.also,
                write_session=workspaces.session,
                write=write,
                check_access=self._check_workspace,
                **budget_options(self.guard.budget),
            ) as target,
            target.adapter.session(
                file_namespace(binding.identity.resource.backend)
            ) as session,
        ):
            if isinstance(self.plan, RebuildPlan) and isinstance(
                session, RebuildSession
            ):
                result = session.apply_rebuild(self.design, plan=self.plan)
                if result != self.plan.result_fingerprint:
                    raise WorkingError("working_uncertain")
            elif isinstance(self.plan, ImportPlan) and isinstance(
                session, WorkingImportSession
            ):
                count = session.import_batch(self.plan)
                if type(count) is not int or count != len(self.plan.batch.rows):
                    raise WorkingError("working_uncertain")
            else:
                raise WorkingError("working_denied")


@dataclass(frozen=True, slots=True, repr=False)
class WorkingChanges:
    actor: str
    budget: ReadBudget
    guard_for: Callable[[str], RevisionGuard]
    reviews: WorkingRepository
    outcomes: WorkingOutcomes
    approval: AssistantApproval | None = None

    def load(self, review_id: UUID) -> WorkingReview:
        self.budget.check()
        review = self.reviews.load(self.actor, review_id)
        if review.id != review_id or review.binding.actor_id != self.actor:
            raise WorkingError("working_denied")
        self.budget.check()
        return review

    def _prepare(
        self,
        review_id: UUID,
        workspace_id: str,
        revision: int,
        source: str,
        operation: TargetOperation,
        batch: ImportBatch | None,
    ) -> _Prepared:
        guard = self.guard_for(workspace_id)
        state, editor = guard.open(revision, source)
        saved = state.workspace
        binding = saved.binding
        if binding.identity.role != "working" or binding.actor_id != self.actor:
            raise WorkingError("working_denied")
        desired = None
        if state.design_json is not None:
            desired = review_definitions(saved, editor.document).design_fingerprint
        rebuild = operation is TargetOperation.MIGRATION_APPLY
        approval = self.approval
        if approval and not rebuild:
            raise WorkingError("working_denied")
        also = approval.operations if approval else ()
        if rebuild and desired is None:
            raise WorkingError("working_invalid")
        workspaces = guard.workspaces
        with (
            workspaces.connections.use_operation(
                self.actor,
                binding.identity.profile_id,
                TargetOperation.MIGRATION_REVIEW
                if rebuild
                else TargetOperation.BULK_IMPORT,
                expected=binding,
                also=also,
                expected_permissions=approval.permissions if approval else None,
                write_session=workspaces.session,
                **budget_options(self.budget),
            ) as target,
            target.adapter.session(
                file_namespace(binding.identity.resource.backend)
            ) as session,
        ):
            role = target.permissions.role_id
            if not role:
                raise WorkingError("working_denied")
            if rebuild and isinstance(session, RebuildSession):
                plan = session.plan_rebuild(editor.document, source_fingerprint=source)
                if (
                    plan.source_fingerprint != source
                    or plan.desired_fingerprint != desired
                ):
                    raise WorkingError("working_stale")
            elif (
                operation is TargetOperation.BULK_IMPORT
                and batch is not None
                and isinstance(session, WorkingImportSession)
            ):
                plan = session.plan_import(batch)
                if (
                    plan.binding != binding
                    or plan.role_id != role
                    or plan.batch != batch
                    or plan.schema_digest != source
                ):
                    raise WorkingError("working_stale")
            else:
                raise WorkingError("working_denied")
        guard.confirm(saved.summary())
        review = WorkingReview(
            id=review_id,
            binding=binding,
            workspace_id=workspace_id,
            revision=revision,
            source_fingerprint=source,
            design_fingerprint=desired,
            role_id=role,
            operation=operation,
            file=plan.file,
            plan_digest=plan.digest,
            batch_digest=batch.fingerprint(review_id) if batch is not None else None,
        )
        return _Prepared(
            review, guard, saved.summary(), target.permissions, editor.document, plan, also
        )

    def review(
        self, workspace_id: str, body: ReviewRequest
    ) -> tuple[Preview, Callable[[], None]]:
        operation = TargetOperation(body.operation)
        prepared = self._prepare(
            uuid4(),
            workspace_id,
            body.expected_revision,
            body.source_fingerprint,
            operation,
            _batch(operation, body.batch),
        )
        self.reviews.save(prepared.review)
        return prepared.preview(), prepared.confirm

    def _reproduce(self, review: WorkingReview, batch: ImportBatch | None) -> _Prepared:
        prepared = self._prepare(
            review.id,
            review.workspace_id,
            review.revision,
            review.source_fingerprint,
            review.operation,
            batch,
        )
        if prepared.review != review:
            raise WorkingError("working_stale")
        return prepared

    def preview_rebuild(self, review: WorkingReview) -> Preview:
        prepared = self._reproduce(review, None)
        prepared.confirm()
        return prepared.preview()

    def outcome(
        self,
        review: WorkingReview,
        body: ApplyRequest | None = None,
        *,
        attempt: WorkingAttempt | None = None,
    ) -> Result:
        if body is None:
            outcome = self.outcomes.status(
                review.binding,
                review.id,
                operation=review.operation,
                workspace_id=review.workspace_id,
                review_digest=review.digest,
            )
        else:
            if body.digest != review.digest or body.confirmed != review.destructive:
                raise WorkingError("working_denied")
            batch = _batch(review.operation, body.batch)
            if batch is not None and batch.fingerprint(review.id) != review.batch_digest:
                raise WorkingError("working_stale")

            def update(write: WorkingWrite) -> None:
                # save first resolves a matching receipt, even if the original
                # workspace revision or physical file has since been retired.
                self._reproduce(review, batch).run(write)

            def pin(cursor: object) -> None:
                self.reviews.pin(cursor, review, confirmed=body.confirmed)
                if self.approval:
                    self.approval.pin(cursor)

            outcome = self.outcomes.save(
                review.binding,
                review.id,
                review.canonical(),
                update,
                operation=review.operation,
                workspace_id=review.workspace_id,
                expected_file=review.file,
                review_digest=review.digest,
                pin_review=pin,
                attempt=attempt,
            )
        # Open a fresh baseline through snapshot-workspaces after DDL. Never
        # rewrite the reviewed workspace or reinterpret an uncertain result.
        return Result(
            operation_id=review.id,
            outcome=outcome,
            refresh_baseline=outcome == "committed" and review.destructive,
        )

    def disposition(self, operation_id: UUID, body: DispositionRequest) -> None:
        replacement = self.load(body.replacement_review_id)
        prepared = self._reproduce(
            replacement, _batch(replacement.operation, body.batch)
        )
        prepared.confirm()
        self.reviews.record_disposition(
            self.actor, operation_id, replacement.id, body.evidence_digest
        )
