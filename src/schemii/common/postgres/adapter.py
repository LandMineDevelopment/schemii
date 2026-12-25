"""PostgreSQL adapter and synchronous operation-bound sessions."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace
from typing import NoReturn

from pydantic import BaseModel

from schemii.common.backends import (
    BackendUnavailableError,
    TargetIdentity,
    TargetOperation as Op,
    TargetResource,
)
from schemii.common.backends.adapter import ConnectionTest, Namespace
from schemii.common.backends.errors import CatalogValidationError
from schemii.common.backends.results import (
    BrowseRequest,
    RowPage,
    RowPatch,
    Statement,
    TableAccess,
)
from schemii.common.backends.schema import ReadableSchema, SchemaModel
from schemii.common.connections.models import (
    PostgresConnectionProfile,
    ResolvedPostgresConnection,
)
from schemii.common.connections.operations import OperationScope, TargetChangedError
from schemii.common.connections.policy import ConnectionTargetForbiddenError

from .admission import PostgresRuntime, cancellation, operation
from .codec import normalize
from .console.session import ConsoleSession
from .ddl.session import PostgresDDL
from .dialect import PostgresDialect
from .gateway import PsycopgPostgresGateway, quote_identifier


def identity_for(target: BaseModel) -> TargetIdentity:
    if not isinstance(target, (PostgresConnectionProfile, ResolvedPostgresConnection)):
        raise BackendUnavailableError()
    return TargetIdentity(
        resource=TargetResource(
            "postgresql", (target.host, target.port, target.database)
        ),
        owner_id=target.owner_id,
        profile_id=target.id,
        revision=target.revision,
        role=target.username,
    )


class PostgresAdapter:
    operations = frozenset(
        {
            Op.TEST_CONNECTION,
            Op.LIST_NAMESPACES,
            Op.INSPECT_CATALOG,
            Op.INSPECT_READABLE,
            Op.BROWSE_ROWS,
            Op.CONSOLE_READ,
            Op.EXPLAIN,
            Op.RAW_SESSION,
            Op.MIGRATION_REVIEW,
            Op.MIGRATION_APPLY,
            Op.BULK_IMPORT,
            Op.CSV_EXPORT,
            Op.MODEL_READ,
            Op.REPORT_READ,
            Op.REPORT_EXPORT,
            Op.AI_READ,
            Op.AI_WRITE,
            Op.ASSIGN_ROLE,
        }
    )
    dialect = PostgresDialect()

    def __init__(
        self,
        target: ResolvedPostgresConnection,
        scope: OperationScope,
        runtime: PostgresRuntime,
    ) -> None:
        self._target = target
        self._scope = scope
        self._runtime = runtime
        self.identity = identity_for(target)
        self.database = target.database

    def test_connection(self) -> ConnectionTest:
        self._scope.require(Op.TEST_CONNECTION)
        with operation(self._scope) as scope:
            result = PsycopgPostgresGateway(self._runtime, scope).test_connection(
                self._target
            )
            scope.recheck()
            return result

    def validate_grant(self) -> None:
        # A grant references a saved profile. It never opens a target connection.
        self._scope.require(Op.ASSIGN_ROLE)

    def list_namespaces(self) -> tuple[Namespace, ...]:
        self._scope.require(Op.LIST_NAMESPACES)
        with operation(self._scope) as scope:
            result = PsycopgPostgresGateway(self._runtime, scope).list_namespaces(
                self._target
            )
            scope.recheck()
            return result

    @contextmanager
    def session(
        self, namespace: str, *, limits: object | None = None
    ) -> Iterator[PostgresSession]:
        with operation(self._scope) as scope:
            gateway = PsycopgPostgresGateway(self._runtime, scope)
            try:
                yield PostgresSession(self._target, gateway, namespace)
            finally:
                # Detaching transfers lifetime to the execution record. An
                # abandoned transaction or failed acquisition remains ours.
                active = gateway.active
                if active is not None:
                    active.close()


def _unsupported_edit() -> NoReturn:
    raise ConnectionTargetForbiddenError(
        "Row editing is unavailable on this target.",
        code="target_operation_unsupported",
    )


class PostgresSession(ConsoleSession, PostgresDDL):
    def __init__(
        self,
        target: ResolvedPostgresConnection,
        gateway: PsycopgPostgresGateway,
        namespace: str,
    ) -> None:
        self._target = target
        self._gateway = gateway
        self._scope = gateway.scope
        self._namespace = gateway._validated_namespace(namespace)

    def inspect_catalog(self) -> SchemaModel:
        binding = self._scope.require(Op.INSPECT_CATALOG, Op.MIGRATION_REVIEW)
        if self._scope.operation is Op.MIGRATION_REVIEW:
            return self._inspect_ddl_catalog(binding)
        native = self._gateway.introspect(self._target, self._namespace)
        schema = normalize(native, identity=binding.identity)
        self._scope.recheck()
        return schema

    def inspect_readable(self) -> ReadableSchema:
        binding = self._scope.require(Op.INSPECT_READABLE)
        native, allowed = self._gateway.introspect_readable(
            self._target, self._namespace
        )
        schema = normalize(native, identity=binding.identity)
        result = ReadableSchema(schema=schema, allowed_columns=frozenset(allowed))
        self._scope.recheck()
        return result

    def browse(self, request: BrowseRequest) -> RowPage:
        binding = self._scope.require(Op.BROWSE_ROWS)
        schema = request.schema
        if schema is not None:
            if (
                schema.identity != binding.identity
                or schema.namespace != self._namespace
            ):
                raise TargetChangedError()
            if not any(
                item.name == request.table
                for item in (*schema.tables, *schema.views, *schema.materialized_views)
            ):
                raise CatalogValidationError()
        self._gateway._validated_table_names((request.table,))
        if type(request.limit) is not int or request.limit < 1:
            raise ValueError("A page requires a positive row limit")
        table = f"{quote_identifier(self._namespace)}.{quote_identifier(request.table)}"
        query = PostgresDialect.paginate(
            f"SELECT * FROM {table}", request.limit + 1, request.offset
        )
        (result,) = self._execute_read((Statement(query),))
        has_more = result.truncated or len(result.rows) > request.limit
        page = RowPage(
            TableAccess(request.table, stable_key=False),
            replace(result, rows=result.rows[: request.limit], truncated=has_more),
            has_more,
        )
        self._scope.recheck()
        return page

    def row(self, table: str, key: str) -> NoReturn:
        _unsupported_edit()

    def update_row(self, patch: RowPatch) -> NoReturn:
        _unsupported_edit()

    def cancel(self) -> None:
        cancellation(self._scope).cancel()
