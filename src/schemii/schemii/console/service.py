"""Product authority, receipts and bounded leases for console executions."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import logging
import threading
from contextlib import ExitStack, contextmanager, nullcontext
import time
from typing import Callable, Iterator

from schemii.common.api.errors import ApiProblem
from schemii.common.auth.sessions import SessionEndedError
from schemii.common.backends import BackendUnavailableError
from schemii.common.connections.models import is_file_id, is_working_id
from schemii.common.connections.operations import TargetBinding, TargetChangedError, TargetOperation, TargetPermissions
from schemii.common.connections.policy import ConnectionTargetForbiddenError
from schemii.common.connections.service import ConnectionService, ProductConnectionAccess
from schemii.common.connections.store import ConnectionNotFoundError
from schemii.common.errors import MetadataStorageUnavailableError
from schemii.common.query_executions.errors import ConsoleServiceError
from schemii.common.query_executions.activity import report_progress
from schemii.common.query_executions.cancellation import WorkerSession, check_query_authority
from schemii.schemii.console.csv_export import ConsoleCsvExport, csv_batch
from schemii.schemii.ai.source_decision import ApprovedSource, check_retained_sources
from schemii.common.metadata.limit_events import (
    LimitEventNotice,
    LimitEventRecorder,
    new_limit_event,
)
from schemii.common.backends.adapter import ConsoleDialect, ManagedTransaction, RawAccess, RetainedRead, RetainedSession
from schemii.common.backends.budgets import ReadCancellation
from schemii.common.backends.errors import (
    ConsoleCancelledError,
    ConsoleLimitError,
    ConsoleQueryError,
    CommitUncertainError,
    ConnectionCapacityError,
    GatewayError,
)
from schemii.common.backends.files import SnapshotError, SnapshotReadError, WorkingError, csv_header
from schemii.common.backends.registry import BackendRegistry, console_dialect, dialect as read_dialect
from schemii.common.connections.file_http import snapshot_problem, working_problem
from schemii.common.backends.results import Statement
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

from schemii.common.query_executions.watcher import ControlWatcher, Handle, Intent, Observation
from .control_store import ManagedControls
from .retained import ExecutionScope, RetainedResults, SessionLimits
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
    except SessionEndedError as error:
        raise ConsoleServiceError(403, "console_session_revoked", "Your sign-in session ended. Sign in again.") from error
    except TargetChangedError as error:
        raise ConsoleServiceError(409, "console_target_changed", "The database target changed") from error
    except ConnectionNotFoundError as error:
        if missing_status is not None:
            raise ConsoleServiceError(
                missing_status, "console_connection_missing", "The database connection was not found"
            ) from error
        raise ConsoleServiceError(
            403, "console_connection_revoked", "Access to the database connection was revoked"
        ) from error
    except ConnectionTargetForbiddenError as error:
        raise ConsoleServiceError(403, error.code, str(error)) from error
    except BackendUnavailableError as error:
        raise ConsoleServiceError(503, error.code, str(error)) from error
    except (SnapshotReadError, SnapshotError, WorkingError) as error:
        problem = working_problem(error) if isinstance(error, WorkingError) else snapshot_problem(error)
        raise ConsoleServiceError(problem.status_code, problem.code, str(problem), retryable=problem.retryable) from None


def _operation_options(access, target: ConsoleTarget, also: tuple[TargetOperation, ...],
                       check_session, permissions: TargetPermissions | None = None) -> dict:
    """Request evidence goes directly to the resolver. Never attach it to a lease."""
    options: dict = {"also": also} if also else {}
    if permissions is not None:
        options["expected_permissions"] = permissions
    if (is_working_id(target.connection_id) and access.product == "schemii"
            and isinstance(check_session, WorkerSession)):
        options["write_session"] = check_session.write_session
    return options


def _check_identity(binding: TargetBinding, owner_id: str, target: ConsoleTarget) -> None:
    identity = binding.identity
    if (binding.actor_id != owner_id or identity.profile_id != target.connection_id
            or identity.revision != target.connection_revision
            or identity.owner_id != (target.connection_owner_id or owner_id)):
        raise TargetChangedError()


def check_target(access, owner_id: str, target: ConsoleTarget, operation: TargetOperation,
                 *, expected: TargetBinding | None = None, **options) -> TargetBinding:
    """Keep the existing workspace/receipt owner and revision checks as well as the operation."""
    with console_access_errors():
        binding = access.check_operation(owner_id, target.connection_id, operation, expected=expected, **options)
        _check_identity(binding, owner_id, target)
        return binding


class _StatementAccessError(ConsoleQueryError):
    """Carry an access denial through the gateway's statement cleanup path."""

    def __init__(self, error: ConsoleServiceError | ApiProblem, index: int):
        super().__init__(str(error), statement_index=index)
        self.code = error.code


