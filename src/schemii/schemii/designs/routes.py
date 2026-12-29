"""Database-independent desired-schema routes."""

from typing import Literal

from fastapi import APIRouter, Depends, Request, Response

from schemii.common.api.errors import ApiProblem
from schemii.common.backends.analysis import (
    QueryDefinitionError, RoutineDefinitionError, TriggerDefinitionError, TypeDefinitionError,
)
from schemii.common.backends.design import DefinitionError, DesignValidationError
from schemii.common.backends.registry import analysis_dialect
from schemii.common.metadata.models import Principal, get_current_principal
from schemii.schemii.workspaces.models import SchemiiWorkspace
from schemii.schemii.workspaces.store import WorkspaceNotFoundError, WorkspaceRepository
from schemii.schemii.migrations.service import MigrationService, MigrationServiceError
from schemii.schemii.migrations.models import ColumnTypeAnalysis, ColumnTypeAnalysisRequest

from .delivery import (
    DefinitionUpdate, DefinitionView, DesignDelivery, DesignResponse, DesignRoute,
    Expected, Guard, design_view, public_reason,
)
from .portable_routes import router as portable_router
from .service import export_design, review_definitions
from .deletion_impact import DesignObjectNotFoundError, design_deletion_impact
from .models import (
    DefinitionReview,
    DesignDeletionImpact,
    DesignBaselineResetPreview,
    DesignBaselineResetRequest,
    DesignHistoryMutation,
    DesignHistoryState,
    DesignHistoryTransitionRequest,
    DesignWorkspaceSnapshot,
    SchemiiDesign,
    SchemiiDesignExport,
    SchemiiDesignExportRequest,
    SchemiiDesignLayout,
    SchemiiDesignLayoutReplace,
    SchemiiDesignReplace,
    DesignRoutineAnalysis,
    DesignRoutineAnalysisRequest,
    DesignTriggerAnalysis,
    DesignTriggerAnalysisRequest,
    DesignTypeAnalysis,
    DesignTypeAnalysisRequest,
    DesignViewAnalysis,
    DesignViewAnalysisRequest,
)
from .store import (
    DesignConflictError,
    DesignLayoutConflictError,
    DesignMutationBlockedError,
    DesignRepository,
    DesignWorkspaceNotFoundError,
)
from .view_analysis import analyze_design_view

router = APIRouter(tags=["schemii-schema-design"])
workspace = APIRouter(prefix="/workspaces/{workspace_id}")
snapshot = APIRouter(prefix="/snapshot-workspaces/{workspace_id}/design", route_class=DesignRoute)


def _designs(request: Request) -> DesignRepository:
    return request.app.state.services.designs


def _workspaces(request: Request) -> WorkspaceRepository:
    return request.app.state.services.workspaces


def _migrations(request: Request) -> MigrationService:
    return request.app.state.services.migrations


def _require_workspace(request: Request, owner_id: str, workspace_id: str) -> SchemiiWorkspace:
    try:
        return _workspaces(request).get(owner_id, workspace_id)
    except WorkspaceNotFoundError as error:
        raise ApiProblem(404, "workspace_not_found", str(error)) from error


def _design_not_found(error: DesignWorkspaceNotFoundError) -> ApiProblem:
    return ApiProblem(404, "workspace_not_found", str(error))


def _design_conflict(error: DesignConflictError) -> ApiProblem:
    return ApiProblem(
        409,
        "design_conflict",
        str(error),
        details={"currentRevision": error.current_revision},
    )


def _layout_conflict(error: DesignLayoutConflictError) -> ApiProblem:
    return ApiProblem(
        409,
        "design_layout_conflict",
        str(error),
        details={
            "currentLayoutRevision": error.current_layout_revision,
            "currentDesignRevision": error.current_design_revision,
        },
    )


def _invalid_design(error: DesignValidationError) -> ApiProblem:
    return ApiProblem(422, "invalid_design", str(error), details=error.details)


def _migration_problem(error: MigrationServiceError) -> ApiProblem:
    return ApiProblem(
        error.status,
        error.code,
        str(error),
        details=error.details,
        retryable=error.retryable,
    )


