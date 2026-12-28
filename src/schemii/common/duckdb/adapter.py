"""DuckDB reads bound to one actor, grant, operation and immutable file."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import TYPE_CHECKING, NoReturn

from schemii.common.backends import TargetIdentity, TargetOperation as Op
from schemii.common.backends.adapter import ConnectionTest, Namespace, RetainedRead
from schemii.common.backends.budgets import ReadBudget
from schemii.common.backends.files import SnapshotReadError
from schemii.common.backends.results import (
    BrowseRequest,
    EditableRow,
    QueryResult,
    RowPage,
    RowPatch,
    Statement,
    UpdateOutcome,
)
from schemii.common.backends.schema import ReadableSchema, SchemaModel
from schemii.common.connections.admission import attached
from schemii.common.connections.models import ResolvedManagedFile
from schemii.common.connections.operations import (
    OperationScope,
    TargetChangedError,
    require_operation,
)
from schemii.common.connections.policy import ConnectionTargetForbiddenError

from . import catalog, execution
from .dialect import DuckDBDialect
from .rows import Allowance
from .storage import identity_for

if TYPE_CHECKING:
    from duckdb import DuckDBPyConnection

    from .storage import DuckFiles


_READS = frozenset({Op.CONSOLE_READ, Op.MODEL_READ, Op.REPORT_READ, Op.REPORT_EXPORT})
OPERATIONS = _READS | {
    Op.ASSIGN_ROLE,
    Op.TEST_CONNECTION,
    Op.LIST_NAMESPACES,
    Op.INSPECT_CATALOG,
    Op.INSPECT_READABLE,
    Op.BROWSE_ROWS,
    Op.CSV_EXPORT,
    Op.AI_READ,
}


def _unsupported() -> NoReturn:
    raise ConnectionTargetForbiddenError(
        "The requested operation is not supported by this database.",
        code="target_operation_unsupported",
    )


class DuckDBAdapter:
    operations = OPERATIONS

    def __init__(
        self, target: ResolvedManagedFile, files: DuckFiles, scope: OperationScope
    ) -> None:
        self._target = target
        self._files = files
        self._scope = scope
        self._budget = ReadBudget.start(scope.deadline, scope.cancel)
        self.dialect = DuckDBDialect()
        require_operation(
            scope.binding.product, scope.operation, OPERATIONS, managed=True
        )
        if not scope.binding.actor_id or scope.binding.identity != identity_for(target):
            raise TargetChangedError()

    @property
    def identity(self) -> TargetIdentity:
        return self._scope.binding.identity

    @property
    def database(self) -> str:
        return self._target.database

    def confirm(self) -> None:
        """The file and its original grant must both survive admission and delivery."""
        self._budget.check()
        self._files.validate(self._target, self._scope.binding.actor_id, self._budget)
        self._scope.recheck()
        self._budget.check()

    @contextmanager
    def _transaction(
        self, operation: Op, budget: ReadBudget
    ) -> Iterator[tuple[DuckDBPyConnection, ReadBudget]]:
        budget.check()
        binding = self._scope.require(operation)
        with (
            attached(self._scope.permits, binding),
            self._files.connect(self._target, binding.actor_id, budget) as connection,
            execution.transaction(connection, budget) as query,
        ):
            yield connection, query
        # The file lease checks that the same publication is still current.
        self._scope.recheck()
        budget.check()

    def _probe(self, operation: Op) -> str:
        with self._transaction(operation, self._budget) as (connection, budget):
            budget.check()
            row = connection.execute("SELECT version()").fetchone()
            if not row or type(row[0]) is not str:
                raise SnapshotReadError("snapshot_invalid")
            return row[0]

    def test_connection(self) -> ConnectionTest:
        return ConnectionTest(self.database, self._probe(Op.TEST_CONNECTION))

    def validate_grant(self) -> None:
        self._probe(Op.ASSIGN_ROLE)

    def list_namespaces(self) -> tuple[Namespace, ...]:
        self._probe(Op.LIST_NAMESPACES)
        return (Namespace(self.dialect.namespace),)

    @contextmanager
    def session(
        self, namespace: str, *, limits: object | None = None
    ) -> Iterator[DuckDBSession]:
        if type(namespace) is not str or namespace != self.dialect.namespace:
            _unsupported()
        budget = self._budget
        if limits is not None:
            if type(limits) is not ReadBudget or limits.cancel is not budget.cancel:
                _unsupported()
            child = ReadBudget.start(limits.deadline, budget.cancel)
            if child.deadline < budget.deadline:
                budget = child
        budget.check()
        self._scope.recheck()
        session = DuckDBSession(self, budget)
        try:
            yield session
        finally:
            session._closed = True


class DuckDBSession:
    def __init__(self, adapter: DuckDBAdapter, budget: ReadBudget) -> None:
        self._adapter = adapter
        self._budget = budget
        self._closed = False

    @property
    def _active(self) -> DuckDBAdapter:
        if self._closed:
            raise TargetChangedError()
        self._budget.check()
        return self._adapter

    def cancel(self) -> None:
        if not self._closed:
            self._budget.cancel.cancel()

    def inspect_catalog(self) -> SchemaModel:
        adapter = self._active
        with adapter._transaction(Op.INSPECT_CATALOG, self._budget) as (db, budget):
            return catalog.inspect(db, adapter.identity, budget)

    def inspect_readable(self) -> ReadableSchema:
        adapter = self._active
        with adapter._transaction(Op.INSPECT_READABLE, self._budget) as (db, budget):
            return catalog.readable(catalog.inspect(db, adapter.identity, budget))

    def browse(self, request: BrowseRequest) -> RowPage:
        adapter = self._active
        with adapter._transaction(Op.BROWSE_ROWS, self._budget) as (db, budget):
            schema = catalog.inspect(db, adapter.identity, budget)
            return catalog.browse(db, schema, request, budget)

    def _authorize(self, statements: tuple[Statement, ...], *, retained: bool) -> Op:
        scope = self._active._scope
        if scope.operation not in _READS:
            scope.require(*_READS)
        if (
            scope.operation is Op.MODEL_READ
            and not scope.permissions.allow_analytics
            or scope.operation is Op.REPORT_EXPORT
            and not retained
        ):
            _unsupported()
        execution.validate(statements, scope.operation)
        return scope.operation

    def _read(
        self, statements: tuple[Statement, ...], operation: Op, allowance: Allowance
    ) -> tuple[QueryResult, ...]:
        adapter = self._active
        with adapter._transaction(operation, self._budget) as (db, budget):
            return execution.execute(db, adapter._scope, statements, budget, allowance)

    def execute(self, statements: tuple[Statement, ...]) -> tuple[QueryResult, ...]:
        operation = self._authorize(statements, retained=False)
        return self._read(
            statements, operation, Allowance(preview=operation is Op.REPORT_READ)
        )

    def open_read(
        self,
        statements: tuple[Statement, ...],
        *,
        page_memory_bytes: int,
        on_started: Callable[[RetainedRead], bool] | None = None,
        explain_analyze: bool | None = None,
    ) -> RetainedRead:
        from .retained import open_read

        if explain_analyze is not None:
            _unsupported()
        operation = self._authorize(statements, retained=True)
        return open_read(self, operation, statements, page_memory_bytes, on_started)

    def row(self, table: str, key: str) -> EditableRow:
        _unsupported()

    def update_row(self, patch: RowPatch) -> UpdateOutcome:
        _unsupported()

    def explain(self, statement: Statement, *, analyze: bool = False) -> QueryResult:
        _unsupported()
