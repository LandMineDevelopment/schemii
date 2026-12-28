"""Shared Console receipt types and the bound metadata transaction."""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Callable, Iterator
from uuid import UUID

from schemii.common.backends.console import (
    ConsoleExecution,
    ConsoleTransaction,
    ReportCancellation,
)
from schemii.common.metadata.permits import Owner

from .control_store import ManagedControls


class ConsoleRepositoryError(RuntimeError):
    pass


class ConsoleNotFoundError(ConsoleRepositoryError):
    pass


class ConsoleConflictError(ConsoleRepositoryError):
    def __init__(self, code: str, message: str) -> None:
        self.code = code
        super().__init__(message)


class ConsoleResultGoneError(ConsoleRepositoryError):
    pass


class ConsoleLimitReachedError(ConsoleRepositoryError):
    def __init__(self, resource: str, limit: int, observed: int) -> None:
        self.resource = resource
        self.limit = limit
        self.observed = observed
        super().__init__(f"The {resource} limit has been reached")


class ConsoleStorageUnavailableError(ConsoleRepositoryError):
    pass


@dataclass(frozen=True, slots=True)
class ConsoleTarget:
    connection_id: str
    connection_revision: int
    database: str
    namespace: str
    connection_owner_id: str | None = None


@dataclass(frozen=True, slots=True)
class ConsoleExecutionRecord:
    owner_id: str
    execution: ConsoleExecution
    workspace_revision: int | None
    target: ConsoleTarget
    statements: tuple[str, ...]
    page_size: int
    cancel_requested: bool = False
    report_only: bool = False
    generation: UUID | None = None


@dataclass(frozen=True, slots=True)
class StopReceipt:
    acknowledgement: ReportCancellation
    generation: UUID | None
    readable_here: bool


@dataclass(frozen=True, slots=True)
class ConsoleTransactionRecord:
    owner_id: str
    transaction: ConsoleTransaction
    workspace_revision: int
    target: ConsoleTarget
    maximum_expires_at: datetime
    commit_pending: bool = False
    local: bool = True