@workspace.post("/design/column-type-analysis", response_model=ColumnTypeAnalysis)
def analyze_column_type(
    workspace_id: str,
    body: ColumnTypeAnalysisRequest,
    request: Request,
    principal: Principal = Depends(get_current_principal),
) -> ColumnTypeAnalysis:
    """Warn against the server's live baseline without blocking design edits."""
    try:
        return _migrations(request).analyze_column_type(principal.user_id, workspace_id, body)
    except MigrationServiceError as error:
        raise _migration_problem(error) from error


@workspace.get("/design", response_model=SchemiiDesign)
def get_workspace_design(
    workspace_id: str,
    request: Request,
    principal: Principal = Depends(get_current_principal),
) -> SchemiiDesign:
    """Return saved desired state without contacting an optional target database."""

    _require_workspace(request, principal.user_id, workspace_id)
    return _saved_design(request, principal.user_id, workspace_id)


def _saved_design(request: Request, owner_id: str, workspace_id: str) -> SchemiiDesign:
    try:
        return _designs(request).get(owner_id, workspace_id)
    except DesignWorkspaceNotFoundError as error:
        raise _design_not_found(error) from error


@workspace.get("/design/deletion-impact/{object_id}", response_model=DesignDeletionImpact)
def get_design_deletion_impact(
    workspace_id: str,
    object_id: str,
    request: Request,
    principal: Principal = Depends(get_current_principal),
) -> DesignDeletionImpact:
    """Derive every current-design object affected by one explicit deletion."""

    design = get_workspace_design(workspace_id, request, principal)
    try:
        return design_deletion_impact(design.content, design.revision, object_id)
    except DesignObjectNotFoundError as error:
        raise ApiProblem(
            404,
            "design_object_not_found",
            "The selected object is no longer in this design",
            details={"objectId": str(error)},
        ) from error


@workspace.get("/design/history", response_model=DesignHistoryState)
def get_design_history(
    workspace_id: str,
    request: Request,
    principal: Principal = Depends(get_current_principal),
) -> DesignHistoryState:
    """Return the server-owned semantic cursor and current reset destination."""

    try:
        return _migrations(request).design_history_state(principal.user_id, workspace_id)
    except MigrationServiceError as error:
        raise _migration_problem(error) from error


@workspace.get("/design/snapshot", response_model=DesignWorkspaceSnapshot)
def get_workspace_design_snapshot(
    workspace_id: str,
    request: Request,
    principal: Principal = Depends(get_current_principal),
) -> DesignWorkspaceSnapshot:
    """Return design, layout, and history from one canonical metadata snapshot."""

    try:
        return _migrations(request).design_snapshot(principal.user_id, workspace_id)
    except MigrationServiceError as error:
        raise _migration_problem(error) from error


@workspace.post("/design/undo", response_model=DesignHistoryMutation)
def undo_design_history(
    workspace_id: str,
    body: DesignHistoryTransitionRequest,
    request: Request,
    principal: Principal = Depends(get_current_principal),
) -> DesignHistoryMutation:
    """Move one durable semantic action backward without contacting PostgreSQL."""

    try:
        return _migrations(request).undo_design(principal.user_id, workspace_id, body)
    except MigrationServiceError as error:
        raise _migration_problem(error) from error


@workspace.post("/design/redo", response_model=DesignHistoryMutation)
def redo_design_history(
    workspace_id: str,
    body: DesignHistoryTransitionRequest,
    request: Request,
    principal: Principal = Depends(get_current_principal),
) -> DesignHistoryMutation:
    """Move one durable semantic action forward without contacting PostgreSQL."""

    try:
        return _migrations(request).redo_design(principal.user_id, workspace_id, body)
    except MigrationServiceError as error:
        raise _migration_problem(error) from error


@workspace.get("/design/baseline-reset", response_model=DesignBaselineResetPreview)
def preview_design_baseline_reset(
    workspace_id: str,
    request: Request,
    principal: Principal = Depends(get_current_principal),
) -> DesignBaselineResetPreview:
    """Derive the exact metadata-only reset for explicit review."""

    try:
        return _migrations(request).preview_baseline_reset(principal.user_id, workspace_id)
    except MigrationServiceError as error:
        raise _migration_problem(error) from error


@workspace.post("/design/baseline-reset", response_model=DesignHistoryMutation)
def reset_design_to_baseline(
    workspace_id: str,
    body: DesignBaselineResetRequest,
    request: Request,
    principal: Principal = Depends(get_current_principal),
) -> DesignHistoryMutation:
    """Restore desired metadata to its reviewed baseline without applying DDL."""

    try:
        return _migrations(request).reset_design_to_baseline(
            principal.user_id, workspace_id, body
        )
    except MigrationServiceError as error:
        raise _migration_problem(error) from error