@dataclass(slots=True)
class _ActiveConsoleExecution:
    cancel: ReadCancellation = field(default_factory=ReadCancellation)
    control: Handle | None = None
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


@dataclass(frozen=True, slots=True)
class _ExecutionRead:
    """One authorized common-route read, never cached across requests."""

    _service: ConsoleService
    _record: ConsoleExecutionRecord
    _access: ProductConnectionAccess
    binding: TargetBinding
    check_session: Callable[[], None] | None = field(default=None, repr=False)

    @property
    def execution(self) -> ConsoleExecution:
        return self._record.execution

    def activity(self) -> dict:
        return self._service._activity_for(self._record, self._access, check_session=self.check_session)

    def page(self, result_id: str, cursor: str | None, *, page_size: int | None) -> ConsoleResultPage:
        return self._service._page(self._record, self._access, result_id, cursor, page_size, check_session=self.check_session)

    def export_csv(self, result_id: str) -> ConsoleCsvExport:
        return self._service._export_csv(self._record, result_id, self._access, check_session=self.check_session)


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
        self._query_history_limit = query_history_limit
        self._statement_limit = statement_limit
        self._transaction_idle_ttl = transaction_idle_ttl
        self._transaction_maximum_ttl = transaction_maximum_ttl
        self._maximum_saved_queries_per_workspace = maximum_saved_queries_per_workspace
        self._limit_events = limit_events
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._controls: ManagedControls | None = getattr(repository, "controls", None)
        self._watcher = ControlWatcher(self._controls.poll, self._controls.publish) if self._controls else None
        self._active_targets: dict[str, _ActiveConsoleExecution] = {}
        self._active_targets_lock = threading.RLock()
        self._activity: dict[str, dict] = {}
        self._active_transactions: dict[str, _ActiveConsoleTransaction] = {}
        self._active_transactions_lock = threading.RLock()
        self.session_limits = SessionLimits(maximum_live_read_sessions, maximum_live_read_sessions_per_identity)
        self._reads = RetainedResults(self._clock, result_ttl, self.session_limits, self._record_limit_event)
        backends.register_retained_connection_reclaimer(self._reclaim_expired_transaction)
        backends.register_retained_connection_reclaimer(self._reads.reclaim)

    def recover(self) -> None:
        self._repository.recover_interrupted(self._clock())
        self._repository.recover_transactions(self._clock())
        if self._controls:
            return  # Global pruning belongs to the elected maintenance owner.
        self._repository.prune_operational_receipts(self._clock() - self._result_ttl)
        self._repository.prune_history(self._query_history_limit)

    def observation_snapshot(self) -> dict:
        """Nonblocking owner snapshots; domains are not a global transaction."""
        counts = self._reads.observation_snapshot()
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
        statements: list[Statement],
        explain_analyze: bool | None = None,
        check_session=None,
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
            TargetOperation.CONSOLE_READ, TargetOperation.MODEL_READ,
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
        originals = tuple(statements)
        if not originals or any(type(item) is not Statement for item in originals):
            raise ConsoleServiceError(422, "console_statement_invalid", "Expected a compiled query.")
        request = ManagedReadCreate(
            console_id=console_id,
            expected_settings_revision=self.settings(owner_id).revision,
            mode="managed_read",
            statements=[item.sql for item in originals],
        )
        target = ConsoleTarget(profile.id, profile.revision, database, namespace,
                               getattr(profile, "owner_id", None) if getattr(profile, "owner_id", None) != owner_id else None)
        # Result leases can expire while their receipts still contain diagnostics.
        # Persist the report boundary atomically with the reservation.
        return self._reserve_read(owner_id, None, None, target, request, access, operation,
                                  expected, row_page_size=row_page_size, protect_result=protect_result,
                                  originals=originals, explain_analyze=explain_analyze, check_session=check_session)

    def _reserve_read(
        self, owner_id: str, workspace_id: str | None, workspace_revision: int | None,
        target: ConsoleTarget, request: ManagedReadCreate, access, operation: TargetOperation,
        expected: TargetBinding | None, *, row_page_size: int | None = None, protect_result: bool = False,
        approved_sources: tuple[ApprovedSource, ...] | None = None,
        explain_analyze: bool | None = None,
        originals: tuple[Statement, ...] | None = None,
        check_session=None,
    ) -> ConsoleExecution:
        if row_page_size is not None and (type(row_page_size) is not int or not 1 <= row_page_size <= self._row_page_size):
            raise ConsoleServiceError(422, "console_page_size_limit",
                                      f"Rows per batch must be between 1 and {self._row_page_size}",
                                      details={"maximumRowPageSize": self._row_page_size})
        try:
            if not self._controls:
                self._repository.prune_operational_receipts(self._clock() - self._result_ttl)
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
            dialect = read_dialect(access.get(owner_id, target.connection_id).backend)
            submitted = request.statements
            if explain_analyze is not None:
                if type(explain_analyze) is not bool or len(submitted) != 1:
                    raise ConsoleServiceError(422, "explain_options_invalid", "Select one query to explain.")
                if explain_analyze and dialect.supports_analyze is not True:
                    raise ConsoleServiceError(422, "explain_analyze_unsupported", "This source cannot run Analyze.")
        try:
            with console_access_errors():
                if originals is None:
                    if explain_analyze is not None and isinstance(dialect, ConsoleDialect):
                        # Return provider validation errors before allocating an execution.
                        dialect.build_explain_sql(submitted[0], explain_analyze)
                    commands = dialect.validate_read_only(submitted, statement_limit=self._statement_limit)
                    originals = tuple(Statement(sql) for sql in commands)
                else:
                    # Never split a compiled statement away from its own typed bindings.
                    if len(originals) > self._statement_limit:
                        raise ConsoleStatementValidationError(
                            "console_statement_limit", "Too many statements for one execution.", 0,
                            limit=self._statement_limit, observed=len(originals),
                        )
                    for item in originals:
                        if operation is not TargetOperation.CONSOLE_READ and (
                            item.purpose != "analytics" or item.engine != dialect.engine
                            or item.dialect_version != dialect.version or not item.catalog_fingerprint
                        ):
                            raise ConsoleServiceError(403, "target_operation_forbidden", "Expected a current compiled query.")
        except ConsoleStatementValidationError as error:
            raise ConsoleServiceError(
                422,
                error.code,
                str(error),
                details=self._statement_error_details(error),
                limit_event=self._statement_limit_event(error),
            ) from error
        statements = tuple(item.sql for item in originals)
        scope = self._bind_execution(dialect, access, owner_id, target, operation, originals, expected,
                                     approved_sources, explain_analyze=explain_analyze, check_session=check_session)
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
        self._remember(record, scope, protect=protect_result)
        return record.execution

    @staticmethod
    def _bind_execution(dialect, access, owner_id, target, operation, statements, expected,
                        approved_sources=None, *, explain_analyze=None, check_session=None) -> ExecutionScope:
        # Classify only user input. Syntax can require a stricter check, never authorize it.
        additional = []
        if explain_analyze is not None or (isinstance(dialect, ConsoleDialect) and any(
            item.purpose == "user" and set(dialect.query_authorities(item.sql)) - {"read"}
            for item in statements
        )):
            additional.append(TargetOperation.EXPLAIN)
        if getattr(access, "assistant", False):
            additional.append(TargetOperation.AI_READ)
        also = tuple(additional)
        report_id = getattr(access, "resource_id", None)
        if report_id is not None:
            # A report uses its own grant, model and login rechecker at every step.
            if also:
                raise ConsoleServiceError(403, "target_operation_forbidden", "Unsupported report operation.")
            binding = check_target(access, owner_id, target, operation, expected=expected)
            permissions = access.permissions
        else:
            with console_access_errors():
                binding, permissions = access.check_permissions(
                    owner_id, target.connection_id, operation, expected=expected,
                    **_operation_options(access, target, also, check_session),
                )
                _check_identity(binding, owner_id, target)
        if binding.identity.resource.backend != dialect.engine:
            raise ConsoleServiceError(409, "console_target_changed", "The database target changed")
        check_sources = getattr(access, "check_sources", None) if binding.product == "schemoo" else None
        entries = access.source_entries if check_sources is not None else None
        if approved_sources is not None:
            with console_access_errors():
                check_retained_sources(access, binding, approved_sources)
        return ExecutionScope(binding, target, operation, report_id, permissions, also,
                              statements, explain_analyze, check_sources, entries, approved_sources)

    def _authorize_record(self, record, access, *, export=False, check_session=None, in_scope=False) -> ExecutionScope:
        try:
            scope = self._reads.scope(record.execution.id)
            if record.execution.workspace_id is not None:
                self._check_workspace(record.owner_id, record.execution.workspace_id, record.target)
            if scope.report_id != getattr(access, "resource_id", None):
                raise ConsoleServiceError(403, "report_result_private", "Use the original report to read this result.")
            if scope.target != record.target:
                raise ConsoleServiceError(409, "console_target_changed", "The database target changed")
            # Retained reads may use ordinary product access after the original
            # assistant is gone. The execution still depends on every source.
            if scope.check_sources is not None:
                with console_access_errors():
                    scope.check_sources()
            if scope.approved_sources is not None:
                with console_access_errors():
                    check_retained_sources(self._connections, scope.binding, scope.approved_sources)
            if check_session is not None:
                check_session()
            # use_operation already resolves the complete grant on every provider
            # callback. Opening the same file here would consume nested I/O permits.
            if not in_scope:
                also = (*scope.also, TargetOperation.CSV_EXPORT) if export else scope.also
                check_target(access, record.owner_id, scope.target, scope.operation, expected=scope.binding,
                             **_operation_options(access, scope.target, also, check_session, scope.permissions))
            # Fence local changes after the final durable decision.
            scope = self._reads.scope(record.execution.id)
            scope.check_grant()
            return scope
        except (ConsoleServiceError, ApiProblem):
            self._reads.retire(record.owner_id, record.execution.workspace_id, record.execution.id,
                                       invalidate=True)
            raise

    def schemoo_sources(self, owner_id: str, execution_id: str, binding: TargetBinding):
        """Carry the exact evidence from an authorized Schemoo read into its consuming turn."""
        scope = self._reads.scope(execution_id)
        if binding.product != "schemoo" or binding.actor_id != owner_id or not binding.matches_read(scope.binding, scope.permissions):
            raise ConsoleServiceError(404, "console_execution_not_found", "Console execution was not found")
        if scope.check_sources is not None and not scope.source_entries:
            raise ConsoleServiceError(410, "console_result_replay_required", "Run the query again.")
        operations = (scope.operation, *scope.also)
        return (scope.source_entries or {}).items(), operations

    def authorize_managed_result(self, owner_id: str, execution_id: str, connection_access) -> None:
        """Recheck a product's database grant before serving retained data."""
        self._authorize_record(self._owned_record(owner_id, execution_id), connection_access)

    def _remember(self, record, scope, *, protect=False):
        generation = record.generation if self._watcher else None
        key = record.execution.id
        self._reads.remember(record.execution, scope, protect=protect, generation=generation)
        if generation is not None and self._watcher:
            handle = Handle(key, generation)
            actor = record.owner_id

            def observe(intent: Intent) -> Observation:
                if intent.stop:
                    self._interrupt(actor, key, handle)
                return self._reads.observe(handle, intent)

            self._watcher.track(handle, observe)

    def _interrupt(self, owner_id, execution_id, handle: Handle | None):
        with self._active_targets_lock:
            active = self._active_targets.get(execution_id)
        if active is not None and active.control == handle:
            try:
                active.cancel.cancel()
            except GatewayError:
                pass
        self._reads.interrupt(owner_id, execution_id, handle=handle)

    def _check_statement(self, record, access, check_session, index: int, *, in_scope=False) -> None:
        try:
            self._authorize_record(record, access, check_session=check_session, in_scope=in_scope)
        except (ConsoleServiceError, ApiProblem) as error:
            raise _StatementAccessError(error, index) from error
        if self._controls:
            self._controls.checkpoint(record.execution.id, record.generation)
        # A backend signal sent during a metadata or login wait hits an idle
        # connection. Check both the enclosing turn and the human cancellation.
        check_query_authority()
        with self._active_targets_lock:
            if self._active_targets[record.execution.id].cancelled:
                raise ConsoleCancelledError()

    @contextmanager
    def _execution_session(self, record, access, *, export=False, active=None, check_session=None):
        """Resolve this operation afresh. Retained leases never retain the resolver."""
        scope = self._reads.scope(record.execution.id)

        def check():
            if active is None:
                self._authorize_record(record, access, check_session=check_session, in_scope=True)
            else:
                self._check_statement(record, access, check_session, 0, in_scope=True)

        also = (*scope.also, TargetOperation.CSV_EXPORT) if export else scope.also
        with (
            console_access_errors(),
            access.use_operation(
                record.owner_id, record.target.connection_id, scope.operation,
                expected=scope.binding, check_access=check,
                cancel=active.cancel if active is not None else None,
                **_operation_options(access, record.target, also, check_session, scope.permissions),
            ) as use,
            use.adapter.session(record.target.namespace) as session,
        ):
            if use.adapter.database != record.target.database:
                raise TargetChangedError()
            check()
            yield session

    def run(self, owner_id: str, execution_id: str, *, connection_access=None, check_session=None) -> None:
        """Transfer the read lease to the bounded registry before releasing authority."""
        record = None
        try:
            record = self._repository.claim(owner_id, execution_id, self._clock())
            if record is None:
                return
            if record.execution.transaction_id is not None:
                raise ConsoleServiceError(409, "console_transaction_required", "Use the original transaction.")
            access = self._connections if connection_access is None else connection_access
            active = _ActiveConsoleExecution()

            def authorize(index: int) -> None:
                self._check_statement(record, access, check_session, index, in_scope=True)

            def publish(lease: RetainedRead) -> bool:
                with self._active_targets_lock:
                    active.lease = lease
                    self._activity.setdefault(execution_id, {})["backendObservedAt"] = self._clock()
                accepted = self._repository.publish_dispatch(owner_id, execution_id, self._clock())
                if accepted:
                    self._record_history(record)
                    authorize(0)
                return accepted

            with self._dispatch(record, active) as scope, ExitStack() as release:
                with self._execution_session(record, access, active=active, check_session=check_session) as session:
                    if not isinstance(session, RetainedSession):
                        raise BackendUnavailableError()
                    self._reads.make_capacity(record.target)
                    with self._operation(execution_id, "preparing", authorize=authorize):
                        read = session.open_read(
                            scope.statements, explain_analyze=scope.explain_analyze,
                            on_started=publish, page_memory_bytes=self._page_memory_bytes,
                        )
                        release.callback(read.close)
                self._check_statement(record, access, check_session, 0)
                expires_at = self._clock() + self._result_ttl
                completed = self._repository.succeed(owner_id, execution_id, read.results, expires_at, self._clock())
                if completed.execution.status == "cancelled":
                    return
                self._check_statement(record, access, check_session, 0)
                self._reads.publish(record, completed.execution, read.results, expires_at,
                                    read=read, cancel=active.cancel)
                release.pop_all()
        except Exception as error:
            if record is not None:
                self._reads.retire(owner_id, record.execution.workspace_id, execution_id)
            self._record_run_failure(owner_id, execution_id, error)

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
                self._expire_live_transaction(transaction_id, session, now)
                raise ConsoleServiceError(
                    409,
                    "console_transaction_expired",
                    "The Console transaction reached its maximum lifetime",
                )
            scope = self._bind_execution(
                dialect, self._connections, owner_id, record.target, TargetOperation.RAW_SESSION,
                tuple(Statement(sql) for sql in script.statements), session.binding, approved_sources,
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
            self._remember(execution, scope)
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
                        self._expire_live_transaction(transaction_id, session, self._clock())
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
                with self._dispatch(record, active) as scope:
                    with self._execution_session(
                        record, self._connections, active=active, check_session=check_session
                    ) as scoped:
                        if not self._repository.publish_dispatch(owner_id, execution_id, self._clock()):
                            raise ConsoleCancelledError()
                        self._record_history(record)
                        with self._operation(execution_id, "executing", authorize=authorize):
                            authorize(0)
                            results = session.lease.execute(
                                scope.statements, session=scoped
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
                        self._expire_live_transaction(transaction_id, session, self._clock())
                        return
                    if self._reads.scope(execution_id).approved_sources is not None:
                        self._authorize_record(record, self._connections)
                    self._reads.publish(record, completed.execution, results, expires_at)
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

    def _sessions(self):
        with self._active_transactions_lock:
            return tuple(self._active_transactions.items())

    def prune(self) -> None:
        self._reads.prune()
        now = self._clock()
        for key, session in self._sessions():
            self._expire_if_idle(key, session, now)

    def close(self) -> None:
        for key, session in self._sessions():
            with session.lock:
                self._expire_live_transaction(key, session, self._clock())
        if self._watcher:
            self._watcher.close()
        self._reads.close()

    def is_shared_report_execution(self, execution_id: str) -> bool:
        try:
            return self._repository.is_shared_report_execution(execution_id)
        except ConsoleRepositoryError as error:
            raise self._repository_error(error) from error

    def _owned_record(self, owner_id: str, execution_id: str) -> ConsoleExecutionRecord:
        try:
            return self._reads.receipt(self._repository.get_receipt(owner_id, execution_id))
        except ConsoleRepositoryError as error:
            raise self._repository_error(error) from error

    def get_owned(self, owner_id: str, execution_id: str) -> ConsoleExecution:
        """Read a receipt for internal callers with their own product authorization."""
        return self._owned_record(owner_id, execution_id).execution

    def read_owned(
        self, owner_id: str, execution_id: str, connections: ConnectionService | ProductConnectionAccess,
        *, check_session=None,
    ) -> _ExecutionRead:
        return self._read_record(self._owned_record(owner_id, execution_id), connections, check_session=check_session)

    def _read_record(
        self, record: ConsoleExecutionRecord, connections: ConnectionService | ProductConnectionAccess,
        *, check_session=None,
    ) -> _ExecutionRead:
        # The durable origin outlives both the result lease and this process.
        if record.report_only:
            raise ConsoleServiceError(
                403, "report_result_private",
                "Shared report results are available only through their authorized report stream.",
            )
        scope = self._reads.scope(record.execution.id)
        if hasattr(connections, "for_product"):
            access = connections.for_product(scope.binding.product)
        else:
            # Direct Schemoo tool calls already pass product-scoped access.
            access = connections
        self._authorize_record(record, access, check_session=check_session)
        return _ExecutionRead(self, record, access, scope.binding, check_session)

    def _workspace_record(
        self, owner_id: str, workspace_id: str | None, execution_id: str,
    ) -> ConsoleExecutionRecord:
        record = self._owned_record(owner_id, execution_id)
        if record.execution.workspace_id != workspace_id:
            raise ConsoleServiceError(404, "console_execution_not_found", "Console execution was not found")
        return record

    def get(self, owner_id: str, workspace_id: str | None, execution_id: str, *, sources=None, check_session=None) -> ConsoleExecution:
        record = self._workspace_record(owner_id, workspace_id, execution_id)
        scope = self._authorize_record(record, self._connections, check_session=check_session)
        if sources is not None and scope.approved_sources is not None:
            sources.update(scope.approved_sources)
        return record.execution

    def cancel(
        self, owner_id: str, workspace_id: str | None, execution_id: str, *, check_session=None,
    ) -> ConsoleExecution | ReportCancellation:
        try:
            if self._controls:
                if self._controls.status(owner_id, execution_id)[0] != workspace_id:
                    raise ConsoleServiceError(404, "console_execution_not_found", "Console execution was not found")
            else:
                self._workspace_record(owner_id, workspace_id, execution_id)
            # Workspace-less cleanup can belong to a different product.
            access = self._connections if workspace_id is not None else None
            return self.cancel_owned(owner_id, execution_id, access, check_session=check_session)
        except Exception:
            # Connection acquisition itself can fail before repository mapping.
            # A late reservation may have only a protection marker. If metadata
            # is down, the original owner can still interrupt its local fetch.
            if workspace_id is None:
                self._reads.interrupt(owner_id, execution_id, protected_only=True)
            raise

    def cancel_owned(
        self, owner_id: str, execution_id: str,
        connections: ConnectionService | ProductConnectionAccess | None = None, *, check_session=None,
    ) -> ConsoleExecution | ReportCancellation:
        """Interrupt by exact owner, independently of permission to see the receipt."""
        try:
            stop = self._repository.request_cancel(owner_id, execution_id, self._clock())
        except ConsoleRepositoryError as error:
            raise self._repository_error(error) from error
        handle = Handle(execution_id, stop.generation) if self._watcher and stop.generation else None
        self._interrupt(owner_id, execution_id, handle)
        # Only local, readable runs can include the optional full receipt.
        ack = stop.acknowledgement
        current = None
        if ack.status == "running" and not self._controls:
            current = self._owned_record(owner_id, execution_id)
            ack = ReportCancellation(id=execution_id, status=current.execution.status)
        if connections is not None and stop.readable_here:
            try:
                record = current or self._owned_record(owner_id, execution_id)
                return self._read_record(record, connections, check_session=check_session).execution
            except (ConsoleServiceError, ApiProblem, MetadataStorageUnavailableError):
                pass
        return ack

    @contextmanager
    def _dispatch(self, record, active):
        execution_id = record.execution.id
        with self._reads.dispatch(record) as scope:
            if self._watcher and record.generation:
                active.control = Handle(execution_id, record.generation)
            with self._active_targets_lock:
                self._active_targets[execution_id] = active
            try:
                yield scope
            finally:
                with self._active_targets_lock:
                    self._active_targets.pop(execution_id, None)

    @contextmanager
    def _operation(self, execution_id: str, phase: str, statement_index=None, *, authorize=None):
        started = time.monotonic()
        with self._active_targets_lock:
            for key, value in list(self._activity.items()):
                if not value.get("active") and started - value.get("started", started) > self._result_ttl.total_seconds():
                    self._activity.pop(key, None)
            state = self._activity.setdefault(execution_id, {})
            if phase in {"preparing", "executing"}:
                state["completedStatementIndexes"] = []
            if phase == "exporting":
                state["exportedRows"] = 0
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
        self._authorize_record(record, access, check_session=check_session)
        receipt = record.execution
        execution_id = receipt.id
        with self._active_targets_lock:
            state = dict(self._activity.get(execution_id, {}))
            execution = self._active_targets.get(execution_id)
        retained = self._reads.lease(execution_id)
        active = bool(state.get("active")) or receipt.status == "running"
        result = {
            "executionId": execution_id,
            "phase": state.get("phase", receipt.status),
            "statementIndex": state.get("statementIndex"),
            "completedStatementIndexes": state.get("completedStatementIndexes", receipt.completed_statement_indexes),
            "fetchedRows": state.get("exportedRows" if state.get("phase") == "exporting" else "fetchedRows", 0),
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
        lease = retained if retained is not None else execution.lease if execution is not None else None
        if active and lease is not None:
            try:
                with self._execution_session(record, access, check_session=check_session) as session:
                    result.update(lease.activity(
                        session=session, started_before=state.get("backendObservedAt", receipt.created_at),
                    ))
            except (ConsoleServiceError, ApiProblem):
                self._reads.retire(record.owner_id, receipt.workspace_id, execution_id)
                raise
            except GatewayError:
                result["monitoringMessage"] = "Database activity is temporarily unavailable; execution continues."
        self._authorize_record(record, access, check_session=check_session)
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
        self._authorize_record(record, access, check_session=check_session)
        self._check_delivery(record, result_id)
        active, result, offset, batch_size = self._reads.page(record, result_id, cursor, page_size)
        try:
            with self._operation(execution_id, "fetching", result.query.statement_index) as state:
                with active.fetch_lock if active.lease is not None else nullcontext():
                    self._check_delivery(record)
                    self._reads.check_delivery(active)
                    index = result.query.statement_index
                    if active.lease is None:
                        rows = result.query.rows[offset:offset + batch_size]
                        buffered = False
                    else:
                        with self._execution_session(record, access, check_session=check_session) as session:
                            rows = active.lease.page(index, offset, batch_size, session=session)
                            buffered = result.query.row_count is None and active.lease.has_buffered_rows(index, session=session)
                with self._active_targets_lock:
                    state["fetchedRows"] = state.get("fetchedRows", 0) + len(rows)
            next_offset = offset + len(rows)
            count = result.query.row_count
            has_more = (len(rows) == batch_size or buffered) if active.lease is not None and count is None else next_offset < (count if count is not None else len(result.query.rows))
            if not has_more:
                with self._active_targets_lock:
                    indexes = state.setdefault("completedStatementIndexes", [])
                    if result.query.statement_index not in indexes:
                        indexes.append(result.query.statement_index)
            next_cursor = self._reads.cursor(result_id, result, next_offset) if has_more else None
            page = ConsoleResultPage(execution_id=execution_id, result_id=result_id,
                columns=list(result.query.columns), rows=[list(row) for row in rows],
                next_cursor=next_cursor, truncated=result.query.truncated, expires_at=result.expires_at)
            self._authorize_record(record, access, check_session=check_session)
            self._check_delivery(record)
            self._reads.check_delivery(active)
            return page
        except GatewayError as error:
            self._reads.retire(owner_id, record.execution.workspace_id, execution_id)
            raise self._gateway_error(error) from error
        except Exception:
            self._reads.retire(owner_id, record.execution.workspace_id, execution_id)
            raise
        finally:
            self._reads.release(result)

    def _check_delivery(self, record, claim=None):
        if self._controls:
            try:
                self._controls.checkpoint(record.execution.id, record.generation, claim=claim)
            except ConsoleCancelledError as error:
                raise ConsoleServiceError(410, "console_result_gone", "Delivery stopped.") from error

    def close_owned_result(self, owner_id, execution_id, result_id):
        workspace = (self._controls.status(owner_id, execution_id)[0] if self._controls
                     else self.get_owned(owner_id, execution_id).workspace_id)
        self.close_result(owner_id, workspace, execution_id, result_id)

    def close_result(self, owner_id, workspace_id, execution_id, result_id) -> None:
        # Retire first, even if the metadata write fails. An unpublished ID
        # cannot be acknowledged and then become readable on the worker.
        self._reads.retire(owner_id, workspace_id, execution_id, (result_id,))
        try:
            self._repository.close_result(
                owner_id, workspace_id, execution_id, result_id, self._clock()
            )
        except ConsoleRepositoryError as error:
            raise self._repository_error(error) from error

    def retire_read_target(self, owner_id: str, execution_id: str) -> None:
        """Discard a joined product read when its durable receipt is unavailable."""
        self._reads.retire(owner_id, None, execution_id)

    def export_csv(
        self,
        owner_id: str,
        workspace_id: str | None,
        execution_id: str,
        result_id: str,
        *,
        connection_access=None, check_session=None,
    ) -> ConsoleCsvExport:
        """Stream a transient result without buffering it in metadata or a file."""

        record = self._workspace_record(owner_id, workspace_id, execution_id)
        access = self._connections if connection_access is None else connection_access
        return self._export_csv(record, result_id, access, check_session=check_session)

    def _export_csv(
        self, record: ConsoleExecutionRecord, result_id: str, access: ProductConnectionAccess, *, check_session=None,
    ) -> ConsoleCsvExport:
        owner_id = record.owner_id
        execution_id = record.execution.id
        workspace_id = record.execution.workspace_id
        self._authorize_record(record, access, export=True, check_session=check_session)
        self._check_delivery(record, result_id)
        active, result = self._reads.export(record, result_id)

        def check():
            self._authorize_record(record, access, export=True, check_session=check_session)
            self._check_delivery(record)
            self._reads.check_delivery(active)

        fetch_started = False

        def stream() -> Iterator[bytes]:
            nonlocal fetch_started
            with self._operation(execution_id, "exporting", result.query.statement_index) as state:
                offset = 0
                try:
                    # Streaming can outlive the receipt or its grant. Keep these
                    # live checks separate from the request's initial admission.
                    check()
                    managed = is_file_id(record.target.connection_id) and active.lease is not None
                    names = [column.name for column in result.query.columns]
                    if managed and active.lease is not None:
                        # Even an empty result exposes source metadata. Validate the
                        # lease and schema before returning its first CSV bytes.
                        with export.fetching(active.fetch_lock) as accepted:
                            if not accepted:
                                return
                            with self._execution_session(record, access, export=True, check_session=check_session) as session:
                                active.lease.has_buffered_rows(result.query.statement_index, session=session)
                        names = [csv_header(name) for name in names]
                        check()
                    header = csv_batch([names], encoded=True)
                    self._check_delivery(record)
                    self._reads.check_delivery(active)
                    yield header
                    row_count = result.query.row_count
                    while row_count is None or offset < row_count:
                        if active.lease is None:
                            check()
                            rows = result.query.rows[
                                offset : offset + self._row_page_size
                            ]
                        else:
                            with export.fetching(active.fetch_lock) as accepted:
                                if not accepted:
                                    return
                                self._check_delivery(record)
                                self._reads.check_delivery(active)
                                with self._execution_session(record, access, export=True, check_session=check_session) as session:
                                    fetch_started = True
                                    rows = active.lease.export_page(
                                        result.query.statement_index, offset, self._row_page_size, session=session
                                    )
                        if not rows:
                            check()
                            break
                        # A grant may be revoked while PostgreSQL fetches a batch.
                        chunk = csv_batch(rows, encoded=managed)
                        check()
                        yield chunk
                        offset += len(rows)
                        with self._active_targets_lock:
                            state["exportedRows"] = offset
                    with self._active_targets_lock:
                        indexes = state.setdefault("completedStatementIndexes", [])
                        if result.query.statement_index not in indexes:
                            indexes.append(result.query.statement_index)
                except Exception:
                    self._reads.retire(owner_id, workspace_id, execution_id)
                    raise

        def release():
            self._reads.release(result, unused_export=not fetch_started)

        def cancel():
            if active.lease is not None:
                self._reads.interrupt(owner_id, execution_id)

        export = ConsoleCsvExport(stream(), release, cancel)
        return export

    def _record_history(self, record: ConsoleExecutionRecord) -> None:
        if self._query_history_limit == 0 or record.execution.workspace_id is None:
            return
        if self._reads.scope(record.execution.id).approved_sources is not None:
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

    def _reclaim_expired_transaction(self, connection_id, connection_revision, global_capacity=False):
        """At capacity, retire an expired transaction before evicting a live read."""
        now = self._clock()
        for identifier, session in self._sessions():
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
            self._expire_live_transaction(identifier, session, now)
            return True
        finally:
            session.lock.release()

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
                            if self._controls:
                                self._controls.assert_live()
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
                self._expire_live_transaction(transaction_id, session, self._clock())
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
            if not record.local:
                raise ConsoleServiceError(503, "console_wrong_runtime", "The original transaction owner is required.")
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
            self._expire_live_transaction(record.transaction.id, session, self._clock())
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
        if (record.local and record.transaction.status in {"open", "failed"}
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

    def _expire_live_transaction(self, transaction_id: str, session: _ActiveConsoleTransaction, now: datetime) -> None:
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
                self._repository.expire_transaction(session.owner_id, transaction_id, now, rolled_back=rolled_back)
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
                "SQL requires a workspace connected to a database",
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
            raise ConsoleServiceError(409, "console_target_changed", "The workspace database identity changed")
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
        self._reads.abandon(owner_id, execution_id)
        try:
            current = self._repository.get(owner_id, execution_id)
            cancelled = current.cancel_requested or isinstance(
                error, ConsoleCancelledError
            ) or getattr(error, "code", None) in {"snapshot_cancelled", "working_cancelled"}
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
                message = "Access to the database connection was revoked"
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
