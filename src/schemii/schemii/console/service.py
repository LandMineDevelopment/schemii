"""Product authority, receipts and bounded leases for console executions."""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from collections import OrderedDict
from datetime import datetime, timedelta, timezone
import csv
import io
import logging
import threading
import secrets
from contextlib import contextmanager, nullcontext
import time
from typing import Callable, Iterator, Mapping

from schemii.common.api.errors import ApiProblem
from schemii.common.backends import BackendUnavailableError
from schemii.common.connections.operations import TargetBinding, TargetChangedError, TargetOperation
from schemii.common.connections.policy import ConnectionTargetForbiddenError
from schemii.common.connections.service import ConnectionService, ProductConnectionAccess
from schemii.common.connections.store import ConnectionNotFoundError
from schemii.common.errors import MetadataStorageUnavailableError
from schemii.common.query_executions.errors import ConsoleServiceError
from schemii.common.query_executions.activity import report_progress
from schemii.common.query_executions.cancellation import check_query_authority
from schemii.schemii.ai.source_decision import ApprovedSource, check_retained_sources
from schemii.common.metadata.limit_events import (
    LimitEventNotice,
    LimitEventRecorder,
    new_limit_event,
)
from schemii.common.backends.adapter import ManagedTransaction, RawAccess, RetainedRead, RetainedSession
from schemii.common.backends.budgets import ReadCancellation
from schemii.common.backends.errors import (
    ConsoleCancelledError,
    ConsoleLimitError,
    ConsoleQueryError,
    CommitUncertainError,
    ConnectionCapacityError,
    GatewayError,
)
from schemii.common.backends.registry import BackendRegistry, console_dialect
from schemii.common.backends.results import QueryResult, Statement
from schemii.common.backends.console import (
    ConsoleStatementValidationError,
    MAX_CONSOLE_STATEMENTS,
    ConsoleExecution,
    ConsoleExecutionCreate,
    ManagedReadCreate,
    ReportCancellation,
    ConsoleResultPage,
    ConsoleSettings,
    ConsoleTransaction,
    ConsoleTransactionCommand,
    ConsoleTransactionCreate,
    ConsoleTransactionExecutionCreate,
)
from schemii.schemii.workspaces.store import (
    WorkspaceNotFoundError,
    WorkspaceRepository,
    WorkspaceTarget,
)

from .repository import (
    ConsoleConflictError,
    ConsoleExecutionRecord,
    ConsoleNotFoundError,
    ConsoleRepository,
    ConsoleRepositoryError,
    ConsoleLimitReachedError,
    ConsoleResultGoneError,
    ConsoleStorageUnavailableError,
    ConsoleTarget,
)
from .models import (
    ConsoleHistoryEntry,
    ConsoleSavedQuery,
    ConsoleSavedQueryCreate,
    ConsoleSavedQueryUpdate,
)


DEFAULT_CONSOLE_SETTINGS = ConsoleSettings(
    revision=1,
    write_intent=False,
    default_mode="managed_read",
    statement_limit=MAX_CONSOLE_STATEMENTS,
    row_page_size=100,
)
LOGGER = logging.getLogger(__name__)
CONSOLE_TRANSACTION_IDLE_TTL = timedelta(minutes=5)
CONSOLE_TRANSACTION_MAXIMUM_TTL = timedelta(minutes=30)


@contextmanager
def console_access_errors(*, missing_status: int | None = None):
    """Map only resolver errors. Specialized report and session denials pass through."""
    try:
        yield
    except TargetChangedError as error:
        raise ConsoleServiceError(409, "console_target_changed", "The database target changed") from error
    except ConnectionNotFoundError as error:
        if missing_status is not None:
            raise ConsoleServiceError(
                missing_status, "console_connection_missing", "The PostgreSQL connection was not found"
            ) from error
        raise ConsoleServiceError(
            403, "console_connection_revoked", "Access to the PostgreSQL connection was revoked"
        ) from error
    except ConnectionTargetForbiddenError as error:
        raise ConsoleServiceError(403, error.code, str(error)) from error
    except BackendUnavailableError as error:
        raise ConsoleServiceError(503, error.code, str(error)) from error


def check_target(access, owner_id: str, target: ConsoleTarget, operation: TargetOperation,
                 *, expected: TargetBinding | None = None) -> TargetBinding:
    """Keep the existing workspace/receipt owner and revision checks as well as the operation."""
    with console_access_errors():
        binding = access.check_operation(owner_id, target.connection_id, operation, expected=expected)
        identity = binding.identity
        if (binding.actor_id != owner_id or identity.profile_id != target.connection_id
                or identity.revision != target.connection_revision
                or identity.owner_id != (target.connection_owner_id or owner_id)):
            raise TargetChangedError()
        return binding


@dataclass(frozen=True, slots=True)
class _ExecutionScope:
    """Process-local evidence only. Never keep a credential or a report request."""

    binding: TargetBinding
    operation: TargetOperation
    report_id: str | None
    also_explain: bool
    check_sources: Callable[[], None] | None = field(default=None, repr=False)
    source_entries: Mapping[str, object] | None = field(default=None, repr=False)
    approved_sources: tuple[ApprovedSource, ...] | None = field(default=None, repr=False)
    parameters: tuple[tuple[object, ...], ...] = field(default=(), repr=False)

    def check(self, record: ConsoleExecutionRecord, access) -> None:
        if self.report_id != getattr(access, "resource_id", None):
            raise ConsoleServiceError(403, "report_result_private", "Use the original report to read this result.")
        check_target(access, record.owner_id, record.target, self.operation, expected=self.binding)
        if self.also_explain:
            check_target(access, record.owner_id, record.target, TargetOperation.EXPLAIN, expected=self.binding)


class _StatementAccessError(ConsoleQueryError):
    """Carry an access denial through the gateway's statement cleanup path."""

    def __init__(self, error: ConsoleServiceError | ApiProblem, index: int):
        super().__init__(str(error), statement_index=index)
        self.code = error.code


@dataclass(slots=True)
class _ActiveConsoleExecution:
    cancel: ReadCancellation = field(default_factory=ReadCancellation)
    lease: RetainedRead | ManagedTransaction | None = None

    @property
    def cancelled(self) -> bool:
        return self.cancel.cancelled


@dataclass(slots=True)
class _ActiveConsoleTransaction:
    owner_id: str
    workspace_id: str
    console_id: str
    binding: TargetBinding
    lease: ManagedTransaction
    expires_at: datetime
    lock: threading.RLock
    rollback_only: bool = False


@dataclass(slots=True)
class _TransientConsoleResult:
    owner_id: str
    workspace_id: str | None
    execution_id: str
    result_id: str
    query: QueryResult
    page_size: int
    expires_at: datetime
    read_session: RetainedRead | None = None
    first_page_requested: bool = False
    streaming_export_claimed: bool = False
    active_exports: int = 0
    pending_close: bool = False


@dataclass(slots=True)
class _ActiveConsoleReadSession:
    owner_id: str
    workspace_id: str | None
    connection_id: str
    connection_revision: int
    lease: RetainedRead
    fetch_lock: threading.Lock = field(default_factory=threading.Lock)


class _ConsoleCsvExport(Iterator[bytes]):
    """Own a result lease even before its generator's first iteration."""

    def __init__(self, iterator, release, cancel):
        self._iterator = iterator
        self._release = release
        self._cancel = cancel
        self._iteration_lock = threading.RLock()
        self._signal_lock = threading.RLock()
        self._closed = False
        self._cancelled = False
        self._fetching = False

    def __iter__(self):
        return self

    def __next__(self):
        with self._iteration_lock:
            with self._signal_lock:
                if self._closed or self._cancelled:
                    self.close()
                    raise StopIteration
            try:
                chunk = next(self._iterator)
                with self._signal_lock:
                    if self._cancelled:
                        self.close()
                        raise StopIteration
                return chunk
            except BaseException:
                self.close()
                raise

    def cancel(self):
        # Signalling must not wait for the lock held by a blocked next().
        with self._signal_lock:
            if self._closed or self._cancelled:
                return
            self._cancelled = True
            if self._fetching:
                self._cancel()

    @contextmanager
    def fetching(self, lock):
        # Waiting for another reader must remain interruptible without sending
        # cancellation to that reader's PostgreSQL operation.
        while not lock.acquire(timeout=0.05):
            with self._signal_lock:
                if self._cancelled:
                    yield False
                    return
        try:
            with self._signal_lock:
                accepted = not self._cancelled
                self._fetching = accepted
            yield accepted
        finally:
            with self._signal_lock:
                self._fetching = False
            lock.release()

    def close(self):
        self.cancel()
        with self._iteration_lock:
            with self._signal_lock:
                if self._closed:
                    return
                self._closed = True
            try:
                self._iterator.close()
            finally:
                self._release()


@dataclass(frozen=True, slots=True)
class _ExecutionRead:
    """One authorized common-route read, never cached across requests."""

    _service: ConsoleService
    _record: ConsoleExecutionRecord
    _access: ProductConnectionAccess
    binding: TargetBinding

    @property
    def execution(self) -> ConsoleExecution:
        return self._record.execution

    def activity(self) -> dict:
        return self._service._activity_for(self._record, self._access)

    def page(self, result_id: str, cursor: str | None, *, page_size: int | None) -> ConsoleResultPage:
        return self._service._page(self._record, self._access, result_id, cursor, page_size)

    def export_csv(self, result_id: str) -> _ConsoleCsvExport:
        return self._service._export_csv(self._record, result_id, self._access)


