"""Shared result lifecycle; products authorize and compile their own executions.

There is intentionally no public arbitrary-SQL creation route here. A caller
must go through its product's source, model, and permission validation first.
"""

from typing import Annotated

from fastapi import APIRouter, Depends, Query, Request, Response
from fastapi.responses import StreamingResponse

from schemii.common.api.errors import ApiProblem
from schemii.common.api.models import ApiModel
from schemii.common.metadata.models import Principal, get_current_principal
from schemii.common.postgres.console import ConsoleExecution, ConsoleResultPage
from schemii.common.postgres.console.models import ConsoleExecutionStatus
from .errors import ConsoleServiceError
from .streaming import QueryExportStreamingResponse


router = APIRouter(tags=["common-query-executions"])


def _service(request: Request):
    service = request.app.state.services.console
    if service is None:
        raise ApiProblem(503, "query_execution_unavailable", "Query execution is unavailable")
    return service


def _read(request: Request, owner_id: str, execution_id: str):
    return _service(request).read_owned(owner_id, execution_id, request.app.state.services.connections)


def _problem(error: ConsoleServiceError) -> ApiProblem:
    return ApiProblem(
        error.status, error.code, str(error), details=error.details,
        retryable=error.retryable, limit_event=error.limit_event,
    )


@router.get("/query-executions/{execution_id}", response_model=ConsoleExecution)
def get_execution(
    execution_id: str, request: Request,
    principal: Principal = Depends(get_current_principal),
) -> ConsoleExecution:
    """Read one owned execution receipt without rerunning its SQL."""
    try:
        return _read(request, principal.user_id, execution_id).execution
    except ConsoleServiceError as error:
        raise _problem(error) from error


class ReportCancellation(ApiModel):
    """A cancellation acknowledgement without the protected receipt or result metadata."""
    id: str
    status: ConsoleExecutionStatus


@router.delete("/query-executions/{execution_id}")
def cancel_execution(
    execution_id: str, request: Request,
    principal: Principal = Depends(get_current_principal),
) -> ConsoleExecution | ReportCancellation:
    """Cancel a retained execution using its original, owner-bound target."""
    service = _service(request)
    try:
        record = service.cancel_owned(principal.user_id, execution_id)
        result = record.execution
        if record.report_only:
            return ReportCancellation(id=result.id, status=result.status)
        return result
    except ConsoleServiceError as error:
        raise _problem(error) from error


@router.get(
    "/query-executions/{execution_id}/results/{result_id}",
    response_model=ConsoleResultPage,
)
def get_result_page(
    execution_id: str, result_id: str, request: Request,
    cursor: Annotated[str | None, Query(min_length=1, max_length=512)] = None,
    page_size: Annotated[int | None, Query(ge=1)] = None,
    principal: Principal = Depends(get_current_principal),
) -> ConsoleResultPage:
    """Page a transient result with the shared cursor and memory-limit policy."""
    try:
        return _read(request, principal.user_id, execution_id).page(result_id, cursor, page_size=page_size)
    except ConsoleServiceError as error:
        raise _problem(error) from error


@router.delete("/query-executions/{execution_id}/results/{result_id}", status_code=204)
def close_result(
    execution_id: str, result_id: str, request: Request,
    principal: Principal = Depends(get_current_principal),
) -> Response:
    """Release this result's retained database resources and transient rows."""
    service = _service(request)
    try:
        receipt = service.get_owned(principal.user_id, execution_id)
        service.close_result(principal.user_id, receipt.workspace_id, execution_id, result_id)
    except ConsoleServiceError as error:
        raise _problem(error) from error
    return Response(status_code=204)


@router.get("/query-executions/{execution_id}/results/{result_id}/export.csv")
def export_result(
    execution_id: str, result_id: str, request: Request,
    principal: Principal = Depends(get_current_principal),
) -> StreamingResponse:
    """Stream the result directly, without persisting its rows in metadata."""
    try:
        rows = _read(request, principal.user_id, execution_id).export_csv(result_id)
    except ConsoleServiceError as error:
        raise _problem(error) from error
    return QueryExportStreamingResponse(
        rows, media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="{result_id}.csv"',
            "Cache-Control": "no-store",
        },
    )


@router.get("/query-executions/{execution_id}/activity")
def get_execution_activity(
    execution_id: str, request: Request,
    principal: Principal = Depends(get_current_principal),
) -> dict:
    """Inspect only this owner's execution, using bounded independent monitoring."""
    try:
        return _read(request, principal.user_id, execution_id).activity()
    except ConsoleServiceError as error:
        raise _problem(error) from error
