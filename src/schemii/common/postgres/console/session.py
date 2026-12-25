"""Scoped PostgreSQL sessions for managed reads and optional console operations."""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING

from schemii.common.backends import TargetOperation as Op
from schemii.common.backends.console import ConsoleStatementValidationError
from schemii.common.backends.results import QueryResult, Statement
from schemii.common.connections.models import ResolvedPostgresConnection
from schemii.common.connections.operations import OperationScope

from ..query_plans import build_explain_sql, query_authorities
from .execution import validate_read_only_statements
from .gateway import RetainedRead
from .incremental import execute_console_statements
from .raw import RawSession
from .transaction import BulkTransaction, ManagedTransaction

if TYPE_CHECKING:
    from ..gateway import PsycopgPostgresGateway

_READ = (Op.CONSOLE_READ, Op.MODEL_READ, Op.REPORT_READ, Op.REPORT_EXPORT, Op.EXPLAIN)


class ConsoleSession:
    _scope: OperationScope
    _gateway: PsycopgPostgresGateway
    _target: ResolvedPostgresConnection
    _namespace: str

    def _prepare(self, *, retained: bool, write: bool = False):
        gateway = self._gateway
        lease = gateway._connect(self._target, retained=retained)
        try:
            if write:
                gateway._begin_console_write(lease)
            elif retained:
                gateway._begin_read_only(
                    lease,
                    repeatable_read=True,
                    idle_timeout_ms=gateway._console_idle_transaction_timeout_ms,
                )
                gateway._execute_statement(
                    lease, "SET LOCAL cursor_tuple_fraction = 0.0001"
                )
            else:
                gateway._begin_read_only(lease, repeatable_read=True)
            gateway._set_console_namespace(lease, self._namespace)
            row = gateway._one(
                gateway._execute_rows(
                    lease, "SELECT pg_catalog.current_database() AS database"
                )
            )
            gateway._require_database(row, self._target.database)
            lease.check_access()
            return lease
        except BaseException:
            lease.close()
            raise

    def _validate(self, statements: tuple[Statement, ...]) -> bool:
        # Each Statement has its own parameter tuple. Never split it across
        # unrelated commands or let a later command escape plan authorization.
        validated = validate_read_only_statements(
            [item.sql for item in statements],
            statement_limit=self._gateway._maximum_console_statements,
        )
        if len(validated) != len(statements):
            raise ConsoleStatementValidationError(
                "console_single_statement",
                "Submit one command per statement.",
                0,
            )
        kinds = {kind for sql in validated for kind in query_authorities(sql)}
        if self._scope.operation is Op.EXPLAIN:
            if "read" in kinds:
                raise ConsoleStatementValidationError(
                    "console_explain_required",
                    "Expected a query plan request.",
                    0,
                )
            return False
        if kinds - {"read"}:
            self._scope.require_also(Op.EXPLAIN)
            return True
        return False

    def execute(self, statements: tuple[Statement, ...]) -> tuple[QueryResult, ...]:
        self._scope.require(*_READ)
        return self._execute_read(statements)

    def _execute_read(
        self, statements: tuple[Statement, ...]
    ) -> tuple[QueryResult, ...]:
        also_explain = self._validate(statements)
        lease = self._prepare(retained=False)

        def check():
            if also_explain:
                self._scope.require_also(Op.EXPLAIN)
            lease.check_access()

        try:
            return execute_console_statements(
                lease,
                statements,
                check=check,
                maximum_result_bytes=self._gateway._console_page_memory_bytes,
                maximum_cell_bytes=self._gateway._console_maximum_cell_bytes,
            )
        finally:
            self._gateway._cleanup(lease)

    def explain(self, statement: Statement, *, analyze: bool = False) -> QueryResult:
        self._scope.require(Op.EXPLAIN)
        query = Statement(
            build_explain_sql(statement.sql, analyze), statement.parameters
        )
        return self._execute_read((query,))[0]

    def open_read(
        self,
        statements: tuple[Statement, ...],
        *,
        page_memory_bytes: int,
        on_started: Callable[[RetainedRead], bool] | None = None,
    ) -> RetainedRead:
        self._scope.require(*_READ)
        also_explain = self._validate(statements)
        if type(page_memory_bytes) is not int or page_memory_bytes <= 0:
            raise ValueError("A result page needs a positive byte limit")
        lease = self._prepare(retained=True)
        read = RetainedRead(
            lease,
            self,
            min(page_memory_bytes, self._gateway._console_page_memory_bytes),
            also_explain=also_explain,
        )
        try:
            read._prepare(self, statements, on_started)
            return read
        except BaseException:
            read.close()
            raise

    def open_transaction(self) -> ManagedTransaction:
        self._scope.require(Op.RAW_SESSION)
        lease = self._prepare(retained=True, write=True)
        try:
            transaction = ManagedTransaction(lease, self)
            lease.detach()
            return transaction
        except BaseException:
            lease.close()
            raise

    def bulk_transaction(self) -> BulkTransaction:
        self._scope.require(Op.BULK_IMPORT)
        return BulkTransaction(self._prepare(retained=True, write=True), self._gateway)

    def raw(self, autocommit: bool, *, row_limit: int, byte_limit: int) -> RawSession:
        self._scope.require(Op.RAW_SESSION)
        lease = self._gateway._connect(self._target, retained=True)
        try:
            raw = RawSession(
                lease,
                self,
                autocommit=autocommit,
                row_limit=row_limit,
                byte_limit=min(byte_limit, self._gateway._console_page_memory_bytes),
            )
            lease.check_access()
            lease.detach()
            return raw
        except BaseException:
            lease.close()
            raise