class ConsoleService:
    def __init__(
        self,
        *,
        repository: ConsoleRepository,
        connection_access: ProductConnectionAccess,
        backends: BackendRegistry,
        workspaces: WorkspaceRepository,
        result_ttl: timedelta = timedelta(minutes=15),
        row_page_size: int = 100,
        page_memory_bytes: int = 4 * 1024 * 1024,
        maximum_live_read_sessions: int = 12,
        maximum_live_read_sessions_per_identity: int = 4,
        query_history_limit: int = 100,
        statement_limit: int = MAX_CONSOLE_STATEMENTS,
        transaction_idle_ttl: timedelta = CONSOLE_TRANSACTION_IDLE_TTL,
        transaction_maximum_ttl: timedelta = CONSOLE_TRANSACTION_MAXIMUM_TTL,
        maximum_saved_queries_per_workspace: int = 100,
        limit_events: LimitEventRecorder | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        if result_ttl <= timedelta(0):
            raise ValueError("Console result TTL must be positive")
        if not 1 <= row_page_size <= 1000:
            raise ValueError("Console row page size must be between 1 and 1000")
        if query_history_limit < 0:
            raise ValueError("Console query history limit cannot be negative")
        if page_memory_bytes < 1:
            raise ValueError("Console page memory limit must be positive")
        if maximum_live_read_sessions < 1:
            raise ValueError("Maximum live Console read sessions must be positive")
        if not 1 <= maximum_live_read_sessions_per_identity <= maximum_live_read_sessions:
            raise ValueError("Per-identity Console read session capacity is invalid")
        if statement_limit < 1:
            raise ValueError("Console statement limit must be positive")
        if transaction_idle_ttl <= timedelta(0):
            raise ValueError("Console transaction idle TTL must be positive")
        if transaction_maximum_ttl < transaction_idle_ttl:
            raise ValueError("Console transaction maximum TTL cannot be shorter than idle TTL")
        if maximum_saved_queries_per_workspace < 1:
            raise ValueError("Saved query limit must be positive")
        self._repository = repository
        self._connections = connection_access
        self._workspaces = workspaces
        self._result_ttl = result_ttl
        self._row_page_size = row_page_size
        self._page_memory_bytes = page_memory_bytes
        self._maximum_live_read_sessions = maximum_live_read_sessions
        self._maximum_live_read_sessions_per_identity = (
            maximum_live_read_sessions_per_identity
        )
        self._query_history_limit = query_history_limit
        self._statement_limit = statement_limit
        self._transaction_idle_ttl = transaction_idle_ttl
        self._transaction_maximum_ttl = transaction_maximum_ttl
        self._maximum_saved_queries_per_workspace = maximum_saved_queries_per_workspace
        self._limit_events = limit_events
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._active_targets: dict[str, _ActiveConsoleExecution] = {}
        self._active_targets_lock = threading.RLock()
        self._activity: dict[str, dict] = {}
        self._active_transactions: dict[str, _ActiveConsoleTransaction] = {}
        self._active_transactions_lock = threading.RLock()
        self._transient_results: dict[str, _TransientConsoleResult] = {}
        self._result_cursors: dict[str, tuple[str, int, datetime]] = {}
        self._transient_results_lock = threading.RLock()
        self._execution_scopes: dict[str, tuple[_ExecutionScope, datetime | None]] = {}
        # Execution ID to owner. Protection shares the scope's expiry, including
        # its dispatch pin and the fresh retention period at publication.
        self._protected_results: dict[str, str] = {}
        self._active_read_sessions: OrderedDict[
            str, _ActiveConsoleReadSession
        ] = OrderedDict()
        self._repository.recover_interrupted(self._clock())
        self._repository.recover_transactions(self._clock())
        self._repository.prune_operational_receipts(
            self._clock() - self._result_ttl
        )
        self._repository.prune_history(self._query_history_limit)
        backends.register_retained_connection_reclaimer(self._reclaim_expired_transaction)
        backends.register_retained_connection_reclaimer(self._reclaim_read_session)

    def observation_snapshot(self) -> dict:
        """Nonblocking owner snapshots; domains are not a global transaction."""
        counts: dict[str, object] = {}
        if self._transient_results_lock.acquire(blocking=False):
            try:
                counts.update(readRegistryStatus="available", readSessionHandles=len(self._active_read_sessions),
                              resultPageTokens=len(self._result_cursors), transientResults=len(self._transient_results))
                cursors: list[dict] = []
                for active in self._active_read_sessions.values():
                    snapshot = getattr(active.lease, "observation_snapshot", None)
                    cursor = snapshot() if callable(snapshot) else {"status": "unavailable"}
                    cursors.append(cursor)
                if all(cursor["status"] == "available" for cursor in cursors):
                    counts["nativeCursors"] = sum(cursor["nativeCursors"] for cursor in cursors)
                    counts["nativeCursorStatus"] = "available"
                else:
                    counts["nativeCursorStatus"] = "unavailable_or_busy"
            finally:
                self._transient_results_lock.release()
        else:
            counts["readRegistryStatus"] = "busy"
        for name, lock, registry in (("activeTargetHandles", self._active_targets_lock, self._active_targets),
                                    ("manualTransactionHandles", self._active_transactions_lock, self._active_transactions)):
            if lock.acquire(blocking=False):
                try:
                    counts[name] = len(registry)
                finally:
                    lock.release()
            else:
                counts[f"{name}Status"] = "busy"
        return counts

    def set_connection_access(self, connection_access: ProductConnectionAccess) -> None:
        """Set the product-scoped access used by console requests and sessions."""

        self._connections = connection_access

    def settings(self, owner_id: str) -> ConsoleSettings:
        try:
            revision, page_size = self._repository.settings(owner_id)
        except ConsoleRepositoryError as error:
            raise self._repository_error(error) from error
        return DEFAULT_CONSOLE_SETTINGS.model_copy(
            update={
                "revision": revision,
                "row_page_size": min(page_size or self._row_page_size, self._row_page_size),
                "maximum_row_page_size": self._row_page_size,
                "statement_limit": self._statement_limit,
            },
            deep=True,
        )

    def update_settings(self, owner_id: str, expected_revision: int, page_size: int) -> ConsoleSettings:
        if page_size > self._row_page_size:
            raise ConsoleServiceError(
                422,
                "console_page_size_limit",
                f"Rows per page cannot exceed the administrator limit of {self._row_page_size}",
                details={"maximumRowPageSize": self._row_page_size},
                limit_event=LimitEventNotice(
                    resource="console_page_rows",
                    limit_name="console.row_page_size",
                    configured_limit=self._row_page_size,
                    observed_value=page_size,
                ),
            )
        try:
            self._repository.update_settings(owner_id, expected_revision, page_size)
        except ConsoleRepositoryError as error:
            raise self._repository_error(error) from error
        return self.settings(owner_id)

    def history(
        self, owner_id: str, workspace_id: str, limit: int | None
    ) -> list[ConsoleHistoryEntry]:
        """Return bounded replay history without projecting execution telemetry."""

        self._require_workspace(owner_id, workspace_id)
        effective_limit = self._query_history_limit
        if limit is not None:
            effective_limit = min(effective_limit, limit)
        if effective_limit == 0:
            return []
        try:
            return self._repository.list_history(
                owner_id, workspace_id, effective_limit
            )
        except ConsoleRepositoryError as error:
            raise self._repository_error(error) from error

    def saved_queries(self, owner_id: str, workspace_id: str) -> list[ConsoleSavedQuery]:
        self._require_workspace(owner_id, workspace_id)
        try:
            return self._repository.list_saved_queries(owner_id, workspace_id)
        except ConsoleRepositoryError as error:
            raise self._repository_error(error) from error

    def create_saved_query(
        self, owner_id: str, workspace_id: str, request: ConsoleSavedQueryCreate
    ) -> ConsoleSavedQuery:
        self._require_workspace(owner_id, workspace_id)
        try:
            return self._repository.create_saved_query(
                owner_id,
                workspace_id,
                request.name,
                request.sql,
                request.starter,
                self._clock(),
                self._maximum_saved_queries_per_workspace,
            )
        except ConsoleLimitReachedError as error:
            limit_name = "console.maximum_saved_queries_per_workspace"
            raise ConsoleServiceError(
                409,
                "console_saved_query_limit_reached",
                f"This workspace already has {error.limit} saved queries. Delete an unused saved query or ask the administrator to raise {limit_name}.",
                details={"resource": "saved_queries", "limitName": limit_name, "limit": error.limit, "observed": error.observed},
                limit_event=LimitEventNotice(
                    resource="saved_queries",
                    limit_name=limit_name,
                    configured_limit=error.limit,
                    observed_value=error.observed,
                ),
            ) from error
        except ConsoleRepositoryError as error:
            raise self._repository_error(error) from error

    def update_saved_query(
        self,
        owner_id: str,
        workspace_id: str,
        query_id: str,
        request: ConsoleSavedQueryUpdate,
    ) -> ConsoleSavedQuery:
        self._require_workspace(owner_id, workspace_id)
        try:
            return self._repository.update_saved_query(
                owner_id,
                workspace_id,
                query_id,
                request.expected_revision,
                request.name,
                request.sql,
                self._clock(),
            )
        except ConsoleNotFoundError as error:
            raise ConsoleServiceError(
                404,
                "console_saved_query_not_found",
                "Saved query was not found",
            ) from error
        except ConsoleRepositoryError as error:
            raise self._repository_error(error) from error

    def delete_saved_query(
        self, owner_id: str, workspace_id: str, query_id: str, expected_revision: int
    ) -> None:
        self._require_workspace(owner_id, workspace_id)
        try:
            self._repository.delete_saved_query(
                owner_id, workspace_id, query_id, expected_revision
            )
        except ConsoleNotFoundError as error:
            raise ConsoleServiceError(
                404,
                "console_saved_query_not_found",
                "Saved query was not found",
            ) from error
        except ConsoleRepositoryError as error:
            raise self._repository_error(error) from error

    def _require_workspace(self, owner_id: str, workspace_id: str) -> None:
        workspace = self._workspace(owner_id, workspace_id)
        if not workspace.connection_id or not workspace.database or not workspace.namespace:
            raise ConsoleServiceError(
                409,
                "console_target_required",
                "A database-backed workspace is required for SQL Console data",
            )

    def reserve(
        self,
        owner_id: str,
        workspace_id: str,
        request: ConsoleExecutionCreate,
        *,
        expected: TargetBinding | None = None,
        approved_sources: tuple[ApprovedSource, ...] | None = None,
        explain_analyze: bool | None = None,
        check_session=None,
    ) -> ConsoleExecution:
        workspace, target = self._workspace_target(
            owner_id, workspace_id, request.expected_workspace_revision
        )
        return self._reserve_read(
            owner_id, workspace_id, workspace.revision, target, request,
            self._connections, TargetOperation.CONSOLE_READ, expected,
            approved_sources=approved_sources, explain_analyze=explain_analyze, check_session=check_session,
        )

    def reserve_read_target(
        self,
        owner_id: str,
        *,
        connection_id: str,
        database: str,
        namespace: str,
        console_id: str,
        statements: list[str | Statement],
        row_page_size: int | None = None,
        protect_result: bool = False,
        connection_access=None,
        operation: TargetOperation | None = None,
        expected: TargetBinding | None = None,
    ) -> ConsoleExecution:
        """Reserve product-compiled reads without manufacturing a Schemii workspace.

        The caller owns model/parameter authorization. This boundary still resolves
        current operation authority, validates read-only SQL, and uses the same bounded
        execution runtime as the SQL Console. Receipts expire normally; these reads
        do not enter the workspace's human-authored query history.
        """
        access = self._connections if connection_access is None else connection_access
        if operation is None:
            if hasattr(access, "resource_id"):
                operation = TargetOperation.REPORT_READ
            else:
                operation = {
                    "schemii": TargetOperation.CONSOLE_READ,
                    "schemoo": TargetOperation.MODEL_READ,
                    "schemer": TargetOperation.REPORT_READ,
                }.get(getattr(access, "product", ""))
        if operation not in (
            TargetOperation.CONSOLE_READ, TargetOperation.EXPLAIN, TargetOperation.MODEL_READ,
            TargetOperation.REPORT_READ, TargetOperation.REPORT_EXPORT,
        ):
            raise ConsoleServiceError(403, "target_operation_forbidden", "This read operation is not allowed.")
        with console_access_errors(missing_status=404):
            profile = access.get(owner_id, connection_id)
        if profile.database != database:
            raise ConsoleServiceError(
                409, "console_database_changed", "The database no longer matches its connection"
            )
        if not namespace or "\x00" in namespace:
            raise ConsoleServiceError(422, "invalid_namespace", "A valid schema is required")
        # A receipt stores only SQL text. Generated values belong to the
        # original in-process dispatch and its retained native read.
        parameters = tuple(item.parameters if isinstance(item, Statement) else () for item in statements)
        request = ManagedReadCreate(
            console_id=console_id,
            expected_settings_revision=self.settings(owner_id).revision,
            mode="managed_read",
            statements=[item.sql if isinstance(item, Statement) else item for item in statements],
        )
        target = ConsoleTarget(profile.id, profile.revision, database, namespace,
                               getattr(profile, "owner_id", None) if getattr(profile, "owner_id", None) != owner_id else None)
        # Result leases can expire while their receipts still contain diagnostics.
        # Persist the report boundary atomically with the reservation.
        return self._reserve_read(owner_id, None, None, target, request, access, operation,
                                  expected, row_page_size=row_page_size, protect_result=protect_result,
                                  parameters=parameters if any(parameters) else ())

    def _reserve_read(
        self, owner_id: str, workspace_id: str | None, workspace_revision: int | None,
        target: ConsoleTarget, request: ManagedReadCreate, access, operation: TargetOperation,
        expected: TargetBinding | None, *, row_page_size: int | None = None, protect_result: bool = False,
        approved_sources: tuple[ApprovedSource, ...] | None = None,
        explain_analyze: bool | None = None,
        parameters: tuple[tuple[object, ...], ...] = (),
        check_session=None,
    ) -> ConsoleExecution:
        if row_page_size is not None and (type(row_page_size) is not int or not 1 <= row_page_size <= self._row_page_size):
            raise ConsoleServiceError(422, "console_page_size_limit",
                                      f"Rows per batch must be between 1 and {self._row_page_size}",
                                      details={"maximumRowPageSize": self._row_page_size})
        try:
            self._repository.prune_operational_receipts(
                self._clock() - self._result_ttl
            )
        except ConsoleRepositoryError as error:
            raise self._repository_error(error) from error
        if request.mode != "managed_read":
            raise ConsoleServiceError(
                422,
                "console_mode_not_available",
                "Only managed read mode is available",
            )
        preferences = self._validate_settings_revision(owner_id, request.expected_settings_revision)
        with console_access_errors():
            dialect = console_dialect(access.get(owner_id, target.connection_id).backend)
        try:
            submitted = request.statements
            if explain_analyze is not None:
                submitted = [dialect.build_explain_sql(submitted[0], explain_analyze)]
            statements = dialect.validate_read_only(submitted, statement_limit=self._statement_limit)
        except ConsoleStatementValidationError as error:
            raise ConsoleServiceError(
                422,
                error.code,
                str(error),
                details=self._statement_error_details(error),
                limit_event=self._statement_limit_event(error),
            ) from error
        scope = self._bind_execution(dialect, access, owner_id, target, operation, statements, expected, approved_sources)
        if parameters:
            if len(parameters) != len(statements):
                raise ConsoleServiceError(422, "console_single_statement", "Submit one command per statement.")
            scope = replace(scope, parameters=parameters)
        if check_session is not None:
            check_session()
        try:
            record = self._repository.reserve(
                owner_id,
                workspace_id,
                request.console_id,
                workspace_revision,
                target,
                statements,
                row_page_size if row_page_size is not None else preferences.row_page_size,
                self._clock(),
                report_only=scope.binding.product == "schemer" or scope.report_id is not None,
            )
        except ConsoleRepositoryError as error:
            raise self._repository_error(error) from error
        self._remember_scope(record.execution.id, scope, protect_result=protect_result)
        return record.execution

    @staticmethod
    def _bind_execution(dialect, access, owner_id, target, operation, statements, expected, approved_sources=None) -> _ExecutionScope:
        # Recognize plans submitted as SQL, including mixed scripts and ANALYZE.
        authorities = {kind for sql in statements for kind in dialect.query_authorities(sql)}
        if operation is TargetOperation.EXPLAIN and "read" in authorities:
            raise ConsoleServiceError(422, "console_explain_required", "Expected a query plan request.")
        if operation is TargetOperation.CONSOLE_READ and "read" not in authorities:
            operation = TargetOperation.EXPLAIN
        binding = check_target(access, owner_id, target, operation, expected=expected)
        if binding.identity.resource.backend != dialect.engine:
            raise ConsoleServiceError(409, "console_target_changed", "The database target changed")
        also_explain = operation is not TargetOperation.EXPLAIN and bool(authorities - {"read"})
        if also_explain:
            check_target(access, owner_id, target, TargetOperation.EXPLAIN, expected=binding)
        check_sources = getattr(access, "check_sources", None) if binding.product == "schemoo" else None
        entries = access.source_entries if check_sources is not None else None
        if approved_sources is not None:
            with console_access_errors():
                check_retained_sources(access, binding, approved_sources)
        return _ExecutionScope(binding, operation, getattr(access, "resource_id", None), also_explain,
                               check_sources, entries, approved_sources)

    def _remember_scope(self, execution_id: str, scope: _ExecutionScope, *, protect_result: bool = False) -> None:
        with self._transient_results_lock:
            now = self._clock()
            self._purge_transient_results(now)
            self._execution_scopes[execution_id] = (scope, now + self._result_ttl)
            if protect_result:
                self._protected_results[execution_id] = scope.binding.actor_id

    def _scope(self, execution_id: str) -> _ExecutionScope:
        # The worker, transactions and cursors are process-bound. A restart
        # recovers their receipts, but cannot revive an unbound operation.
        with self._transient_results_lock:
            entry = self._execution_scopes.get(execution_id)
        if entry is None or (entry[1] is not None and entry[1] <= self._clock()):
            raise ConsoleServiceError(410, "console_result_replay_required", "Run the query again.")
        return entry[0]

    def _authorize_record(self, record, access, *, export=False) -> _ExecutionScope:
        try:
            scope = self._scope(record.execution.id)
            if record.execution.workspace_id is not None:
                self._check_workspace(record.owner_id, record.execution.workspace_id, record.target)
            scope.check(record, access)
            if export:
                check_target(access, record.owner_id, record.target, TargetOperation.CSV_EXPORT,
                             expected=scope.binding)
            # Retained reads may use ordinary product access after the original
            # assistant is gone. The execution still depends on every source.
            if scope.check_sources is not None:
                with console_access_errors():
                    scope.check_sources()
            if scope.approved_sources is not None:
                with console_access_errors():
                    check_retained_sources(self._connections, scope.binding, scope.approved_sources)
            # A peer can observe revocation while these metadata reads block.
            return self._scope(record.execution.id)
        except (ConsoleServiceError, ApiProblem):
            self._retire_local_results(record.owner_id, record.execution.workspace_id, record.execution.id,
                                       invalidate=True)
            raise

    def schemoo_sources(self, owner_id: str, execution_id: str, binding: TargetBinding):
        """Carry the exact evidence from an authorized Schemoo read into its consuming turn."""
        scope = self._scope(execution_id)
        if binding.product != "schemoo" or binding.actor_id != owner_id or scope.binding != binding:
            raise ConsoleServiceError(404, "console_execution_not_found", "Console execution was not found")
        if scope.check_sources is not None and not scope.source_entries:
            raise ConsoleServiceError(410, "console_result_replay_required", "Run the query again.")
        operations = (scope.operation, TargetOperation.EXPLAIN) if scope.also_explain else (scope.operation,)
        return (scope.source_entries or {}).items(), operations

    def authorize_managed_result(self, owner_id: str, execution_id: str, connection_access) -> None:
        """Recheck a product's database grant before serving retained data."""
        self._authorize_record(self._owned_record(owner_id, execution_id), connection_access)

    def _check_statement(self, record, access, check_session, index: int) -> None:
        try:
            if check_session is not None:
                check_session()
            self._authorize_record(record, access)
        except (ConsoleServiceError, ApiProblem) as error:
            raise _StatementAccessError(error, index) from error
        # A backend signal sent during a metadata or login wait hits an idle
        # connection. Check both the enclosing turn and the human cancellation.
        check_query_authority()
        with self._active_targets_lock:
            if self._active_targets[record.execution.id].cancelled:
                raise ConsoleCancelledError()

    @contextmanager
    def _execution_session(self, record, access, *, export=False, active=None, check_session=None):
        """Resolve this operation afresh. Retained leases never retain the resolver."""
        scope = self._scope(record.execution.id)

        def check():
            if active is None:
                self._authorize_record(record, access, export=export)
                if check_session is not None:
                    check_session()
            else:
                self._check_statement(record, access, check_session, 0)

        with (
            console_access_errors(),
            access.use_operation(
                record.owner_id, record.target.connection_id, scope.operation,
                expected=scope.binding, check_access=check,
                cancel=active.cancel if active is not None else None,
            ) as use,
            use.adapter.session(record.target.namespace) as session,
        ):
            if use.adapter.database != record.target.database:
                raise TargetChangedError()
            check()
            yield session

    def run(self, owner_id: str, execution_id: str, *, connection_access=None, check_session=None) -> None:
        """Transfer the read lease to the bounded registry before releasing authority."""
        record = read = None
        try:
            record = self._repository.claim(owner_id, execution_id, self._clock())
            if record is None:
                return
            if record.execution.transaction_id is not None:
                raise ConsoleServiceError(409, "console_transaction_required", "Use the original transaction.")
            access = self._connections if connection_access is None else connection_access
            active = _ActiveConsoleExecution()

            def authorize(index: int) -> None:
                self._check_statement(record, access, check_session, index)

            def publish(lease: RetainedRead) -> bool:
                with self._active_targets_lock:
                    active.lease = lease
                    self._activity.setdefault(execution_id, {})["backendObservedAt"] = self._clock()
                accepted = self._repository.publish_dispatch(owner_id, execution_id, self._clock())
                if accepted:
                    self._record_history(record)
                    authorize(0)
                return accepted

            with (
                self._dispatch(execution_id, active),
                self._execution_session(record, access, active=active, check_session=check_session) as session,
            ):
                if not isinstance(session, RetainedSession):
                    raise BackendUnavailableError()
                self._make_read_session_capacity(record.target)
                parameters = self._scope(execution_id).parameters or ((),) * len(record.statements)
                statements = tuple(Statement(sql, args) for sql, args in zip(record.statements, parameters, strict=True))
                with self._operation(execution_id, "preparing", authorize=authorize):
                    read = session.open_read(
                        statements,
                        on_started=publish, page_memory_bytes=self._page_memory_bytes,
                    )
                authorize(0)
                expires_at = self._clock() + self._result_ttl
                completed = self._repository.succeed(owner_id, execution_id, read.results, expires_at, self._clock())
                if completed.execution.status == "cancelled":
                    return
                authorize(0)
                with self._transient_results_lock:
                    if active.cancelled:
                        raise ConsoleCancelledError()
                    self._retain_results(record, completed.execution, read.results, expires_at, read_session=read)
                    read = None
        except Exception as error:
            if record is not None:
                self._retire_local_results(owner_id, record.execution.workspace_id, execution_id)
            self._record_run_failure(owner_id, execution_id, error)
        finally:
            if read is not None:
                read.close()

    def create_transaction(
        self,
        owner_id: str,
        workspace_id: str,
        request: ConsoleTransactionCreate,
        *,
        expected: TargetBinding | None = None,
        check_session=None,
    ) -> ConsoleTransaction:
        """Open one exact-target PostgreSQL transaction and durable ownership receipt."""

        self._validate_settings_revision(owner_id, request.expected_settings_revision)
        workspace, target = self._workspace_target(
            owner_id,
            workspace_id,
            request.expected_workspace_revision,
        )
        binding = check_target(self._connections, owner_id, target, TargetOperation.RAW_SESSION,
                               expected=expected)
        now = self._clock()
        maximum_expires_at = now + self._transaction_maximum_ttl
        expires_at = min(now + self._transaction_idle_ttl, maximum_expires_at)
        with self._active_transactions_lock:
            existing = next((
                (identifier, session)
                for identifier, session in self._active_transactions.items()
                if session.owner_id == owner_id and session.workspace_id == workspace_id
            ), None)
            if existing is not None:
                identifier, session = existing
                record = self._transaction_record(owner_id, workspace_id, identifier)
                if record.transaction.status in {"open", "failed"}:
                    if session.console_id == request.console_id and record.target == target:
                        check_target(self._connections, owner_id, target, TargetOperation.RAW_SESSION,
                                     expected=session.binding)
                        if check_session is not None:
                            check_session()
                        return record.transaction
                    raise ConsoleServiceError(
                        409,
                        "console_transaction_active",
                        "This workspace already has an open Console transaction",
                    )
            transaction: ManagedTransaction | None = None

            def check():
                self._check_workspace(owner_id, workspace_id, target)
                check_target(self._connections, owner_id, target, TargetOperation.RAW_SESSION, expected=binding)
                if check_session is not None:
                    check_session()
                check_query_authority()

            try:
                with (
                    console_access_errors(),
                    self._connections.use_operation(
                        owner_id, target.connection_id, TargetOperation.RAW_SESSION,
                        expected=binding, check_access=check,
                    ) as use,
                    use.adapter.session(target.namespace) as scoped,
                ):
                    if not isinstance(scoped, RawAccess):
                        raise BackendUnavailableError()
                    transaction = scoped.open_transaction()
                    check()
                    record = self._repository.create_transaction(
                        owner_id, workspace_id, request.console_id, workspace.revision,
                        target, now, expires_at, maximum_expires_at,
                    )
                    try:
                        check()
                    except Exception:
                        self._repository.expire_transaction(owner_id, record.transaction.id, self._clock())
                        raise
                    self._active_transactions[record.transaction.id] = _ActiveConsoleTransaction(
                        owner_id=owner_id, workspace_id=workspace_id, console_id=request.console_id,
                        binding=binding, lease=transaction, expires_at=expires_at, lock=threading.RLock(),
                    )
                    transaction = None
                    return record.transaction
            except ConsoleRepositoryError as error:
                raise self._repository_error(error) from error
            except GatewayError as error:
                raise self._gateway_error(error) from error
            finally:
                if transaction is not None:
                    try:
                        transaction.rollback()
                    except GatewayError:
                        transaction.close()

    def get_transaction(
        self,
        owner_id: str,
        workspace_id: str,
        transaction_id: str,
        *,
        check_session=None,
    ) -> ConsoleTransaction:
        record = self._transaction_record(owner_id, workspace_id, transaction_id)
        if check_session is not None:
            check_session()
        return record.transaction

    def reserve_transaction_execution(
        self,
        owner_id: str,
        workspace_id: str,
        transaction_id: str,
        request: ConsoleTransactionExecutionCreate,
        *,
        approved_sources: tuple[ApprovedSource, ...] | None = None,
        check_session=None,
    ) -> ConsoleExecution:
        try:
            session = self._session(owner_id, workspace_id, transaction_id)
            dialect = console_dialect(session.binding.identity.resource.backend)
            script = dialect.validate_transaction(
                request.statements,
                statement_limit=self._statement_limit,
            )
        except ConsoleStatementValidationError as error:
            raise ConsoleServiceError(
                422,
                error.code,
                str(error),
                details=self._statement_error_details(error),
                limit_event=self._statement_limit_event(error),
            ) from error
        if script.terminal_action is not None:
            raise ConsoleServiceError(
                422,
                "console_transaction_command_separate",
                "Run COMMIT or ROLLBACK as its own Console action",
            )
        if not script.statements:
            raise ConsoleServiceError(
                422,
                "console_statement_empty",
                "Enter at least one PostgreSQL statement",
            )
        with session.lock:
            record = self._transaction_record(owner_id, workspace_id, transaction_id)
            if session.rollback_only or record.transaction.status == "failed":
                raise ConsoleServiceError(
                    409,
                    "console_transaction_failed",
                    "An earlier execution failed. Roll back this transaction.",
                )
            if record.transaction.status != "open":
                raise ConsoleServiceError(
                    409,
                    "console_transaction_not_open",
                    "The Console transaction is not open",
                )
            self._authorize_transaction(record, session, check_session)
            if record.transaction.revision != request.expected_revision:
                raise ConsoleServiceError(
                    409,
                    "console_transaction_changed",
                    "The Console transaction changed after the editor loaded",
                    details={"currentRevision": record.transaction.revision},
                )
            now = self._clock()
            expires_at = min(
                now + self._transaction_idle_ttl,
                record.maximum_expires_at,
            )
            if expires_at <= now:
                self._expire_live_transaction(owner_id, transaction_id, session, now)
                raise ConsoleServiceError(
                    409,
                    "console_transaction_expired",
                    "The Console transaction reached its maximum lifetime",
                )
            scope = self._bind_execution(
                dialect, self._connections, owner_id, record.target, TargetOperation.RAW_SESSION,
                script.statements, session.binding, approved_sources,
            )
            if check_session is not None:
                check_session()
            try:
                execution = self._repository.reserve(
                    owner_id,
                    workspace_id,
                    record.transaction.console_id,
                    record.workspace_revision,
                    record.target,
                    script.statements,
                    self.settings(owner_id).row_page_size,
                    now,
                    transaction_id=transaction_id,
                    expected_transaction_revision=request.expected_revision,
                    transaction_expires_at=expires_at,
                )
            except ConsoleRepositoryError as error:
                raise self._repository_error(error) from error
            session.expires_at = expires_at
            self._remember_scope(execution.execution.id, scope)
            return execution.execution

    @contextmanager
    def _transaction_execution(
        self, transaction_id: str, session: _ActiveConsoleTransaction,
    ) -> Iterator[_ActiveConsoleExecution]:
        """Keep dispatch and receipt failures inside the transaction's lock."""
        with session.lock:
            active = _ActiveConsoleExecution()
            try:
                yield active
            except BaseException as error:
                # A commit may already hold a reference to this session. Even
                # if metadata is unavailable it must never see a writable one.
                session.rollback_only = True
                keep_for_rollback = False
                try:
                    if not active.cancelled and not isinstance(
                        error, (_StatementAccessError, ConsoleCancelledError, ConsoleServiceError)
                    ):
                        failed = self._repository.fail_transaction(session.owner_id, transaction_id, self._clock())
                        keep_for_rollback = failed.transaction.status == "failed"
                except Exception:
                    # Admission can fail before the repository wraps the error.
                    LOGGER.warning("Could not record failed Console transaction, rolling back")
                finally:
                    if not keep_for_rollback:
                        self._expire_live_transaction(session.owner_id, transaction_id, session, self._clock())
                raise

    def run_transaction(self, owner_id: str, execution_id: str, *, check_session=None) -> None:
        """Run a reserved execution on its already-open PostgreSQL connection."""

        try:
            record = self._repository.claim(owner_id, execution_id, self._clock())
            if record is None:
                return
            transaction_id = record.execution.transaction_id
            if transaction_id is None or record.execution.workspace_id is None:
                raise RuntimeError("Transaction execution has no transaction receipt")
            session = self._session(
                owner_id,
                record.execution.workspace_id,
                transaction_id,
            )
            with self._transaction_execution(transaction_id, session) as active:
                transaction = self._transaction_record(
                    owner_id,
                    record.execution.workspace_id,
                    transaction_id,
                )
                if session.rollback_only or transaction.transaction.status != "open":
                    raise ConsoleServiceError(
                        409,
                        "console_transaction_not_open",
                        "The Console transaction is not open",
                    )

                def authorize(index: int) -> None:
                    self._check_statement(record, self._connections, check_session, index)

                active.lease = session.lease
                with (
                    self._dispatch(execution_id, active),
                    self._execution_session(
                        record, self._connections, active=active, check_session=check_session
                    ) as scoped,
                ):
                    if not self._repository.publish_dispatch(owner_id, execution_id, self._clock()):
                        raise ConsoleCancelledError()
                    self._record_history(record)
                    with self._operation(execution_id, "executing", authorize=authorize):
                        authorize(0)
                        results = session.lease.execute(
                            tuple(Statement(sql) for sql in record.statements), session=scoped
                        )
                    authorize(0)
                expires_at = self._clock() + self._result_ttl
                completed = self._repository.succeed(
                    owner_id,
                    execution_id,
                    results,
                    expires_at,
                    self._clock(),
                )
                if completed.execution.status == "cancelled":
                    # Cancellation won the receipt race after the last dispatch.
                    # Retire the transaction before another request can commit.
                    self._expire_live_transaction(owner_id, transaction_id, session, self._clock())
                    return
                if self._scope(execution_id).approved_sources is not None:
                    self._authorize_record(record, self._connections)
                self._retain_results(record, completed.execution, results, expires_at)
        except Exception as error:
            self._record_run_failure(owner_id, execution_id, error)

    def commit_transaction(
        self, owner_id: str, workspace_id: str, transaction_id: str,
        request: ConsoleTransactionCommand, *, check_session=None,
    ) -> ConsoleTransaction:
        return self._finish_transaction(
            owner_id, workspace_id, transaction_id, request.expected_revision, "commit", check_session=check_session,
        )

    def rollback_transaction(
        self, owner_id: str, workspace_id: str, transaction_id: str, request: ConsoleTransactionCommand,
    ) -> ConsoleTransaction:
        return self._finish_transaction(owner_id, workspace_id, transaction_id, request.expected_revision, "rollback")

    def close(self) -> None:
        """Roll back every process-bound transaction during application shutdown."""

        with self._active_transactions_lock:
            sessions = list(self._active_transactions.items())
        now = self._clock()
        for transaction_id, session in sessions:
            with session.lock:
                self._expire_live_transaction(session.owner_id, transaction_id, session, now)
        with self._transient_results_lock:
            read_sessions = [
                active.lease for active in self._active_read_sessions.values()
            ]
            self._active_read_sessions.clear()
            self._execution_scopes.clear()
            self._protected_results.clear()
            self._transient_results.clear()
            self._result_cursors.clear()
        for read_session in read_sessions:
            read_session.close()

    def is_shared_report_execution(self, execution_id: str) -> bool:
        try:
            return self._repository.is_shared_report_execution(execution_id)
        except ConsoleRepositoryError as error:
            raise self._repository_error(error) from error

    def _owned_record(self, owner_id: str, execution_id: str) -> ConsoleExecutionRecord:
        try:
            return self._repository.get_receipt(owner_id, execution_id)
        except ConsoleRepositoryError as error:
            raise self._repository_error(error) from error

    def get_owned(self, owner_id: str, execution_id: str) -> ConsoleExecution:
        """Read a receipt for internal callers with their own product authorization."""
        return self._owned_record(owner_id, execution_id).execution

    def read_owned(
        self, owner_id: str, execution_id: str, connections: ConnectionService | ProductConnectionAccess,
    ) -> _ExecutionRead:
        return self._read_record(self._owned_record(owner_id, execution_id), connections)

    def _read_record(
        self, record: ConsoleExecutionRecord, connections: ConnectionService | ProductConnectionAccess,
    ) -> _ExecutionRead:
        # The durable origin outlives both the result lease and this process.
        if record.report_only:
            raise ConsoleServiceError(
                403, "report_result_private",
                "Shared report results are available only through their authorized report stream.",
            )
        scope = self._scope(record.execution.id)
        if hasattr(connections, "for_product"):
            access = connections.for_product(scope.binding.product)
        else:
            # Direct Schemoo tool calls already pass product-scoped access.
            access = connections
        self._authorize_record(record, access)
        return _ExecutionRead(self, record, access, scope.binding)

    def _workspace_record(
        self, owner_id: str, workspace_id: str | None, execution_id: str,
    ) -> ConsoleExecutionRecord:
        record = self._owned_record(owner_id, execution_id)
        if record.execution.workspace_id != workspace_id:
            raise ConsoleServiceError(404, "console_execution_not_found", "Console execution was not found")
        return record

    def get(self, owner_id: str, workspace_id: str | None, execution_id: str, *, sources=None, check_session=None) -> ConsoleExecution:
        record = self._workspace_record(owner_id, workspace_id, execution_id)
        scope = self._authorize_record(record, self._connections)
        if check_session is not None:
            check_session()
        if sources is not None and scope.approved_sources is not None:
            sources.update(scope.approved_sources)
        return record.execution

    def cancel(
        self, owner_id: str, workspace_id: str | None, execution_id: str,
    ) -> ConsoleExecution | ReportCancellation:
        try:
            self._workspace_record(owner_id, workspace_id, execution_id)
            # Workspace-less cleanup can belong to a different product.
            access = self._connections if workspace_id is not None else None
            return self.cancel_owned(owner_id, execution_id, access)
        except Exception:
            # Connection acquisition itself can fail before repository mapping.
            # A late reservation may have only a protection marker. If metadata
            # is down, the original owner can still interrupt its local fetch.
            if workspace_id is None:
                with self._transient_results_lock:
                    if self._protected_results.get(execution_id) == owner_id:
                        self._protected_results.pop(execution_id)
                        active = self._active_read_sessions.get(execution_id)
                    else:
                        active = None
                if active is not None and active.owner_id == owner_id and active.workspace_id is None:
                    self._interrupt_read(active)
            raise

    def cancel_owned(
        self, owner_id: str, execution_id: str,
        connections: ConnectionService | ProductConnectionAccess | None = None,
    ) -> ConsoleExecution | ReportCancellation:
        """Interrupt by exact owner, independently of permission to see the receipt."""
        try:
            record = self._repository.request_cancel(owner_id, execution_id, self._clock())
        except ConsoleRepositoryError as error:
            raise self._repository_error(error) from error
        # The receipt can be terminal just before the result lease is published.
        with self._active_targets_lock:
            active = self._active_targets.get(execution_id)
        if active is not None:
            try:
                active.cancel.cancel()
            except GatewayError:
                pass
        with self._transient_results_lock:
            retained = self._active_read_sessions.get(execution_id)
            self._protected_results.pop(execution_id, None)
        if retained is not None:
            self._interrupt_read(retained)
            self._retire_local_results(owner_id, record.execution.workspace_id, execution_id)
        # A running worker can publish its terminal state while being signalled.
        if record.execution.status == "running":
            record = self._owned_record(owner_id, execution_id)
        # Only the optional receipt read may degrade to an acknowledgement.
        # Ownership, interruption and status lookup failures still propagate.
        if connections is not None and not record.report_only:
            try:
                return self._read_record(record, connections).execution
            except (ConsoleServiceError, ApiProblem, MetadataStorageUnavailableError):
                pass
        return ReportCancellation(id=record.execution.id, status=record.execution.status)

    @staticmethod
    def _interrupt_read(retained: _ActiveConsoleReadSession) -> None:
        retained.lease.cancel()

    @contextmanager
    def _dispatch(self, execution_id, active):
        # A result's retention period must not become a query timeout. Keep the
        # reservation pinned while the gateway owns dispatch and cleanup.
        with self._transient_results_lock:
            scope = self._scope(execution_id)
            self._execution_scopes[execution_id] = (scope, None)
        with self._active_targets_lock:
            self._active_targets[execution_id] = active
        try:
            yield
        finally:
            with self._active_targets_lock:
                self._active_targets.pop(execution_id, None)
            with self._transient_results_lock:
                if execution_id in self._execution_scopes:
                    if self._execution_scopes[execution_id][1] is None:
                        self._execution_scopes[execution_id] = (replace(scope, parameters=()), self._clock() + self._result_ttl)

    @contextmanager
    def _operation(self, execution_id: str, phase: str, statement_index=None, *, authorize=None):
        started = time.monotonic()
        with self._active_targets_lock:
            state = self._activity.setdefault(execution_id, {})
            if phase in {"preparing", "executing"}:
                state["completedStatementIndexes"] = []
            state.update(phase=phase, statementIndex=statement_index, started=started,
                         active=state.get("active", 0) + 1)
        def progress(index, completed):
            # Both PostgreSQL script executors signal each subsequent dispatch
            # here. Keep metadata reads outside the activity registry lock.
            if authorize is not None and not completed and index > 0:
                authorize(index)
            with self._active_targets_lock:
                state["statementIndex"] = index
                # The gateway also checks its own turn before progress(0),
                # after the first statement's admission check has returned.
                if authorize is not None and not completed and self._active_targets[execution_id].cancelled:
                    raise ConsoleCancelledError()
                if completed:
                    indexes = state.setdefault("completedStatementIndexes", [])
                    if index not in indexes:
                        indexes.append(index)
        try:
            with (report_progress(progress) if phase != "exporting" else nullcontext()):
                yield state
        except Exception as error:
            with self._active_targets_lock:
                state["phase"] = "cancelled" if isinstance(error, ConsoleCancelledError) else "failed"
            raise
        finally:
            with self._active_targets_lock:
                state["active"] -= 1
                state["elapsedMs"] = int((time.monotonic() - started) * 1000)
                if state["active"] == 0 and state["phase"] == phase:
                    state["phase"] = "ready"

    def activity(self, owner_id: str, execution_id: str, *, check_session=None) -> dict:
        return self._activity_for(self._owned_record(owner_id, execution_id), check_session=check_session)

    def _activity_for(self, record: ConsoleExecutionRecord, access=None, *, check_session=None) -> dict:
        access = self._connections if access is None else access
        self._authorize_record(record, access)
        receipt = record.execution
        execution_id = receipt.id
        with self._active_targets_lock:
            state = dict(self._activity.get(execution_id, {}))
            execution = self._active_targets.get(execution_id)
        with self._transient_results_lock:
            retained = self._active_read_sessions.get(execution_id)
        active = bool(state.get("active")) or receipt.status == "running"
        result = {
            "executionId": execution_id,
            "phase": state.get("phase", receipt.status),
            "statementIndex": state.get("statementIndex"),
            "completedStatementIndexes": state.get("completedStatementIndexes", receipt.completed_statement_indexes),
            "fetchedRows": state.get("fetchedRows", 0),
            "elapsedMs": int((time.monotonic() - state["started"]) * 1000) if active and "started" in state else state.get("elapsedMs", 0),
            "cancellable": active,
            "transactionStatus": None,
            "databaseState": None, "waitEventType": None, "waitEvent": None,
            "blockerPids": [], "monitoringAvailable": False,
            "monitoringMessage": None, "statementTimeoutMs": None, "lockTimeoutMs": None,
        }
        if receipt.status in {"failed", "cancelled"}:
            result["phase"] = receipt.status
        if receipt.transaction_id and receipt.workspace_id is not None:
            result["transactionStatus"] = self.get_transaction(record.owner_id, receipt.workspace_id, receipt.transaction_id).status
        lease = retained.lease if retained is not None else execution.lease if execution is not None else None
        if active and lease is not None:
            try:
                with self._execution_session(record, access, check_session=check_session) as session:
                    result.update(lease.activity(
                        session=session, started_before=state.get("backendObservedAt", receipt.created_at),
                    ))
            except GatewayError:
                result["monitoringMessage"] = "Database activity is temporarily unavailable; execution continues."
        self._authorize_record(record, access)
        if check_session is not None:
            check_session()
        return result

    def page(self, owner_id, workspace_id, execution_id, result_id, cursor, *,
             page_size=None, connection_access=None, check_session=None) -> ConsoleResultPage:
        record = self._workspace_record(owner_id, workspace_id, execution_id)
        access = self._connections if connection_access is None else connection_access
        return self._page(record, access, result_id, cursor, page_size, check_session=check_session)

    def _page(
        self, record: ConsoleExecutionRecord, access, result_id: str, cursor: str | None, page_size: int | None,
        *, check_session=None,
    ) -> ConsoleResultPage:
        owner_id, execution_id = record.owner_id, record.execution.id
        self._authorize_record(record, access)
        if check_session is not None:
            check_session()
        now = self._clock()
        with self._transient_results_lock:
            self._purge_transient_results(now)
            result = self._transient_results.get(result_id)
            if result is None or result.pending_close or result.owner_id != owner_id or result.execution_id != execution_id:
                raise ConsoleServiceError(410, "console_result_replay_required", "This result is no longer available; run the query again")
            batch_size = result.page_size if page_size is None else page_size
            if type(batch_size) is not int or not 1 <= batch_size <= min(result.page_size, self._row_page_size):
                raise ConsoleServiceError(422, "console_page_size_limit",
                    f"Rows per batch must be between 1 and {min(result.page_size, self._row_page_size)}")
            offset = 0
            if cursor is None and result.read_session is not None and result.first_page_requested:
                raise ConsoleServiceError(410, "console_result_gone",
                    "The first page was already requested. Continue with its next cursor or run the query again.")
            if cursor is None and result.read_session is not None:
                # Claim before releasing the lock: a forward-only read cannot
                # safely be replayed even if the first fetch later fails.
                result.first_page_requested = True
            if cursor is not None:
                value = self._result_cursors.pop(cursor, None)
                if value is None or value[0] != result_id or value[2] <= now:
                    raise ConsoleServiceError(410, "console_result_gone", "This result page cursor has expired or was already used")
                offset = value[1]
            result.active_exports += 1  # A lease also protects in-flight page fetches.
            active = self._active_read_sessions.get(execution_id)
            if execution_id in self._active_read_sessions:
                self._active_read_sessions.move_to_end(execution_id)
        try:
            with self._operation(execution_id, "fetching", result.query.statement_index) as state:
                with active.fetch_lock if active is not None else nullcontext():
                    self._authorize_record(record, access)
                    index = result.query.statement_index
                    if result.read_session is None:
                        rows = result.query.rows[offset:offset + batch_size]
                        buffered = False
                    else:
                        with self._execution_session(record, access, check_session=check_session) as session:
                            rows = result.read_session.page(index, offset, batch_size, session=session)
                            buffered = result.read_session.has_buffered_rows(index, session=session)
                with self._active_targets_lock:
                    state["fetchedRows"] = state.get("fetchedRows", 0) + len(rows)
            self._authorize_record(record, access)
            next_offset = offset + len(rows)
            count = result.query.row_count
            has_more = (len(rows) == batch_size or buffered) if result.read_session is not None and count is None else next_offset < (count if count is not None else len(result.query.rows))
            if not has_more:
                with self._active_targets_lock:
                    indexes = state.setdefault("completedStatementIndexes", [])
                    if result.query.statement_index not in indexes:
                        indexes.append(result.query.statement_index)
            next_cursor = None
            with self._transient_results_lock:
                if has_more and not result.pending_close:
                    next_cursor = f"crc_{secrets.token_hex(16)}"
                    self._result_cursors[next_cursor] = (result_id, next_offset, result.expires_at)
            page = ConsoleResultPage(execution_id=execution_id, result_id=result_id,
                columns=list(result.query.columns), rows=[list(row) for row in rows],
                next_cursor=next_cursor, truncated=result.query.truncated, expires_at=result.expires_at)
            self._authorize_record(record, access)
            if check_session is not None:
                check_session()
            return page
        except GatewayError as error:
            if isinstance(error, (ConsoleCancelledError, ConsoleQueryError, ConsoleLimitError)):
                with self._transient_results_lock:
                    for item in self._transient_results.values():
                        if item.execution_id == execution_id:
                            item.pending_close = True
            raise self._gateway_error(error) from error
        finally:
            with self._transient_results_lock:
                result.active_exports -= 1
                self._purge_transient_results(self._clock())

    def close_result(self, owner_id, workspace_id, execution_id, result_id) -> None:
        try:
            self._repository.close_result(
                owner_id, workspace_id, execution_id, result_id, self._clock()
            )
        except ConsoleRepositoryError as error:
            raise self._repository_error(error) from error
        finally:
            # A failed metadata write cannot keep a request-owned cursor alive.
            # The local lease is independently bound to the full caller identity.
            self._retire_local_results(owner_id, workspace_id, execution_id, (result_id,))

    def retire_read_target(self, owner_id: str, execution_id: str) -> None:
        """Discard a joined product read when its durable receipt is unavailable."""
        self._retire_local_results(owner_id, None, execution_id)

    def _retire_local_results(self, owner_id, workspace_id, execution_id, result_ids=None, *, invalidate=False):
        with self._transient_results_lock:
            retired = {
                key for key, item in self._transient_results.items()
                if item.owner_id == owner_id and item.workspace_id == workspace_id
                and item.execution_id == execution_id and (result_ids is None or key in result_ids)
            }
            if not retired and result_ids is not None:
                return
            if invalidate:
                # A receipt poll can observe revocation before the first result
                # exists. Fence dispatch, publication and any leased exports.
                entry = self._execution_scopes.get(execution_id)
                if entry is not None and entry[0].binding.actor_id == owner_id:
                    del self._execution_scopes[execution_id]
            for key in retired:
                current = self._transient_results[key]
                if current.active_exports:
                    current.pending_close = True
                else:
                    del self._transient_results[key]
            self._result_cursors = {
                token: value for token, value in self._result_cursors.items()
                if value[0] not in retired
            }
            if any(item.execution_id == execution_id for item in self._transient_results.values()):
                return
            if workspace_id is None and self._protected_results.get(execution_id) == owner_id:
                del self._protected_results[execution_id]
            active = self._active_read_sessions.get(execution_id)
            if active is not None and active.owner_id == owner_id and active.workspace_id == workspace_id:
                self._active_read_sessions.pop(execution_id).lease.close()

    def export_csv(
        self,
        owner_id: str,
        workspace_id: str | None,
        execution_id: str,
        result_id: str,
        *,
        connection_access=None,
    ) -> _ConsoleCsvExport:
        """Stream a transient result without buffering it in metadata or a file."""

        record = self._workspace_record(owner_id, workspace_id, execution_id)
        access = self._connections if connection_access is None else connection_access
        return self._export_csv(record, result_id, access)

    def _export_csv(
        self, record: ConsoleExecutionRecord, result_id: str, access: ProductConnectionAccess,
    ) -> _ConsoleCsvExport:
        owner_id = record.owner_id
        execution_id = record.execution.id
        workspace_id = record.execution.workspace_id
        self._authorize_record(record, access, export=True)
        now = self._clock()
        with self._transient_results_lock:
            self._purge_transient_results(now)
            result = self._transient_results.get(result_id)
            if (
                result is None
                or result.pending_close
                or result.owner_id != owner_id
                or result.workspace_id != workspace_id
                or result.execution_id != execution_id
            ):
                raise ConsoleServiceError(
                    410,
                    "console_result_replay_required",
                    "This result is no longer available; run the query again before exporting",
                )
            # Only a forward-only export owns a single cursor. Reserve before
            # sending CSV headers, independently of the UI pagination cursor.
            if result.read_session is not None and result.query.row_count is None:
                if result.streaming_export_claimed:
                    raise ConsoleServiceError(409, "console_export_already_started",
                        "This CSV export has already started. Run the query again to start another export.")
                result.streaming_export_claimed = True
            result.active_exports += 1
            active = self._active_read_sessions.get(execution_id)

        fetch_started = False

        def stream() -> Iterator[bytes]:
            nonlocal fetch_started
            with self._operation(execution_id, "exporting", result.query.statement_index) as state:
                offset = 0
                try:
                    # Streaming can outlive the receipt or its grant. Keep these
                    # live checks separate from the request's initial admission.
                    self._authorize_record(record, access, export=True)
                    buffer = io.StringIO(newline="")
                    writer = csv.writer(buffer)
                    writer.writerow([column.name for column in result.query.columns])
                    yield buffer.getvalue().encode("utf-8")
                    row_count = result.query.row_count
                    while row_count is None or offset < row_count:
                        if result.read_session is None:
                            self._authorize_record(record, access, export=True)
                            rows = result.query.rows[
                                offset : offset + result.page_size
                            ]
                        else:
                            assert active is not None
                            with export.fetching(active.fetch_lock) as accepted:
                                if not accepted:
                                    return
                                with self._execution_session(record, access, export=True) as session:
                                    fetch_started = True
                                    rows = result.read_session.export_page(
                                        result.query.statement_index, offset, result.page_size, session=session
                                    )
                            with self._active_targets_lock:
                                state["fetchedRows"] = state.get("fetchedRows", 0) + len(rows)
                        if not rows:
                            break
                        # A grant may be revoked while PostgreSQL fetches a batch.
                        buffer = io.StringIO(newline="")
                        writer = csv.writer(buffer)
                        writer.writerows(rows)
                        self._authorize_record(record, access, export=True)
                        yield buffer.getvalue().encode("utf-8")
                        offset += len(rows)
                    with self._active_targets_lock:
                        indexes = state.setdefault("completedStatementIndexes", [])
                        if result.query.statement_index not in indexes:
                            indexes.append(result.query.statement_index)
                except (ConsoleCancelledError, ConsoleQueryError, ConsoleLimitError):
                    with self._transient_results_lock:
                        for item in self._transient_results.values():
                            if item.execution_id == execution_id:
                                item.pending_close = True
                    raise

        def release():
            with self._transient_results_lock:
                if not fetch_started:
                    result.streaming_export_claimed = False
                result.active_exports -= 1
                self._purge_transient_results(self._clock())

        def cancel():
            if active is not None:
                self._interrupt_read(active)

        export = _ConsoleCsvExport(stream(), release, cancel)
        return export

    def _record_history(self, record: ConsoleExecutionRecord) -> None:
        if self._query_history_limit == 0 or record.execution.workspace_id is None:
            return
        if self._scope(record.execution.id).approved_sources is not None:
            # Plain SQL history cannot enforce the assistant's contributing grants.
            return
        try:
            self._repository.record_history(
                record.owner_id,
                record.execution.workspace_id,
                record.statements,
                self._clock(),
                self._query_history_limit,
            )
        except ConsoleRepositoryError:
            # History is convenience state and must never prevent PostgreSQL
            # execution after the authoritative target accepted the request.
            return

    def _retain_results(
        self,
        record: ConsoleExecutionRecord,
        execution: ConsoleExecution,
        results: tuple[QueryResult, ...],
        expires_at: datetime,
        *,
        read_session: RetainedRead | None = None,
    ) -> None:
        summaries = {item.statement_index: item for item in execution.results}
        with self._transient_results_lock:
            self._execution_scopes[execution.id] = (replace(self._scope(execution.id), parameters=()), expires_at)
            self._purge_transient_results(self._clock())
            if not summaries:
                self._protected_results.pop(execution.id, None)
            for query in results:
                summary = summaries.get(query.statement_index)
                if summary is None:
                    continue
                self._transient_results[summary.id] = _TransientConsoleResult(
                    owner_id=record.owner_id,
                    workspace_id=execution.workspace_id,
                    execution_id=execution.id,
                    result_id=summary.id,
                    query=query,
                    page_size=record.page_size,
                    expires_at=expires_at,
                    read_session=read_session,
                )
            if read_session is not None:
                self._active_read_sessions[execution.id] = _ActiveConsoleReadSession(
                    owner_id=record.owner_id,
                    workspace_id=execution.workspace_id,
                    connection_id=record.target.connection_id,
                    connection_revision=record.target.connection_revision,
                    lease=read_session,
                )
                self._active_read_sessions.move_to_end(execution.id)
                while len(self._active_read_sessions) > self._maximum_live_read_sessions:
                    candidate = next(((key, value) for key, value in self._active_read_sessions.items()
                        if key != execution.id and self._read_session_evictable(key)), None)
                    if candidate is None:
                        # Concurrent admissions may fill capacity after the preflight.
                        # Release this newly admitted result, never an existing lease.
                        self._active_read_sessions.pop(execution.id)
                        self._protected_results.pop(execution.id, None)
                        for key in [key for key, value in self._transient_results.items() if value.execution_id == execution.id]:
                            self._transient_results.pop(key)
                        raise ConnectionCapacityError("console.results.maximum_live_read_sessions",
                            self._maximum_live_read_sessions, len(self._active_read_sessions) + 1)
                    evicted_execution, evicted = candidate
                    self._active_read_sessions.pop(evicted_execution)
                    self._evict_read_session(evicted_execution, evicted)

    def _purge_transient_results(self, now: datetime) -> None:
        self._execution_scopes = {
            key: entry for key, entry in self._execution_scopes.items() if entry[1] is None or entry[1] > now
        }
        self._protected_results = {
            key: owner for key, owner in self._protected_results.items() if key in self._execution_scopes
        }
        with self._active_targets_lock:
            for key, value in list(self._activity.items()):
                if not value.get("active") and time.monotonic() - value.get("started", 0) > self._result_ttl.total_seconds():
                    self._activity.pop(key, None)
        expired = {
            result_id for result_id, result in self._transient_results.items()
            if (result.expires_at <= now or result.pending_close) and result.active_exports == 0
        }
        released_executions = {self._transient_results[result_id].execution_id for result_id in expired}
        for result_id in expired:
            self._transient_results.pop(result_id, None)
        remaining_executions = {result.execution_id for result in self._transient_results.values()}
        for execution_id in released_executions - remaining_executions:
            self._protected_results.pop(execution_id, None)
        self._result_cursors = {
            token: value for token, value in self._result_cursors.items()
            if value[0] not in expired and value[2] > now
        }
        self._close_unreferenced_read_sessions()

    def _close_unreferenced_read_sessions(self) -> None:
        referenced = {
            result.execution_id for result in self._transient_results.values()
            if result.read_session is not None
        }
        for execution_id in list(self._active_read_sessions):
            if execution_id in referenced:
                continue
            self._active_read_sessions.pop(execution_id).lease.close()
            self._protected_results.pop(execution_id, None)

    def _reclaim_expired_transaction(self, connection_id, connection_revision, global_capacity=False):
        """At capacity, retire an expired transaction before evicting a live read."""
        now = self._clock()
        with self._active_transactions_lock:
            candidates = tuple(self._active_transactions.items())
        for identifier, session in candidates:
            identity = session.binding.identity
            if not global_capacity and (identity.profile_id, identity.revision) != (connection_id, connection_revision):
                continue
            if self._expire_if_idle(identifier, session, now):
                return True
        return False

    def _expire_if_idle(self, identifier: str, session: _ActiveConsoleTransaction, now: datetime) -> bool:
        # A command can hold this lock through COMMIT or extend the deadline
        # during reservation. Neither may race a stale receipt poll or eviction.
        if not session.lock.acquire(blocking=False):
            return False
        try:
            with self._active_transactions_lock:
                if self._active_transactions.get(identifier) is not session or session.expires_at > now:
                    return False
            self._expire_live_transaction(session.owner_id, identifier, session, now)
            return True
        finally:
            session.lock.release()

    def _reclaim_read_session(self, connection_id, connection_revision, global_capacity=False):
        """Release one inactive read cursor for shared retained-session admission."""
        with self._transient_results_lock:
            self._purge_transient_results(self._clock())
            candidate = next(((execution_id, active)
                for execution_id, active in self._active_read_sessions.items()
                if (global_capacity or (active.connection_id == connection_id
                    and active.connection_revision == connection_revision))
                and self._read_session_evictable(execution_id)), None)
            if candidate is None:
                return False
            execution_id, active = candidate
            self._active_read_sessions.pop(execution_id)
            self._evict_read_session(execution_id, active,
                limit_name="postgres.connections.maximum_total" if global_capacity else "postgres.connections.maximum_per_identity")
            return True

    def _read_session_evictable(self, execution_id):
        return execution_id not in self._protected_results and not any(
            result.execution_id == execution_id and result.active_exports > 0
            for result in self._transient_results.values())

    def _make_read_session_capacity(self, target: ConsoleTarget) -> None:
        """Admit new reads without discarding protected dashboard cursors."""
        with self._transient_results_lock:
            self._purge_transient_results(self._clock())
            for global_capacity, limit, limit_name in (
                (False, self._maximum_live_read_sessions_per_identity, "console.results.maximum_live_read_sessions_per_identity"),
                (True, self._maximum_live_read_sessions, "console.results.maximum_live_read_sessions"),
            ):
                matching = [(key, value) for key, value in self._active_read_sessions.items()
                    if global_capacity or (value.connection_id == target.connection_id
                    and value.connection_revision == target.connection_revision)]
                while len(matching) >= limit:
                    candidate = next((value for value in matching if self._read_session_evictable(value[0])), None)
                    if candidate is None:
                        raise ConnectionCapacityError(limit_name, limit, len(matching) + 1)
                    execution_id, active = candidate
                    self._active_read_sessions.pop(execution_id)
                    self._evict_read_session(execution_id, active, limit_name=limit_name, limit=limit)
                    matching = [value for value in matching if value[0] != execution_id]

    def _evict_read_session(
        self,
        execution_id: str,
        active: _ActiveConsoleReadSession,
        *,
        limit_name: str = "console.results.maximum_live_read_sessions",
        limit: int | None = None,
    ) -> None:
        active.lease.close()
        result_ids = {
            result_id for result_id, transient in self._transient_results.items()
            if transient.execution_id == execution_id
        }
        for result_id in result_ids:
            self._transient_results.pop(result_id, None)
        self._result_cursors = {
            token: value for token, value in self._result_cursors.items()
            if value[0] not in result_ids
        }
        self._record_limit_event(
            LimitEventNotice(
                resource="console_live_read_sessions",
                limit_name=limit_name,
                configured_limit=limit or self._maximum_live_read_sessions,
                observed_value=(limit or self._maximum_live_read_sessions) + 1,
                outcome="evicted",
            ),
            error_code="console_read_session_evicted",
            owner_id=active.owner_id,
            workspace_id=active.workspace_id,
        )

    @staticmethod
    def _statement_error_details(error: ConsoleStatementValidationError) -> dict[str, object]:
        details: dict[str, object] = {"statementIndex": error.statement_index}
        if error.limit is not None:
            details.update({
                "resource": "console_statements",
                "limitName": "console.maximum_statements_per_run",
                "limit": error.limit,
                "observed": error.observed,
            })
        return details

    @staticmethod
    def _statement_limit_event(error: ConsoleStatementValidationError) -> LimitEventNotice | None:
        if error.limit is None:
            return None
        return LimitEventNotice(
            resource="console_statements",
            limit_name="console.maximum_statements_per_run",
            configured_limit=error.limit,
            observed_value=error.observed,
        )

    def _record_limit_event(
        self,
        notice: LimitEventNotice,
        *,
        error_code: str,
        owner_id: str,
        workspace_id: str | None,
    ) -> None:
        if self._limit_events is None:
            return
        try:
            self._limit_events.record(
                new_limit_event(
                    notice,
                    error_code=error_code,
                    owner_id=owner_id,
                    workspace_id=workspace_id,
                )
            )
        except Exception:
            # Resource cleanup must succeed even if observability is unavailable.
            LOGGER.exception(
                "Could not record Console limit event",
                extra={"workspace_id": workspace_id, "error_code": error_code},
            )

    def _finish_transaction(
        self, owner_id: str, workspace_id: str, transaction_id: str, expected_revision: int,
        action: str, *, check_session=None,
    ) -> ConsoleTransaction:
        session = self._session(owner_id, workspace_id, transaction_id)
        if not session.lock.acquire(blocking=False):
            raise ConsoleServiceError(409, "console_transaction_active",
                                      "A transaction command is still running. Refresh its status before continuing.")
        try:
            record = self._transaction_record(owner_id, workspace_id, transaction_id)
            if record.transaction.revision != expected_revision:
                raise ConsoleServiceError(
                    409,
                    "console_transaction_changed",
                    "The Console transaction changed after the confirmation opened",
                    details={"currentRevision": record.transaction.revision},
                )
            if record.commit_pending:
                raise ConsoleServiceError(409, "console_transaction_active", "Commit is already in progress.")
            if record.transaction.status not in {"open", "failed"}:
                return record.transaction
            if action == "commit" and (session.rollback_only or record.transaction.status == "failed"):
                raise ConsoleServiceError(
                    409,
                    "console_transaction_failed",
                    "This transaction is aborted and can only be rolled back",
                )
            terminal_status = "committed" if action == "commit" else "rolled_back"
            try:
                if action == "commit":
                    def check():
                        self._authorize_transaction(record, session, check_session)
                        check_query_authority()
                        if session.expires_at <= self._clock():
                            raise ConsoleServiceError(409, "console_transaction_expired", "The transaction expired.")

                    check()
                    with (
                        console_access_errors(),
                        self._connections.use_operation(
                            owner_id, record.target.connection_id, TargetOperation.RAW_SESSION,
                            expected=session.binding, check_access=check,
                        ) as use,
                        use.adapter.session(record.target.namespace) as scoped,
                    ):
                        # Keep the active workspace claim until COMMIT is recorded.
                        # Saving the checkpoint can block, so recheck before dispatch.
                        claim = owner_id, workspace_id, transaction_id, expected_revision
                        self._repository.set_commit_pending(*claim, True)
                        try:
                            check()
                            session.lease.commit(session=scoped)
                        except ConsoleCancelledError:
                            self._repository.set_commit_pending(*claim, False)
                            raise
                else:
                    session.lease.rollback()
            except ConsoleCancelledError as error:
                # The shared gateway fences a stopped AI before COMMIT is
                # dispatched. Keep the still-open transaction available for
                # the user's explicit commit/rollback instead of orphaning it.
                raise self._gateway_error(error) from error
            except CommitUncertainError:
                terminal_status = "uncertain"
            except Exception as error:
                self._expire_live_transaction(owner_id, transaction_id, session, self._clock())
                if isinstance(error, ConsoleRepositoryError):
                    raise self._repository_error(error) from error
                if isinstance(error, GatewayError):
                    raise self._gateway_error(error) from error
                raise
            # Keep ownership visible to expiry checks until the receipt is durable.
            try:
                finished = self._repository.finish_transaction(
                    owner_id, workspace_id, transaction_id, expected_revision, terminal_status, self._clock(),
                )
            except (ConsoleRepositoryError, MetadataStorageUnavailableError) as error:
                if terminal_status != "uncertain":
                    raise ConsoleServiceError(
                        503, "console_transaction_receipt_unavailable",
                        f"PostgreSQL {terminal_status.replace('_', ' ')}, but its receipt could not be saved",
                        details={"outcome": terminal_status},
                    ) from error
                finished = record
            finally:
                self._drop_session(transaction_id)
            if terminal_status == "uncertain":
                raise ConsoleServiceError(
                    502, "console_transaction_commit_uncertain",
                    "The connection ended before PostgreSQL confirmed the commit outcome",
                    details={"transactionRevision": finished.transaction.revision},
                )
            return finished.transaction
        finally:
            session.lock.release()

    def _session(
        self,
        owner_id: str,
        workspace_id: str,
        transaction_id: str,
    ) -> _ActiveConsoleTransaction:
        record = self._transaction_record(owner_id, workspace_id, transaction_id)
        with self._active_transactions_lock:
            session = self._active_transactions.get(transaction_id)
        if session is None or session.owner_id != owner_id or session.workspace_id != workspace_id:
            if record.transaction.status not in {"open", "failed"}:
                raise ConsoleServiceError(409, "console_transaction_not_open", "This transaction has already ended.")
            try:
                self._repository.expire_transaction(owner_id, transaction_id, self._clock())
            except ConsoleRepositoryError:
                pass
            raise ConsoleServiceError(409, "console_transaction_interrupted",
                                      "The transaction session ended. Check its outcome before continuing.")
        return session

    def _authorize_transaction(self, record, session: _ActiveConsoleTransaction, check_session=None) -> None:
        """Only the session lock holder may retire a revoked transaction."""
        try:
            if check_session is not None:
                check_session()
            self._check_workspace(session.owner_id, session.workspace_id, record.target)
            check_target(self._connections, session.owner_id, record.target, TargetOperation.RAW_SESSION,
                         expected=session.binding)
        except (ConsoleServiceError, ApiProblem):
            self._expire_live_transaction(session.owner_id, record.transaction.id, session, self._clock())
            raise

    def _transaction_record(
        self,
        owner_id: str,
        workspace_id: str,
        transaction_id: str,
    ):
        try:
            record = self._repository.get_transaction(owner_id, transaction_id)
        except ConsoleNotFoundError as error:
            raise ConsoleServiceError(
                404,
                "console_transaction_not_found",
                "Console transaction was not found",
            ) from error
        except ConsoleRepositoryError as error:
            raise self._repository_error(error) from error
        if record.transaction.workspace_id != workspace_id:
            raise ConsoleServiceError(
                404,
                "console_transaction_not_found",
                "Console transaction was not found",
            )
        now = self._clock()
        if (record.transaction.status in {"open", "failed"}
                and (record.commit_pending or min(record.transaction.expires_at, record.maximum_expires_at) <= now)):
            with self._active_transactions_lock:
                session = self._active_transactions.get(transaction_id)
            try:
                if session is None:
                    return self._repository.expire_transaction(owner_id, transaction_id, now)
                if not record.commit_pending and self._expire_if_idle(transaction_id, session, now):
                    return self._repository.get_transaction(owner_id, transaction_id)
            except ConsoleRepositoryError as error:
                raise self._repository_error(error) from error
        return record

    def _expire_live_transaction(
        self,
        owner_id: str,
        transaction_id: str,
        session: _ActiveConsoleTransaction,
        now: datetime,
    ) -> None:
        with self._active_transactions_lock:
            if self._active_transactions.get(transaction_id) is not session:
                return
        session.rollback_only = True
        try:
            rolled_back = False
            try:
                session.lease.rollback()
                rolled_back = True
            except GatewayError:
                session.lease.close()
            try:
                self._repository.expire_transaction(owner_id, transaction_id, now, rolled_back=rolled_back)
            except Exception:
                LOGGER.warning("Could not record expiry of a retired Console transaction")
        finally:
            self._drop_session(transaction_id)

    def _drop_session(self, transaction_id: str) -> None:
        with self._active_transactions_lock:
            self._active_transactions.pop(transaction_id, None)

    def _check_workspace(self, owner_id: str, workspace_id: str, target: ConsoleTarget) -> None:
        current = self._workspace(owner_id, workspace_id)
        if (current.connection_id != target.connection_id or current.database != target.database
                or current.namespace != target.namespace
                or (current.connection_owner_id or owner_id) != (target.connection_owner_id or owner_id)):
            raise ConsoleServiceError(409, "console_target_changed", "The workspace target changed")

    def _workspace_target(
        self,
        owner_id: str,
        workspace_id: str,
        expected_revision: int,
    ):
        workspace = self._workspace(owner_id, workspace_id)
        if workspace.revision != expected_revision:
            raise ConsoleServiceError(
                409,
                "console_workspace_changed",
                "Workspace changed after the Console loaded",
                details={"currentRevision": workspace.revision},
            )
        if (
            workspace.connection_id is None
            or workspace.database is None
            or workspace.namespace is None
        ):
            raise ConsoleServiceError(
                409,
                "console_target_required",
                "SQL requires a workspace connected to PostgreSQL",
            )
        with console_access_errors(missing_status=409):
            profile = self._connections.get(owner_id, workspace.connection_id)
        if profile.database != workspace.database:
            raise ConsoleServiceError(
                409,
                "console_database_changed",
                "The workspace database no longer matches its connection",
            )
        if (getattr(profile, "owner_id", None) or owner_id) != (getattr(workspace, "connection_owner_id", None) or owner_id):
            raise ConsoleServiceError(409, "console_target_changed", "The workspace PostgreSQL identity changed")
        return workspace, ConsoleTarget(
            connection_id=profile.id,
            connection_revision=profile.revision,
            database=workspace.database,
            namespace=workspace.namespace,
            connection_owner_id=getattr(workspace, "connection_owner_id", None) if getattr(workspace, "connection_owner_id", None) != owner_id else None,
        )

    def _validate_settings_revision(self, owner_id: str, revision: int) -> ConsoleSettings:
        preferences = self.settings(owner_id)
        if revision != preferences.revision:
            raise ConsoleServiceError(
                409,
                "console_settings_changed",
                "Console settings changed after the editor loaded",
                details={"currentRevision": preferences.revision},
            )
        return preferences

    @staticmethod
    def _gateway_error(error: GatewayError) -> ConsoleServiceError:
        if isinstance(error, ConsoleLimitError) and error.limit is not None:
            return ConsoleServiceError(
                422,
                error.code,
                str(error),
                details={
                    "resource": error.resource,
                    "limitName": error.limit_name,
                    "limit": error.limit,
                    "observed": error.observed,
                    "statementIndex": error.statement_index,
                },
                limit_event=LimitEventNotice(
                    resource=error.resource,
                    limit_name=error.limit_name,
                    configured_limit=error.limit,
                    observed_value=error.observed,
                ),
            )
        if isinstance(error, ConnectionCapacityError):
            return ConsoleServiceError(
                503,
                error.code,
                str(error),
                retryable=True,
                details={
                    "resource": "postgres_connections",
                    "limitName": error.limit_name,
                    "limit": error.limit,
                    "observed": error.observed,
                },
                limit_event=LimitEventNotice(
                    resource="postgres_connections",
                    limit_name=error.limit_name,
                    configured_limit=error.limit,
                    observed_value=error.observed,
                ),
            )
        if isinstance(error, ConsoleQueryError):
            return ConsoleServiceError(502, error.code, str(error), details={
                "sqlstate": error.sqlstate, "statementIndex": error.statement_index,
                "timeoutReason": "statement_timeout" if "statement timeout" in str(error).lower() else "lock_timeout" if "lock timeout" in str(error).lower() else None,
            })
        return ConsoleServiceError(502, error.code, str(error))

    def _workspace(self, owner_id: str, workspace_id: str) -> WorkspaceTarget:
        try:
            return self._workspaces.get_target(owner_id, workspace_id)
        except WorkspaceNotFoundError as error:
            raise ConsoleServiceError(404, "workspace_not_found", str(error)) from error

    def _record_run_failure(self, owner_id: str, execution_id: str, error: Exception) -> None:
        with self._transient_results_lock:
            if self._protected_results.get(execution_id) == owner_id:
                del self._protected_results[execution_id]
        try:
            current = self._repository.get(owner_id, execution_id)
            cancelled = current.cancel_requested or isinstance(
                error, ConsoleCancelledError
            )
            if isinstance(error, (ConsoleQueryError, ConsoleLimitError)):
                statement_index = error.statement_index
                code = error.code
                message = str(error)
                if isinstance(error, ConsoleLimitError) and error.limit is not None:
                    self._record_limit_event(
                        LimitEventNotice(
                            resource=error.resource,
                            limit_name=error.limit_name,
                            configured_limit=error.limit,
                            observed_value=error.observed,
                        ),
                        error_code=error.code,
                        owner_id=owner_id,
                        workspace_id=current.execution.workspace_id,
                    )
            elif isinstance(error, ConnectionNotFoundError):
                statement_index = None
                code = "console_connection_revoked"
                message = "Access to the PostgreSQL connection was revoked"
            elif isinstance(error, (GatewayError, ConsoleServiceError, ApiProblem)):
                statement_index = None
                code = error.code
                message = str(error)
                if isinstance(error, ConnectionCapacityError):
                    self._record_limit_event(
                        LimitEventNotice(
                            resource="postgres_connections",
                            limit_name=error.limit_name,
                            configured_limit=error.limit,
                            observed_value=error.observed,
                        ),
                        error_code=error.code,
                        owner_id=owner_id,
                        workspace_id=current.execution.workspace_id,
                    )
            else:
                statement_index = None
                code = "console_execution_failed"
                message = "Console execution failed before producing a result"
            self._repository.fail(
                owner_id,
                execution_id,
                code="postgres_console_cancelled" if cancelled else code,
                message="Console execution was cancelled" if cancelled else message,
                statement_index=statement_index,
                cancelled=cancelled,
                now=self._clock(),
            )
        except ConsoleRepositoryError:
            return

    @staticmethod
    def _repository_error(error: ConsoleRepositoryError) -> ConsoleServiceError:
        if isinstance(error, ConsoleNotFoundError):
            return ConsoleServiceError(404, "console_execution_not_found", "Console execution was not found")
        if isinstance(error, ConsoleResultGoneError):
            return ConsoleServiceError(410, "console_result_gone", "Console result was closed, expired, or already advanced")
        if isinstance(error, ConsoleConflictError):
            return ConsoleServiceError(409, error.code, str(error))
        if isinstance(error, ConsoleStorageUnavailableError):
            return ConsoleServiceError(503, "console_storage_unavailable", str(error), retryable=True)
        return ConsoleServiceError(500, "console_repository_error", "Console metadata operation failed")