@workspace.put("/design", response_model=SchemiiDesign)
def replace_workspace_design(
    workspace_id: str,
    body: SchemiiDesignReplace,
    request: Request,
    principal: Principal = Depends(get_current_principal),
) -> SchemiiDesign:
    """Validate references and atomically replace one desired-design revision."""

    _require_workspace(request, principal.user_id, workspace_id)
    try:
        return _designs(request).replace(principal.user_id, workspace_id, body)
    except DesignWorkspaceNotFoundError as error:
        raise _design_not_found(error) from error
    except DesignConflictError as error:
        raise _design_conflict(error) from error
    except DesignMutationBlockedError as error:
        raise ApiProblem(409, "design_mutation_blocked", str(error)) from error
    except DesignValidationError as error:
        raise _invalid_design(error) from error


@workspace.post("/design/type-analysis", response_model=DesignTypeAnalysis)
def analyze_workspace_type(
    workspace_id: str,
    body: DesignTypeAnalysisRequest,
    request: Request,
    principal: Principal = Depends(get_current_principal),
) -> DesignTypeAnalysis:
    """Derive an enum or domain contract from SQL without contacting PostgreSQL."""

    _require_workspace(request, principal.user_id, workspace_id)
    try:
        contract = analysis_dialect({}).analyze_definition("type", body.definition)
    except TypeDefinitionError as error:
        raise ApiProblem(
            422,
            "invalid_type_definition",
            str(error),
            details={"reason": error.code},
        ) from error
    return DesignTypeAnalysis.model_validate(contract, from_attributes=True)


@workspace.post("/design/view-analysis", response_model=DesignViewAnalysis)
def analyze_workspace_view(
    workspace_id: str,
    body: DesignViewAnalysisRequest,
    request: Request,
    principal: Principal = Depends(get_current_principal),
) -> DesignViewAnalysis:
    """Derive a draft view story from SQL without saving or contacting PostgreSQL."""

    current = _require_workspace(request, principal.user_id, workspace_id)
    design = _saved_design(request, principal.user_id, workspace_id)
    try:
        return analyze_design_view(design.content, body, namespace=current.namespace or "desired")
    except QueryDefinitionError as error:
        raise ApiProblem(
            422,
            "invalid_view_definition",
            str(error),
            details={"reason": error.code},
        ) from error


@workspace.post("/design/routine-analysis", response_model=DesignRoutineAnalysis)
def analyze_workspace_routine(
    workspace_id: str,
    body: DesignRoutineAnalysisRequest,
    request: Request,
    principal: Principal = Depends(get_current_principal),
) -> DesignRoutineAnalysis:
    """Derive a routine signature from SQL without saving or contacting PostgreSQL."""

    _require_workspace(request, principal.user_id, workspace_id)
    try:
        contract = analysis_dialect({}).analyze_definition("routine", body.definition)
    except RoutineDefinitionError as error:
        raise ApiProblem(
            422,
            "invalid_routine_definition",
            str(error),
            details={"reason": error.code},
        ) from error
    return DesignRoutineAnalysis.model_validate(contract, from_attributes=True)


@workspace.post("/design/trigger-analysis", response_model=DesignTriggerAnalysis)
def analyze_workspace_trigger(
    workspace_id: str,
    body: DesignTriggerAnalysisRequest,
    request: Request,
    principal: Principal = Depends(get_current_principal),
) -> DesignTriggerAnalysis:
    """Derive a trigger contract from SQL without saving or contacting PostgreSQL."""

    _require_workspace(request, principal.user_id, workspace_id)
    try:
        contract = analysis_dialect({}).analyze_definition("trigger", body.definition)
    except TriggerDefinitionError as error:
        raise ApiProblem(
            422,
            "invalid_trigger_definition",
            str(error),
            details={"reason": error.code},
        ) from error
    return DesignTriggerAnalysis.model_validate(contract, from_attributes=True)


@workspace.get("/design/layout", response_model=SchemiiDesignLayout)
def get_workspace_design_layout(
    workspace_id: str,
    request: Request,
    principal: Principal = Depends(get_current_principal),
) -> SchemiiDesignLayout:
    """Return stable desired-object positions; browser camera state stays local."""

    _require_workspace(request, principal.user_id, workspace_id)
    try:
        return _designs(request).get_layout(principal.user_id, workspace_id)
    except DesignWorkspaceNotFoundError as error:
        raise _design_not_found(error) from error


