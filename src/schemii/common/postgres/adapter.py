"""PostgreSQL target operations using the application's existing gateway."""

from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from typing import ClassVar

from schemii.common.backends import TargetIdentity, TargetOperation, TargetResource
from schemii.common.connections.models import (
    PostgresConnectionProfile,
    ResolvedPostgresConnection,
)

from .console.execution import ConsoleQueryResult
from .errors import PostgresDriverUnavailableError
from .gateway import PostgresConsoleReadSession, PostgresGateway, quote_identifier
from .models import PostgresCatalog, PostgresConnectionTestResult, PostgresNamespace


class PostgresAdapter:
    """Bound only for the authorized use. The gateway owns all admission limits."""

    profile_type: ClassVar[type] = PostgresConnectionProfile
    resolved_type: ClassVar[type] = ResolvedPostgresConnection
    profile_version: ClassVar[int] = 1
    # New operations require an explicit opt-in, even on PostgreSQL.
    operations: ClassVar[frozenset[TargetOperation]] = frozenset(
        {
            TargetOperation.TEST_CONNECTION,
            TargetOperation.LIST_NAMESPACES,
            TargetOperation.INSPECT_CATALOG,
            TargetOperation.INSPECT_READABLE,
            TargetOperation.BROWSE_ROWS,
            TargetOperation.CONSOLE_READ,
            TargetOperation.EXPLAIN,
            TargetOperation.RAW_SESSION,
            TargetOperation.MIGRATION_REVIEW,
            TargetOperation.MIGRATION_APPLY,
            TargetOperation.BULK_IMPORT,
            TargetOperation.CSV_EXPORT,
            TargetOperation.MODEL_READ,
            TargetOperation.REPORT_READ,
            TargetOperation.REPORT_EXPORT,
            TargetOperation.AI_READ,
            TargetOperation.AI_WRITE,
            TargetOperation.ASSIGN_ROLE,
        }
    )

    def __init__(
        self, target: ResolvedPostgresConnection, gateway: PostgresGateway
    ) -> None:
        self._target = target
        self._postgres = gateway

    @property
    def identity(self) -> TargetIdentity:
        return self.identity_for(self._target)

    @staticmethod
    def identity_for(
        target: PostgresConnectionProfile | ResolvedPostgresConnection,
    ) -> TargetIdentity:
        return TargetIdentity(
            resource=TargetResource(
                "postgresql", (target.host, target.port, target.database)
            ),
            owner_id=target.owner_id,
            profile_id=target.id,
            revision=target.revision,
            role=target.username,
        )

    def _gateway(self, operation: str) -> PostgresGateway:
        if not callable(getattr(self._postgres, operation, None)):
            raise PostgresDriverUnavailableError()
        return self._postgres

    def test_connection(self) -> PostgresConnectionTestResult:
        return self._gateway("test_connection").test_connection(self._target)

    def list_namespaces(self) -> tuple[PostgresNamespace, ...]:
        return self._gateway("list_namespaces").list_namespaces(self._target)

    def inspect_catalog(self, namespace: str) -> PostgresCatalog:
        return self._gateway("introspect").introspect(self._target, namespace)

    def inspect_readable(
        self, namespace: str
    ) -> tuple[PostgresCatalog, set[tuple[str, str]]]:
        """Keep the grant mask paired with its full, same-snapshot catalog."""
        return self._gateway("introspect_readable").introspect_readable(
            self._target, namespace
        )

    quote_identifier = staticmethod(quote_identifier)

    def execute_read(
        self,
        namespace: str,
        statements: Sequence[str],
        *,
        on_started: Callable[[int], bool],
    ) -> tuple[ConsoleQueryResult, ...]:
        return self._gateway("execute_console").execute_console(
            self._target, namespace, statements, on_started=on_started
        )

    @contextmanager
    def open_read(
        self,
        namespace: str,
        statements: Sequence[str],
        *,
        on_started: Callable[[int], bool],
        page_memory_bytes: int,
    ) -> Iterator[PostgresConsoleReadSession]:
        session = self._gateway("open_console_read_session").open_console_read_session(
            self._target,
            namespace,
            statements,
            on_started=on_started,
            page_memory_bytes=page_memory_bytes,
        )
        try:
            yield session
        finally:
            session.close()
