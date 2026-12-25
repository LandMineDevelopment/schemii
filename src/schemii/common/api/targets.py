"""Translate safe target failures into API problems and limit events."""

from schemii.common.backends.errors import (
    CatalogLimitError,
    ConnectionCapacityError,
    ConnectionError as TargetConnectionError,
    DatabaseMismatchError,
    DriverUnavailableError,
    GatewayError,
    InvalidNamespaceError,
    NamespaceNotFoundError,
)
from schemii.common.metadata.limit_events import LimitEventNotice

from .errors import ApiProblem


def target_api_problem(error: GatewayError) -> ApiProblem:
    status = 502
    retryable = isinstance(error, (TargetConnectionError, ConnectionCapacityError))
    details: dict[str, object] = {}
    limit_event = None
    if isinstance(error, (DriverUnavailableError, ConnectionCapacityError)):
        status = 503
    elif isinstance(error, DatabaseMismatchError):
        status = 409
    elif isinstance(error, NamespaceNotFoundError):
        status = 404
    elif isinstance(error, (InvalidNamespaceError, CatalogLimitError)):
        status = 422

    if isinstance(error, (CatalogLimitError, ConnectionCapacityError)):
        # The API and the recorded event use different catalog resource names.
        if isinstance(error, CatalogLimitError):
            resource = error.category
            event_resource = f"postgres_catalog_{resource}"
        else:
            resource = event_resource = "postgres_connections"
        details = {
            "resource": resource,
            "limitName": error.limit_name,
            "limit": error.limit,
            "observed": error.observed,
        }
        limit_event = LimitEventNotice(
            resource=event_resource,
            limit_name=error.limit_name,
            configured_limit=error.limit,
            observed_value=error.observed,
        )
    return ApiProblem(
        status,
        error.code,
        str(error),
        retryable=retryable,
        details=details,
        limit_event=limit_event,
    )