@workspace.put("/design/layout", response_model=SchemiiDesignLayout)
def replace_workspace_design_layout(
    workspace_id: str,
    body: SchemiiDesignLayoutReplace,
    request: Request,
    principal: Principal = Depends(get_current_principal),
) -> SchemiiDesignLayout:
    """Save positions against exact semantic and layout revisions."""

    _require_workspace(request, principal.user_id, workspace_id)
    try:
        return _designs(request).replace_layout(principal.user_id, workspace_id, body)
    except DesignWorkspaceNotFoundError as error:
        raise _design_not_found(error) from error
    except DesignLayoutConflictError as error:
        raise _layout_conflict(error) from error
    except DesignValidationError as error:
        raise _invalid_design(error) from error


@workspace.post("/design/exports", response_model=SchemiiDesignExport)
def export_workspace_design(
    workspace_id: str,
    body: SchemiiDesignExportRequest,
    request: Request,
    principal: Principal = Depends(get_current_principal),
) -> SchemiiDesignExport:
    """Render deterministic SQL or JSON from saved state without target I/O."""

    workspace = _require_workspace(request, principal.user_id, workspace_id)
    design = _saved_design(request, principal.user_id, workspace_id)
    if design.revision != body.expected_design_revision:
        raise _design_conflict(DesignConflictError(design.revision))
    try:
        return export_design(design, body, namespace=workspace.namespace, workspace=workspace)
    except DesignValidationError as error:
        raise _invalid_design(error) from error


@snapshot.get("", response_model=DefinitionView)
async def get_snapshot_design(guard: Guard) -> Response:
    def build() -> DesignDelivery:
        state, editor = guard.open()
        try:
            editor.dialect.validate_design(editor.document, budget=guard.budget)
        except DefinitionError as error:
            guard.budget.check()
            if error.code in {"snapshot_timeout", "snapshot_cancelled", "snapshot_busy"}:
                raise
            ordinal = error.ordinal
            if type(ordinal) is not int or not 0 <= ordinal < len(editor.document.eligibility):
                ordinal = None
            return design_view(state, editor.document, public_reason(error.code), ordinal)
        return design_view(state, editor.document, None)

    return DesignResponse(guard, build)


@snapshot.get("/review", response_model=DefinitionReview)
async def review_working_design(expected_revision: Expected, guard: Guard) -> Response:
    """Return changed objects only while the grant and live baseline still match."""
    def build() -> DesignDelivery:
        state, editor = guard.open(expected_revision)
        if state.design_json is None:
            raise WorkspaceNotFoundError("Working design was not found")
        result = review_definitions(state.workspace, editor.document)
        return DesignDelivery(state.workspace.summary(), result.model_dump_json(by_alias=True), review=True)

    return DesignResponse(guard, build)


@snapshot.put("", response_model=DefinitionView)
async def save_snapshot_design(body: DefinitionUpdate, guard: Guard) -> Response:
    def build() -> DesignDelivery:
        state, editor = guard.open(body.expected_revision, body.source_fingerprint)
        try:
            desired = editor.edit(tuple(body.edits))
        except DefinitionError:
            guard.confirm(state.workspace.summary())
            raise
        return guard.persist(state.workspace, desired)

    return DesignResponse(guard, build)


def _download(guard: Guard, revision: int, format: Literal["sql", "json"]) -> Response:
    def build() -> DesignDelivery:
        state, editor = guard.open(revision)
        expected = state.workspace.summary()
        try:
            return DesignDelivery(expected, editor.export(format))
        except DefinitionError:
            guard.confirm(expected)
            raise

    return DesignResponse(guard, build, format)


@snapshot.get("/export.json", response_model=dict[str, object])
async def export_snapshot_design_json(expected_revision: Expected, guard: Guard) -> Response:
    return _download(guard, expected_revision, "json")


@snapshot.get("/export.sql", response_class=Response, responses={200: {"content": {"application/sql": {}}}})
async def export_snapshot_design_sql(expected_revision: Expected, guard: Guard) -> Response:
    return _download(guard, expected_revision, "sql")


router.include_router(workspace)
router.include_router(portable_router)
router.include_router(snapshot)
