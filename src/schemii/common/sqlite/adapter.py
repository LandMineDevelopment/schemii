"""One operation-bound SQLite adapter over immutable and working storage."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager, nullcontext
from threading import Lock
from time import monotonic
from typing import TYPE_CHECKING, NoReturn

from schemii.common.backends import TargetIdentity, TargetOperation
from schemii.common.backends.adapter import ConnectionTest, Namespace, RetainedRead
from schemii.common.backends.budgets import ReadBudget
from schemii.common.backends.console import MAX_CONSOLE_STATEMENTS
from schemii.common.backends.files import (
    MAX_BYTES,
    MAX_ROWS,
    QUERY_SECONDS,
    SnapshotReadError,
    WorkingError,
)
from schemii.common.backends.results import (
    BrowseRequest,
    EditableRow,
    QueryResult,
    RowPage,
    RowPatch,
    Statement,
    TableAccess,
    UpdateOutcome,
)
from schemii.common.backends.schema import ReadableSchema, SchemaModel
from schemii.common.connections.admission import attached
from schemii.common.connections.operations import (
    FILE_WRITES,
    OperationScope,
    TargetChangedError,
    file_permitted,
)
from schemii.common.connections.policy import ConnectionTargetForbiddenError
from schemii.common.query_executions.activity import statement_progress

from . import working_rows
from .browse import compile_browse
from .catalog import SQLiteCatalog, _inspect
from .codec import native_catalog, normalize, readable
from .dialect import SQLiteDialect
from .policy import Scope, validate_read
from .reader import StepCounter, _execution, admit, probe
from .storage import SQLiteTarget, SnapshotFiles, WorkingFiles
from .transaction import WriteTransaction

if TYPE_CHECKING:
    import sqlite3

    from schemii.common.backends.design import DefinitionDesign
    from schemii.common.backends.working_import import ImportBatch, ImportPlan
    from schemii.common.backends.working_plans import RebuildPlan


def _unsupported() -> NoReturn:
    raise ConnectionTargetForbiddenError(
        "The requested operation is not supported by this database.",
        code="target_operation_unsupported",
    )


def _catalog(
    identity: TargetIdentity,
    db: sqlite3.Connection,
    budget: ReadBudget,
    counter: StepCounter | None = None,
) -> SQLiteCatalog:
    with _execution(db, Scope.INSPECT, budget, counter=counter) as query:
        catalog = _inspect(identity, query)
        if len(catalog.model_dump_json().encode()) > MAX_BYTES:
            raise SnapshotReadError("snapshot_limit")
        return catalog


def _validate(
    statements: tuple[Statement, ...], *, generated: bool, single: bool
) -> None:
    if (
        type(statements) is not tuple
        or not 1 <= len(statements) <= MAX_CONSOLE_STATEMENTS
        or (single and len(statements) != 1)
    ):
        raise SnapshotReadError("snapshot_denied")
    for item in statements:
        if type(item) is not Statement:
            raise SnapshotReadError("snapshot_denied")
        if item.purpose != ("analytics" if generated else "user") or (
            generated
            and (
                item.engine != SQLiteDialect.engine
                or type(item.dialect_version) is not int
                or item.dialect_version != SQLiteDialect.version
                or not item.catalog_fingerprint
            )
        ):
            raise ConnectionTargetForbiddenError(
                "The query does not match the authorized read.",
                code="target_operation_forbidden",
            )


class SQLiteAdapter:
    def __init__(
        self,
        target: SQLiteTarget,
        storage: SnapshotFiles | WorkingFiles,
        scope: OperationScope,
    ) -> None:
        self._target = target
        self._storage = storage
        self._scope = scope
        self._budget = ReadBudget.start(scope.deadline, scope.cancel)
        self._committed = False
        self._write_once = Lock()
        self.dialect = SQLiteDialect()
        if not scope.binding.actor_id or scope.binding.identity != target.identity:
            raise TargetChangedError()
        if scope.operation in FILE_WRITES and (
            scope.binding.product != "schemii"
            or scope.commit_guard is nullcontext
            or not file_permitted(
                scope.binding.product,
                target.identity.profile_id,
                (scope.operation,),
                scope.permissions,
            )
        ):
            raise WorkingError("working_denied")

    @property
    def identity(self) -> TargetIdentity:
        return self._target.identity

    @property
    def database(self) -> str:
        return self._target.resource

    @property
    def operations(self) -> frozenset[TargetOperation]:
        return self._storage.operations

    def _require(self, operation: TargetOperation) -> None:
        self._budget.check()
        if operation not in self.operations:
            _unsupported()
        self._scope.require(operation)
        self._budget.check()

    def _confirm(self) -> None:
        """Fence both admission and delivery, including time spent formatting."""
        self._require(self._scope.operation)
        with admit(self._budget, self._scope.binding.actor_id, self._target.resource):
            self._storage._verify(self._target, self._budget)
        self._require(self._scope.operation)

    @contextmanager
    def _transaction(
        self, operation: TargetOperation, budget: ReadBudget
    ) -> Iterator[tuple[sqlite3.Connection, ReadBudget]]:
        self._require(operation)
        with (
            admit(budget, self._scope.binding.actor_id, self._target.resource),
            attached(self._scope.permits, self._scope.binding),
        ):
            self._require(operation)
            with self._storage._database(self._target, budget, False) as connection:
                self._require(operation)
                query_budget = ReadBudget.start(
                    min(budget.deadline, monotonic() + QUERY_SECONDS), budget.cancel
                )
                yield connection, query_budget
            self._storage._verify(self._target, budget)
            self._require(operation)

    @contextmanager
    def _write_transaction(
        self, operation: TargetOperation, budget: ReadBudget
    ) -> Iterator[WriteTransaction]:
        self._require(operation)
        scope = self._scope
        if (
            operation not in FILE_WRITES
            or not isinstance(self._storage, WorkingFiles)
            or self._target.mode != "read_write"
            or scope.write is None
            or not self._write_once.acquire(blocking=False)
        ):
            raise WorkingError("working_denied")
        with (
            admit(budget, scope.binding.actor_id, self._target.resource),
            attached(scope.permits, scope.binding),
        ):
            transaction = WriteTransaction(
                self._storage, self._target, scope, scope.write
            )
            with transaction.open(budget):
                yield transaction
            self._committed = True
            self._require(operation)

    def _probe(self, operation: TargetOperation) -> str:
        with self._transaction(operation, self._budget) as (db, budget):
            return probe(db, budget)

    def test_connection(self) -> ConnectionTest:
        return ConnectionTest(
            self.database, self._probe(TargetOperation.TEST_CONNECTION)
        )

    def validate_grant(self) -> None:
        self._probe(TargetOperation.ASSIGN_ROLE)

    def list_namespaces(self) -> tuple[Namespace, ...]:
        self._probe(TargetOperation.LIST_NAMESPACES)
        return (Namespace("main"),)

    @contextmanager
    def session(
        self, namespace: str, *, limits: object | None = None
    ) -> Iterator[SQLiteSession]:
        self._require(self._scope.operation)
        if namespace != "main":
            _unsupported()
        budget = self._budget
        if limits is not None:
            if not isinstance(limits, ReadBudget) or limits.cancel is not budget.cancel:
                _unsupported()
            # A child session may shorten the deadline, never detach the stop signal.
            budget = ReadBudget.start(
                min(limits.deadline, budget.deadline), budget.cancel
            )
        session = SQLiteSession(self, budget)
        try:
            yield session
        finally:
            session._closed = True


class SQLiteSession:
    """Only the detached report export worker can own a live native cursor."""

    def __init__(self, adapter: SQLiteAdapter, budget: ReadBudget) -> None:
        self._adapter = adapter
        self._budget = budget
        self._closed = False

    @property
    def _active(self) -> SQLiteAdapter:
        if self._closed:
            raise TargetChangedError()
        return self._adapter

    def cancel(self) -> None:
        if not self._closed:
            self._budget.cancel.cancel()

    def plan_rebuild(
        self, design: DefinitionDesign, *, source_fingerprint: str
    ) -> RebuildPlan:
        from .ddl.working import plan_rebuild

        return plan_rebuild(self, design, source_fingerprint=source_fingerprint)

    def apply_rebuild(self, design: DefinitionDesign, *, plan: RebuildPlan) -> str:
        from .ddl.working import apply_rebuild

        return apply_rebuild(self, design, plan=plan)

    def plan_import(self, batch: ImportBatch) -> ImportPlan:
        from .working_import import plan_import

        return plan_import(self, batch)

    def import_batch(self, plan: ImportPlan) -> int:
        from .working_import import import_batch

        return import_batch(self, plan)

    def inspect_catalog(self) -> SchemaModel:
        with self._active._transaction(
            TargetOperation.INSPECT_CATALOG, self._budget
        ) as (db, budget):
            return normalize(_catalog(self._active.identity, db, budget))

    def inspect_readable(self) -> ReadableSchema:
        with self._active._transaction(
            TargetOperation.INSPECT_READABLE, self._budget
        ) as (db, budget):
            result = readable(_catalog(self._active.identity, db, budget))
            budget.check()
            return result

    def _confirm_read(self, *, explain: bool, export: bool = False) -> TargetOperation:
        self._budget.check()
        adapter = self._active
        scope = adapter._scope
        if explain:
            operation = scope.require_explain()
        else:
            scope.require(
                TargetOperation.CONSOLE_READ,
                TargetOperation.MODEL_READ,
                TargetOperation.REPORT_READ,
                TargetOperation.REPORT_EXPORT,
            )
            operation = scope.operation
        if operation not in adapter.operations or (
            operation is TargetOperation.MODEL_READ
            and not scope.permissions.allow_analytics
        ):
            _unsupported()
        if operation in (TargetOperation.REPORT_READ, TargetOperation.REPORT_EXPORT):
            # The checked dashboard operation revalidates the exact role and
            # action. Its lifetime evidence is only for equality on later uses.
            if scope.binding.product != "schemer" or (
                export and operation is not TargetOperation.REPORT_EXPORT
            ):
                _unsupported()
        elif export:
            scope.require_also(TargetOperation.CSV_EXPORT)
        self._budget.check()
        return operation

    def _read_fingerprint(self) -> str:
        """A fresh authorized session fences delivery without replaying the SQL."""
        adapter = self._active
        adapter._scope.require(
            TargetOperation.CONSOLE_READ,
            TargetOperation.MODEL_READ,
            TargetOperation.REPORT_READ,
            TargetOperation.REPORT_EXPORT,
        )
        with adapter._transaction(adapter._scope.operation, self._budget) as (
            db,
            budget,
        ):
            return _catalog(self._active.identity, db, budget).fingerprint

    def _read(
        self,
        statements: tuple[Statement, ...],
        *,
        explain_analyze: bool | None,
        page_memory_bytes: int = MAX_BYTES,
    ) -> tuple[tuple[QueryResult, ...], str]:
        if explain_analyze is not None and explain_analyze is not False:
            _unsupported()
        explain = explain_analyze is False
        origin = self._confirm_read(explain=explain)
        if origin is TargetOperation.REPORT_EXPORT:
            # A fresh export has no materialized or preview fallback.
            _unsupported()
        generated = origin in (TargetOperation.MODEL_READ, TargetOperation.REPORT_READ)
        _validate(statements, generated=generated, single=explain or not generated)
        if type(page_memory_bytes) is not int or page_memory_bytes < 1:
            raise SnapshotReadError("snapshot_denied")
        adapter = self._active

        # Inspect on the same pinned transaction. Never take an authorization
        # mask or evidence from a saved query, caller, or previous connection.
        counter = StepCounter()
        with adapter._transaction(adapter._scope.operation, self._budget) as (
            db,
            budget,
        ):
            inspected = readable(_catalog(self._active.identity, db, budget, counter))
            fingerprint = inspected.schema.fingerprint
            if generated and any(
                item.catalog_fingerprint != fingerprint for item in statements
            ):
                raise TargetChangedError()
            with _execution(
                db,
                Scope.GENERATED if generated else Scope.READ,
                budget,
                allowed_columns=inspected.allowed_columns,
                check_access=lambda: self._confirm_read(explain=explain),
                explain=explain,
                byte_limit=page_memory_bytes,
                report_memory=page_memory_bytes
                if origin is TargetOperation.REPORT_READ
                else None,
                counter=counter,
            ) as query:
                results = []
                for index, item in enumerate(statements):
                    budget.check()
                    statement_progress(index)
                    parameters = validate_read(
                        item.sql, item.parameters, generated=generated
                    )
                    raw = query(item.sql, parameters)
                    results.append(raw.as_query_result(index=index, explain=explain))
                    if origin is TargetOperation.REPORT_READ:
                        self._confirm_read(explain=False)
                    statement_progress(index, True)
        self._confirm_read(explain=explain)
        return tuple(results), fingerprint

    def execute(self, statements: tuple[Statement, ...]) -> tuple[QueryResult, ...]:
        results, _ = self._read(statements, explain_analyze=None)
        return results

    def explain(self, statement: Statement, *, analyze: bool = False) -> QueryResult:
        if analyze is not False:
            _unsupported()
        results, _ = self._read((statement,), explain_analyze=False)
        return results[0]

    def open_read(
        self,
        statements: tuple[Statement, ...],
        *,
        page_memory_bytes: int,
        on_started: Callable[[RetainedRead], bool] | None = None,
        explain_analyze: bool | None = None,
    ) -> RetainedRead:
        from .retained import open_read

        return open_read(
            self,
            statements,
            page_memory_bytes=page_memory_bytes,
            on_started=on_started,
            explain_analyze=explain_analyze,
        )

    def browse(self, request: BrowseRequest) -> RowPage:
        with self._active._transaction(TargetOperation.BROWSE_ROWS, self._budget) as (
            db,
            budget,
        ):
            if self._active._target.mode == "read_write":
                return working_rows.browse(
                    db,
                    budget,
                    _catalog(self._active.identity, db, budget),
                    request.table,
                    request.offset,
                    request.limit,
                )
            # A snapshot page always starts from the reviewed catalog. The
            # console slices retained rows; it never reruns the query to page.
            if (
                request.schema is None
                or request.schema.identity != self._active.identity
            ):
                raise SnapshotReadError("snapshot_stale")
            if (
                type(request.offset) is not int
                or request.offset != 0
                or type(request.limit) is not int
                or not 1 <= request.limit <= MAX_ROWS
            ):
                raise SnapshotReadError("snapshot_invalid")
            plan = compile_browse(native_catalog(request.schema), request.table)
            with _execution(db, Scope.READ, budget) as query:
                page = query(plan.sql, (min(MAX_ROWS, request.limit + 1), 0))
            result = page.as_query_result(page_size=request.limit)
            return RowPage(
                TableAccess(request.table, plan.stable_key),
                result,
                result.truncated,
            )

    def row(self, table: str, key: str) -> EditableRow:
        with self._active._transaction(TargetOperation.UPDATE_ROW, self._budget) as (
            db,
            budget,
        ):
            return working_rows.read_row(
                db, budget, _catalog(self._active.identity, db, budget), table, key
            )

    def update_row(self, patch: RowPatch) -> UpdateOutcome:
        with self._active._write_transaction(
            TargetOperation.UPDATE_ROW, self._budget
        ) as tx:
            catalog = _catalog(self._active.identity, tx.db, tx.budget)
            result = working_rows.update_row(
                tx.db,
                tx.budget,
                catalog,
                patch,
                on_started=tx.started,
            )
            tx.committing(result.row.row_digest)
            return result
