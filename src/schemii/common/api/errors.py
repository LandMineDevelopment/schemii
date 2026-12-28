"""Consistent, non-disclosing API error handling."""

from __future__ import annotations

import logging
from typing import Any

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool
from starlette.exceptions import HTTPException as StarletteHttpException

from schemii.common.connections.policy import ConnectionTargetForbiddenError
from schemii.common.connections.store import (
    ConnectionCredentialUnreadableError,
    ConnectionStorageUnavailableError,
)
from schemii.common.errors import MetadataCapacityError, MetadataStorageUnavailableError
from schemii.common.metadata.limit_events import (
    LimitEventNotice,
    new_limit_event,
)

from .observability import log_safe_exception


LOGGER = logging.getLogger("schemii.http")


class ApiProblem(RuntimeError):
    def __init__(
        self,
        status_code: int,
        code: str,
        message: str,
        *,
        retryable: bool = False,
        details: dict[str, Any] | None = None,
        limit_event: LimitEventNotice | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message
        self.retryable = retryable
        self.details = details or {}
        self.limit_event = limit_event


def _request_id(request: Request) -> str:
    return getattr(request.state, "request_id", "unknown")


def _response(
    request: Request,
    problem: ApiProblem,
    *,
    headers: dict[str, str] | None = None,
) -> JSONResponse:
    response_headers = {
        "Cache-Control": "no-store",
        "X-Request-ID": _request_id(request),
    }
    response_headers.update(headers or {})
    return JSONResponse(
        status_code=problem.status_code,
        headers=response_headers,
        content={
            "error": {
                "code": problem.code,
                "message": problem.message,
                "retryable": problem.retryable,
                "requestId": _request_id(request),
                "details": problem.details,
            }
        },
    )


def not_serving_response(request: Request) -> JSONResponse:
    return _response(
        request,
        ApiProblem(503, "not_serving", "This server is unavailable.", retryable=True),
        headers={"Retry-After": "1"},
    )


def report_capacity_response(request: Request) -> JSONResponse:
    return _response(
        request,
        ApiProblem(503, "report_capacity_exceeded", "Reports are busy. Try again shortly.",
                   retryable=True),
        headers={"Retry-After": "1"},
    )


def metadata_storage_error_response(
    request: Request, error: MetadataStorageUnavailableError
) -> JSONResponse:
    """Use the same safe retryable failure inside and outside route middleware."""
    capacity = isinstance(error, MetadataCapacityError)
    code = "metadata_capacity_exceeded" if capacity else "metadata_storage_unavailable"
    log_safe_exception(LOGGER, request, error, status_code=503, error_code=code)
    return _response(
        request,
        ApiProblem(
            503,
            code,
            "Metadata is busy. Try again shortly."
            if capacity else "Durable metadata is temporarily unavailable",
            retryable=True,
        ),
        headers={"Retry-After": "1"},
    )


def install_api_error_handlers(application: FastAPI) -> None:
    @application.exception_handler(ApiProblem)
    async def handle_api_problem(request: Request, error: ApiProblem) -> JSONResponse:
        if error.limit_event is not None:
            principal = getattr(request.state, "principal", None)
            try:
                await run_in_threadpool(
                    request.app.state.services.metadata.limit_events.record,
                    new_limit_event(
                        error.limit_event,
                        error_code=error.code,
                        owner_id=getattr(principal, "user_id", None),
                        request_id=_request_id(request),
                        method=request.method,
                        path=request.url.path,
                        workspace_id=request.path_params.get("workspace_id"),
                        connection_id=request.path_params.get("connection_id"),
                    ),
                )
            except Exception as recording_error:
                # Observability must never replace the useful limit response.
                log_safe_exception(
                    LOGGER,
                    request,
                    recording_error,
                    status_code=503,
                    error_code="limit_event_recording_failed",
                )
        if error.status_code >= 500:
            log_safe_exception(
                LOGGER,
                request,
                error,
                status_code=error.status_code,
                error_code=error.code,
            )
        return _response(request, error)

    @application.exception_handler(RequestValidationError)
    async def handle_validation_error(
        request: Request,
        error: RequestValidationError,
    ) -> JSONResponse:
        fields = [
            {
                "location": [str(item) for item in issue.get("loc", ())],
                "message": issue.get("msg", "Invalid value"),
                "type": issue.get("type", "validation_error"),
            }
            for issue in error.errors()
        ]
        return _response(
            request,
            ApiProblem(
                422,
                "validation_error",
                "The request did not match the API contract",
                details={"fields": fields},
            ),
        )

    @application.exception_handler(StarletteHttpException)
    async def handle_http_error(
        request: Request,
        error: StarletteHttpException,
    ) -> JSONResponse:
        code = {
            404: "not_found",
            405: "method_not_allowed",
        }.get(error.status_code, "http_error")
        message = {
            404: "The requested API resource was not found",
            405: "The HTTP method is not supported for this API resource",
        }.get(error.status_code, "The request could not be completed")
        safe_headers = {
            name: value
            for name, value in (error.headers or {}).items()
            if name.lower() in {"allow", "www-authenticate"}
        }
        return _response(
            request,
            ApiProblem(error.status_code, code, message),
            headers=safe_headers,
        )

    @application.exception_handler(ConnectionStorageUnavailableError)
    async def handle_connection_storage_error(
        request: Request,
        error: ConnectionStorageUnavailableError,
    ) -> JSONResponse:
        log_safe_exception(
            LOGGER,
            request,
            error,
            status_code=503,
            error_code="connection_storage_unavailable",
        )
        return _response(
            request,
            ApiProblem(
                503,
                "connection_storage_unavailable",
                str(error),
                retryable=True,
            ),
        )

    @application.exception_handler(ConnectionTargetForbiddenError)
    async def handle_connection_target_forbidden(
        request: Request,
        error: ConnectionTargetForbiddenError,
    ) -> JSONResponse:
        return _response(
            request,
            ApiProblem(403, error.code, str(error)),
        )

    @application.exception_handler(MetadataStorageUnavailableError)
    async def handle_metadata_storage_error(
        request: Request,
        error: MetadataStorageUnavailableError,
    ) -> JSONResponse:
        return metadata_storage_error_response(request, error)

    @application.exception_handler(ConnectionCredentialUnreadableError)
    async def handle_connection_credential_error(
        request: Request,
        error: ConnectionCredentialUnreadableError,
    ) -> JSONResponse:
        log_safe_exception(
            LOGGER,
            request,
            error,
            status_code=500,
            error_code="connection_credential_unreadable",
        )
        return _response(
            request,
            ApiProblem(
                500,
                "connection_credential_unreadable",
                str(error),
            ),
        )

    @application.exception_handler(Exception)
    async def handle_unexpected_error(request: Request, error: Exception) -> JSONResponse:
        log_safe_exception(
            LOGGER,
            request,
            error,
            status_code=500,
            error_code="internal_error",
        )
        return _response(
            request,
            ApiProblem(
                500,
                "internal_error",
                "The server could not complete the request",
            ),
        )
