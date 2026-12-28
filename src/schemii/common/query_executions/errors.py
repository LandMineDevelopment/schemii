"""Errors shared by query execution consumers and the retained-result runtime."""

from schemii.common.api.errors import ApiProblem
from schemii.common.backends.errors import (
    ConnectionCapacityError, ConsoleLimitError, ConsoleQueryError, GatewayError,
)
from schemii.common.metadata.limit_events import LimitEventNotice


class ConsoleServiceError(RuntimeError):
    def __init__(
        self, status: int, code: str, message: str, *,
        details: dict[str, object] | None = None,
        retryable: bool = False,
        limit_event: LimitEventNotice | None = None,
    ) -> None:
        self.status = status
        self.code = code
        self.details = details or {}
        self.retryable = retryable
        self.limit_event = limit_event
        super().__init__(message)

    def as_problem(self) -> ApiProblem:
        return ApiProblem(
            self.status, self.code, str(self), details=self.details,
            retryable=self.retryable, limit_event=self.limit_event,
        )


def limit_notice(error: Exception) -> LimitEventNotice | None:
    if not isinstance(error, (ConsoleLimitError, ConnectionCapacityError)) or error.limit is None:
        return None
    return LimitEventNotice(
        resource=error.resource if isinstance(error, ConsoleLimitError) else "postgres_connections",
        limit_name=error.limit_name,
        configured_limit=error.limit,
        observed_value=error.observed,
    )


def gateway_error(error: GatewayError) -> ConsoleServiceError:
    notice = limit_notice(error)
    if notice is not None:
        capacity = isinstance(error, ConnectionCapacityError)
        details: dict[str, object] = {
            "resource": notice.resource,
            "limitName": notice.limit_name,
            "limit": notice.configured_limit,
            "observed": notice.observed_value,
        }
        if isinstance(error, ConsoleLimitError):
            details["statementIndex"] = error.statement_index
        return ConsoleServiceError(
            503 if capacity else 422, error.code, str(error),
            retryable=capacity, details=details, limit_event=notice,
        )
    if isinstance(error, ConsoleQueryError):
        return ConsoleServiceError(502, error.code, str(error), details={
            "sqlstate": error.sqlstate, "statementIndex": error.statement_index,
            "timeoutReason": "statement_timeout" if "statement timeout" in str(error).lower() else "lock_timeout" if "lock timeout" in str(error).lower() else None,
        })
    return ConsoleServiceError(502, error.code, str(error))
