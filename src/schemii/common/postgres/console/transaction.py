"""PostgreSQL owns the transaction boundary. Products checkpoint durable outcomes."""

from __future__ import annotations

from schemii.common.backends import TargetOperation as Op
from schemii.common.backends.adapter import BulkEvidence
from schemii.common.backends.console import ConsoleStatementValidationError
from schemii.common.backends.errors import CommitUncertainError, QueryError
from schemii.common.backends.results import QueryResult, Statement

from ..query_plans import query_authorities
from .execution import validate_bulk, validate_transaction_statements
from .incremental import execute_console_statements
from .lease import RetainedLease


def _commit(lease) -> None:
    # Once sent, never reinterpret a missing acknowledgement as cancellation.
    try:
        lease.commit()
    except Exception:
        raise CommitUncertainError(migration=False) from None
    finally:
        lease.close()


def _rollback(lease) -> None:
    try:
        lease.rollback()
    except Exception:
        raise QueryError() from None
    finally:
        lease.close()


def _execute(lease, statements, gateway, check):
    return execute_console_statements(
        lease,
        statements,
        check=check,
        maximum_result_bytes=gateway._console_page_memory_bytes,
        maximum_cell_bytes=gateway._console_maximum_cell_bytes,
    )


class ManagedTransaction(RetainedLease):
    """A human-controlled managed transaction retained between requests."""

    def __init__(self, lease, session):
        super().__init__(lease, session, reentrant=True)

    def execute(
        self, statements: tuple[Statement, ...], *, session
    ) -> tuple[QueryResult, ...]:
        with self._using(session):
            script = validate_transaction_statements(
                [item.sql for item in statements],
                statement_limit=session._gateway._maximum_console_statements,
            )
            if script.terminal_action or len(script.statements) != len(statements):
                raise ConsoleStatementValidationError(
                    "console_transaction_control_blocked",
                    "Use individual statements and the transaction commit or rollback action.",
                    0,
                )
            also_explain = any(
                query_authorities(sql) != ("read",) for sql in script.statements
            )

            def check():
                self._lease.check_access()
                if also_explain:
                    session._scope.require_also(Op.EXPLAIN)
                self._check_cancelled(session)

            return _execute(self._lease, statements, session._gateway, check)

    def commit(self, *, session) -> None:
        with self._using(session):
            self._lease.check_access()
            with self._dispatch_lock:
                self._check_cancelled(session)
                self._closed = True
                _commit(self._lease)

    def rollback(self) -> None:
        with self._lock, self._dispatch_lock:
            if not self._closed:
                self._closed = True
                _rollback(self._lease)


class BulkTransaction:
    """A single attached batch. No raw, retained or COPY capabilities."""

    def __init__(self, lease, gateway, evidence: BulkEvidence):
        self._evidence = evidence
        self._lease = lease
        self._gateway = gateway
        self._closed = False
        self._commit_dispatched = False
        self._remaining = gateway._maximum_console_statements

    @property
    def evidence(self) -> BulkEvidence:
        return self._evidence

    @property
    def commit_dispatched(self) -> bool:
        return self._commit_dispatched

    def _check(self):
        if self._closed:
            raise QueryError()
        self._gateway.scope.require(Op.BULK_IMPORT)

    def execute(self, statements: tuple[Statement, ...]) -> tuple[QueryResult, ...]:
        self._check()
        for item in statements:
            commands = validate_bulk(item.sql, statement_limit=self._remaining)
            if len(commands) != 1:
                raise ConsoleStatementValidationError(
                    "bulk_single_statement",
                    "Submit one statement at a time.",
                    0,
                )
            self._remaining -= 1
        return _execute(self._lease, statements, self._gateway, self._check)

    def commit(self) -> None:
        # This is deliberately after the product's potentially blocking
        # 'committing' checkpoint. A refusal still permits a proven rollback.
        self._check()
        self._commit_dispatched = True
        self._closed = True
        _commit(self._lease)

    def rollback(self) -> None:
        if not self._closed:
            self._closed = True
            _rollback(self._lease)

    def close(self) -> None:
        if not self._closed:
            self._closed = True
            self._lease.close()