class ReceiptStore:
    def __init__(
        self,
        connection_factory: Callable[[], Any],
        *,
        owner: Owner | None = None,
        control_factory: Callable[[], Any] | None = None,
    ) -> None:
        self._connection_factory = connection_factory
        self.controls: ManagedControls | None = None
        if (
            owner is not None
            and control_factory is not None
            and control_factory is not connection_factory
        ):
            self.controls = ManagedControls(owner, connection_factory, control_factory)
        elif owner is not None or control_factory is not None:
            raise ValueError("A managed owner requires a separate control factory")
        self._runtime_id = self.controls.runtime_id if self.controls else None

    def _require_local(self, row):
        if row["runtime_id"] != self._runtime_id:
            raise ConsoleConflictError(
                "console_wrong_runtime", "Use the original operation owner."
            )

    @contextmanager
    def _transaction(
        self, *, existing: bool | None = None, control: bool = False
    ) -> Iterator[Any]:
        try:
            runtime = self.controls
            connect = (
                runtime.control if runtime and control else self._connection_factory
            )
            with connect() as transaction:
                if runtime and existing is not None:
                    with transaction.cursor() as cursor:
                        runtime.guard(cursor, existing=existing)
                yield transaction
                if runtime and existing is not None:
                    with transaction.cursor() as cursor:
                        runtime.guard(cursor, existing=existing)
        except ConsoleRepositoryError:
            raise
        except Exception as error:
            if getattr(error, "sqlstate", None) == "23505":
                constraint = getattr(
                    getattr(error, "diag", None), "constraint_name", None
                )
                if constraint == "console_transactions_one_active_workspace":
                    raise ConsoleConflictError(
                        "console_transaction_active",
                        "This workspace already has an open Console transaction",
                    ) from error
                if constraint == "console_saved_queries_owner_workspace_name":
                    raise ConsoleConflictError(
                        "console_saved_query_name_exists",
                        "A saved query already uses this name",
                    ) from error
                if constraint == "console_executions_one_active_console":
                    raise ConsoleConflictError(
                        "console_execution_active",
                        "This query editor already has an active execution",
                    ) from error
                raise ConsoleConflictError(
                    "console_execution_active",
                    "This workspace already has an active Console execution",
                ) from error
            raise ConsoleStorageUnavailableError(
                "Console metadata is temporarily unavailable"
            ) from error

    def request_cancel(self, owner_id, execution_id, now) -> StopReceipt:
        """Commit before signalling. Even a long script needs only a small reply."""
        with (
            self._transaction(existing=True, control=True) as db,
            db.cursor() as cursor,
        ):
            cursor.execute(
                """
                UPDATE schemii.console_executions
                   SET cancel_requested = true, revision = revision + 1,
                       stop_requested_at = clock_timestamp(), updated_at = %s,
                       status = CASE WHEN status = 'reserved' THEN 'cancelled' ELSE status END,
                       stop_observed_at = CASE WHEN status = 'reserved' THEN clock_timestamp() END,
                       delivery_finished_at = CASE WHEN status = 'reserved' THEN clock_timestamp() END,
                       error_code = CASE WHEN status = 'reserved' THEN 'postgres_console_cancelled' END,
                       error_message = CASE WHEN status = 'reserved' THEN 'Console execution was cancelled' END
                 WHERE owner_id = %s AND id = %s AND NOT cancel_requested
                   AND delivery_finished_at IS NULL AND owner_lost_at IS NULL
                   AND (status IN ('reserved','running') OR (status = 'succeeded' AND runtime_id IS NOT NULL))
                 RETURNING status, generation, report_only, runtime_id
            """,
                (now, owner_id, execution_id),
            )
            row = cursor.fetchone()
            if row is None:
                cursor.execute(
                    """
                    SELECT status, generation, report_only, runtime_id
                      FROM schemii.console_executions
                     WHERE owner_id = %s AND id = %s
                """,
                    (owner_id, execution_id),
                )
                row = cursor.fetchone()
            if row is None:
                raise ConsoleNotFoundError()
            return StopReceipt(
                ReportCancellation(id=execution_id, status=row["status"]),
                row["generation"],
                row["runtime_id"] == self._runtime_id and not row["report_only"],
            )

    def close_result(self, owner_id, workspace_id, execution_id, result_id, now):
        """Scope graceful close without loading SQL, result shapes or target bindings."""
        with (
            self._transaction(existing=True, control=True) as db,
            db.cursor() as cursor,
        ):
            cursor.execute(
                """
                WITH owned AS (
                    SELECT id FROM schemii.console_executions
                     WHERE owner_id = %s AND id = %s
                       AND workspace_id IS NOT DISTINCT FROM %s
                ), closed AS (
                    UPDATE schemii.console_results r SET closed_at = %s FROM owned
                     WHERE r.id = %s AND r.execution_id = owned.id AND r.closed_at IS NULL
                     RETURNING r.id
                )
                SELECT EXISTS(SELECT FROM closed) AS changed FROM owned
            """,
                (owner_id, execution_id, workspace_id, now, result_id),
            )
            result = cursor.fetchone()
            if not result:
                raise ConsoleNotFoundError()
            if not result["changed"]:
                raise ConsoleResultGoneError()

    def recover_interrupted(self, now):
        with (
            self._transaction(existing=True, control=True) as connection,
            connection.cursor() as cursor,
        ):
            cursor.execute(
                """
                UPDATE schemii.console_executions e
                   SET status = CASE WHEN status IN ('reserved','running') THEN 'failed' ELSE status END,
                       revision = revision + 1,
                       error_code = CASE WHEN status IN ('reserved','running')
                                         THEN 'console_execution_interrupted' ELSE error_code END,
                       error_message = CASE WHEN status IN ('reserved','running')
                                         THEN 'Console execution stopped before producing a result' ELSE error_message END,
                       updated_at = %s, owner_lost_at = clock_timestamp()
                 WHERE (status IN ('reserved','running') OR
                        (runtime_id IS NOT NULL AND status = 'succeeded' AND delivery_finished_at IS NULL))
                   AND owner_lost_at IS NULL AND """
                + _ABANDONED,
                (now, self.controls is not None),
            )

    def recover_transactions(self, now):
        with (
            self._transaction(existing=True, control=True) as connection,
            connection.cursor() as cursor,
        ):
            cursor.execute(
                """
                UPDATE schemii.console_transactions
                   SET status = CASE WHEN commit_pending THEN 'uncertain' ELSE 'expired' END,
                       commit_pending = false, revision = revision + 1,
                       updated_at = %s, expires_at = LEAST(%s, maximum_expires_at)
                 WHERE status IN ('open','failed') AND """
                + _ABANDONED,
                (now, now, self.controls is not None),
            )


# Recovery is valid only in the admitted profile. In a cluster, membership
# expiry is loss of delivery authority, never evidence of target rollback.
_ABANDONED = """
    EXISTS (
        SELECT 1 FROM metadata.deployment d
         WHERE d.phase = 'open' AND d.profile = CASE WHEN %s THEN 'cluster' ELSE 'single' END
           AND (d.profile = 'single' OR (
                NOT EXISTS (
                    SELECT 1 FROM metadata.app_members m
                     WHERE m.incarnation = runtime_id AND m.epoch = d.epoch
                ) OR EXISTS (
                    -- A pending renewal can still commit after the old expiry.
                    -- Only a locked stale incarnation is positive evidence of loss.
                    SELECT 1 FROM metadata.app_members m
                     WHERE m.incarnation = runtime_id AND m.epoch = d.epoch
                       AND (m.state NOT IN ('ready','draining') OR m.expires_at <= clock_timestamp())
                       FOR SHARE SKIP LOCKED
                )
           ))
    )
"""
