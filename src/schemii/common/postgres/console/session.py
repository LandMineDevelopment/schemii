"""Scoped PostgreSQL sessions for managed reads and optional console operations."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING

from schemii.common.backends import TargetOperation as Op
from schemii.common.backends.adapter import BulkEvidence, BulkOutcome
from schemii.common.backends.console import ConsoleStatementValidationError
from schemii.common.backends.results import QueryResult, Statement
from schemii.common.connections.models import ResolvedPostgresConnection
from schemii.common.connections.operations import OperationScope, TargetChangedError
from schemii.common.connections.policy import ConnectionTargetForbiddenError

from ..dialect import PostgresDialect
from ..query_plans import build_explain_sql, query_authorities
from ..transactions import bulk_identity, current_transaction, identity_token, transaction_status
from .execution import validate_read_only_statements
from .gateway import RetainedRead
from .incremental import execute_console_statements
from .raw import RawSession
from .transaction import BulkTransaction, ManagedTransaction

if TYPE_CHECKING:
    from ..gateway import PsycopgPostgresGateway

_ANALYTICS = (Op.MODEL_READ, Op.REPORT_READ, Op.REPORT_EXPORT)
_READ = (Op.CONSOLE_READ, *_ANALYTICS)


@dataclass(frozen=True, slots=True)
class _Read:
    statements: tuple[Statement, ...]
    explain: bool
    catalog_fingerprint: str | None


def _analytics_catalog(statements: tuple[Statement, ...]) -> str:
    fingerprint = statements[0].catalog_fingerprint
    if not fingerprint or any(
        item.purpose != "analytics"
        or item.engine != PostgresDialect.engine
        or item.dialect_version != PostgresDialect.version
        or item.catalog_fingerprint != fingerprint
        for item in statements
    ):
        raise ConnectionTargetForbiddenError(
            "A compiled query for this source is required.",
            code="target_operation_forbidden",
        )
    return fingerprint


class ConsoleSession:
    _scope: OperationScope
    _gateway: PsycopgPostgresGateway
    _target: ResolvedPostgresConnection
    _namespace: str

    def _prepare(
        self, *, retained: bool, write: bool = False, catalog_fingerprint: str | None = None
    ):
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
            if catalog_fingerprint is not None:
                # Same transaction as the portals. Inspect before changing
                # search_path so catalog expressions match the planner's view.
                catalog = gateway._introspect_connection(lease, self._target, self._namespace)
                if catalog.fingerprint != catalog_fingerprint:
                    raise TargetChangedError()
            else:
                row = gateway._one(
                    gateway._execute_rows(
                        lease, "SELECT pg_catalog.current_database() AS database"
                    )
                )
                gateway._require_database(row, self._target.database)
            gateway._set_console_namespace(lease, self._namespace)
            lease.check_access()
            return lease
        except BaseException:
            lease.close()
            raise

    def _validate_script(self, statements: tuple[Statement, ...]) -> bool:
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
        kinds = {kind for item in statements for kind in query_authorities(item.sql)}
        if self._scope.operation is Op.EXPLAIN and "read" in kinds:
            raise ConsoleStatementValidationError(
                "console_explain_required", "Expected a query plan request.", 0,
            )
        return bool(kinds - {"read"})

    def _validate(
        self, statements: tuple[Statement, ...], explain_analyze: bool | None
    ) -> _Read:
        if type(statements) is not tuple or any(type(item) is not Statement for item in statements):
            raise ConsoleStatementValidationError(
                "console_statement_invalid", "Expected immutable SQL statements.", 0,
            )
        if explain_analyze is not None and len(statements) != 1:
            raise ConsoleStatementValidationError(
                "explain_single_query_required", "Select exactly one query to explain.", 0,
            )
        explain = explain_analyze is not None or self._validate_script(statements)
        origin = self._scope.require_explain() if explain else self._scope.operation
        fingerprint = _analytics_catalog(statements) if origin in _ANALYTICS else None
        if explain_analyze is not None:
            # The original must pass the product's checks before we wrap its
            # SQL. Keep native positional parameters, never a display string.
            (statement,) = statements
            sql = build_explain_sql(statement.sql, explain_analyze)
            statements = (Statement(sql, statement.parameters),)
        return _Read(statements, explain, fingerprint)

    def execute(self, statements: tuple[Statement, ...]) -> tuple[QueryResult, ...]:
        self._scope.require(*_READ, Op.EXPLAIN)
        return self._execute_read(statements)

    def _execute_read(
        self, statements: tuple[Statement, ...], *, explain_analyze: bool | None = None
    ) -> tuple[QueryResult, ...]:
        read = self._validate(statements, explain_analyze)
        lease = self._prepare(retained=False, catalog_fingerprint=read.catalog_fingerprint)

        def check():
            lease.check_access()
            if read.explain:
                self._scope.require_explain()

        try:
            results = execute_console_statements(
                lease,
                read.statements,
                check=check,
                maximum_result_bytes=self._gateway._console_page_memory_bytes,
                maximum_cell_bytes=self._gateway._console_maximum_cell_bytes,
            )
        finally:
            self._gateway._cleanup(lease)
        if read.explain:
            self._scope.require_explain()
        else:
            self._scope.recheck()
        return results

    def explain(self, statement: Statement, *, analyze: bool = False) -> QueryResult:
        self._scope.require(Op.CONSOLE_READ, Op.MODEL_READ, Op.EXPLAIN)
        if type(analyze) is not bool:
            raise ConsoleStatementValidationError(
                "explain_options_invalid", "Analyze must be true or false.", 0,
            )
        return self._execute_read((statement,), explain_analyze=analyze)[0]

    def open_read(
        self,
        statements: tuple[Statement, ...],
        *,
        page_memory_bytes: int,
        on_started: Callable[[RetainedRead], bool] | None = None,
        explain_analyze: bool | None = None,
    ) -> RetainedRead:
        self._scope.require(*_READ)
        batch = self._validate(statements, explain_analyze)
        if type(page_memory_bytes) is not int or page_memory_bytes <= 0:
            raise ValueError("A result page needs a positive byte limit")
        lease = self._prepare(retained=True, catalog_fingerprint=batch.catalog_fingerprint)
        read = RetainedRead(
            lease,
            self,
            min(page_memory_bytes, self._gateway._console_page_memory_bytes),
            also_explain=batch.explain,
        )
        try:
            read._prepare(self, batch.statements, on_started)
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

    def bulk_identity(self) -> str:
        self._scope.require(Op.BULK_IMPORT)
        lease = self._prepare(retained=False)
        try:
            identity = bulk_identity(self._gateway, lease, self._target.database)
            lease.check_access()
            return identity
        finally:
            self._gateway._cleanup(lease)

    def bulk_transaction(self, expected_identity: str) -> BulkTransaction:
        self._scope.require(Op.BULK_IMPORT)
        lease = self._prepare(retained=True, write=True)
        try:
            identity = bulk_identity(self._gateway, lease, self._target.database)
            if identity != expected_identity:
                raise TargetChangedError()
            evidence = BulkEvidence(identity, current_transaction(self._gateway, lease))
            lease.check_access()
            return BulkTransaction(lease, self._gateway, evidence)
        except BaseException:
            lease.close()
            raise

    def bulk_outcome(self, transaction_id: str) -> BulkOutcome:
        self._scope.require(Op.BULK_IMPORT)
        lease = self._prepare(retained=False)
        try:
            outcome = transaction_status(self._gateway, lease, self._target.database, transaction_id)
            lease.check_access()
            evidence = BulkEvidence(identity_token(outcome.target_identity), transaction_id)
            return BulkOutcome(evidence, outcome.status)
        finally:
            self._gateway._cleanup(lease)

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
