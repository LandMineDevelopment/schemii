"""Session-only review, execution and receipt delivery for working copies."""

from typing import Annotated

from fastapi import APIRouter, Depends, Request, Response
from pydantic import UUID4

from schemii.common.api.errors import ApiProblem
from schemii.common.auth.service import PROVISION_CAPABILITY
from schemii.common.backends.budgets import ReadBudget
from schemii.common.backends.files import WorkingError
from schemii.common.connections.file_http import SnapshotRequestBudget
from schemii.schemii.ai.working import approval_result
from schemii.schemii.console.working_routes import _CheckedResponse, _WorkingRoute
from schemii.schemii.designs.delivery import DesignRoute, _errors, _guard
from schemii.schemii.workspaces.snapshot_routes import Service, WorkspaceId

from .working_models import (
    Actor,
    ApplyRequest,
    Disposition,
    DispositionRequest,
    Preview,
    Result,
    ReviewRequest,
    StatusRequest,
    StatusResult,
)
from .working_repository import WorkingRepository
from .working_service import WorkingChanges

router = APIRouter(route_class=DesignRoute)


def _changes(
    request: Request, workspaces: Service, budget: SnapshotRequestBudget
) -> WorkingChanges:
    if budget is None:
        raise ApiProblem(403, "working_denied", "A signed-in account is required.")
    # The design route bounds parsing. Share its original deadline with the
    # disconnect monitor and every provider call, including the final write.
    deadline = getattr(request.state, "design_budget", budget).deadline
    request.state.design_budget = ReadBudget(deadline, budget.cancel)
    outcomes = request.app.state.working_outcomes
    return WorkingChanges(
        workspaces.actor,
        request.state.design_budget,
        lambda workspace_id: _guard(request, workspace_id, workspaces),
        WorkingRepository(outcomes.factory, request.app.state.auth, workspaces.session),
        outcomes,
    )


Changes = Annotated[WorkingChanges, Depends(_changes)]


def _owner(changes: WorkingChanges, body: Actor) -> None:
    if body.actor_id != changes.actor:
        raise WorkingError("working_denied")


@router.post(
    "/snapshot-workspaces/{workspace_id}/working/review", response_model=Preview
)
def review_working_change(
    workspace_id: WorkspaceId, body: ReviewRequest, changes: Changes
) -> Response:
    """Prepare one immutable plan against a saved working baseline."""
    with _errors():
        _owner(changes, body)
        preview, confirm = changes.review(workspace_id, body)
        return _CheckedResponse(preview, confirm)


def _result(review_id: UUID4, body: Actor, changes: WorkingChanges) -> Response:
    with _errors():
        _owner(changes, body)
        review = changes.load(review_id)
        attempt = body.approval if isinstance(body, StatusRequest) else None
        if attempt:
            result = approval_result(changes, review, attempt)
        else:
            result = changes.outcome(
                review, body if isinstance(body, ApplyRequest) else None
            )

        def confirm() -> None:
            if changes.load(review_id) != review:
                raise WorkingError("working_stale")
            if attempt and isinstance(result, StatusResult):
                if approval_result(changes, review, attempt) != result:
                    raise WorkingError("working_stale")

        return _CheckedResponse(result, confirm)


@router.post("/working-reviews/{review_id}/apply", response_model=Result)
def apply_working_change(
    review_id: UUID4, body: ApplyRequest, changes: Changes
) -> Response:
    """Approve the exact reviewed change or return its existing receipt."""
    return _result(review_id, body, changes)


def working_change_status(
    review_id: UUID4, body: StatusRequest, changes: Changes
) -> Response:
    """Check the receipt without opening the file or restarting a write."""
    return _result(review_id, body, changes)


# Receipt lookup accepts only the small working-copy status envelope.
router.add_api_route(
    "/working-reviews/{review_id}/status",
    working_change_status,
    methods=["POST"],
    response_model=StatusResult,
    route_class_override=_WorkingRoute,
)


@router.post("/working-reviews/{review_id}/disposition", response_model=Disposition)
def record_working_disposition(
    review_id: UUID4, body: DispositionRequest, request: Request, changes: Changes
) -> Response:
    """Record a separate recovery while preserving the original quarantine."""
    auth = request.app.state.auth

    def require_admin() -> None:
        if not auth.has_capabilities(changes.actor, (PROVISION_CAPABILITY,)):
            raise WorkingError("working_denied")

    def confirm() -> None:
        require_admin()
        changes.load(body.replacement_review_id)

    with _errors():
        _owner(changes, body)
        require_admin()
        changes.disposition(review_id, body)
        return _CheckedResponse(
            Disposition(operation_id=review_id, recorded=True), confirm
        )
