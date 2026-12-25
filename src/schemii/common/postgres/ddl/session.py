"""PostgreSQL review, apply and recovery on an authorized target session."""

from __future__ import annotations

from typing import Any, Callable

from schemii.common.backends import TargetOperation
from schemii.common.backends.ddl import (
    ColumnTypeConversion,
    DDLPlan,
    DDLPlanningError,
    DDLRequest,
    DDLResult,
    MigrationColumnOrderRebuild,
    MigrationWarning,
    TransactionEvidence,
)
from schemii.common.backends.errors import (
    CatalogValidationError,
    CommitUncertainError,
    GatewayError,
    MigrationExecutionError,
    MigrationPreconditionError,
    MigrationStaleError,
    TransactionStatusError,
)
from schemii.common.backends.schema import SchemaModel
from schemii.common.connections.models import ResolvedPostgresConnection
from schemii.common.connections.operations import (
    OperationScope,
    TargetBinding,
    TargetChangedError,
)

from ..codec import normalize
from ..gateway import (
    IDLE_TRANSACTION_TIMEOUT_MS,
    ColumnConversionBatch,
    PsycopgPostgresGateway,
    quote_identifier,
)
from .compiler import compile_migration_steps
from .conversions import compile_conversion, conversion_candidates
from .identity import physical_identity
from .rebuilds import column_order_differences
from .tables import tables_requiring_empty_for_required_columns
from .type_changes import classify_type_change


class PostgresDDL:
    """DDL capabilities of a PostgreSQL session. No raw lease leaves this scope."""

    _scope: OperationScope
    _gateway: PsycopgPostgresGateway
    _namespace: str
    _target: ResolvedPostgresConnection
    _review: tuple[str, dict[str, Any]] | None = None

    def _inspect_ddl_catalog(self, binding: TargetBinding) -> SchemaModel:
        """Read the catalog and physical identity on the very same connection."""
        self._review = None
        gateway = self._gateway
        snapshot = gateway._catalog_snapshot(self._target, self._namespace)
        with snapshot as (lease, native):
            identity = physical_identity(gateway, lease, self._target.database)
        schema = normalize(native, identity=binding.identity)
        self._scope.recheck()
        self._review = schema.fingerprint, identity
        return schema

    def plan_ddl(self, request: DDLRequest) -> DDLPlan:
        binding = self._scope.require(TargetOperation.MIGRATION_REVIEW)
        if (
            request.catalog.identity != binding.identity
            or request.catalog.namespace != self._namespace
            or request.catalog.database != self._target.database
        ):
            raise TargetChangedError()
        if self._review is None:
            self._inspect_ddl_catalog(binding)
        review = self._review
        if review is None or review[0] != request.catalog.fingerprint:
            raise TargetChangedError()
        order_differences = column_order_differences(
            self._namespace,
            request.live,
            request.desired,
        )
        required_empty_tables = tables_requiring_empty_for_required_columns(
            request.live,
            request.desired,
        )
        empty_tables: frozenset[str] = frozenset()
        inspected_table_names = frozenset(
            {
                *required_empty_tables,
                *(item.table_name for item in order_differences),
            }
        )
        rebuild_blockers: dict[str, tuple[str, ...]] = {}
        if inspected_table_names:
            try:
                emptiness = self._gateway.table_emptiness(
                    self._target,
                    self._namespace,
                    tuple(inspected_table_names),
                )
                empty_tables = frozenset(
                    name for name, is_empty in emptiness.items() if is_empty
                )
                rebuild_safety_names = tuple(
                    item.table_name
                    for item in order_differences
                    if not item.blocking_reasons
                )
                if rebuild_safety_names:
                    self._scope.recheck()
                    rebuild_blockers = self._gateway.table_column_rebuild_blockers(
                        self._target,
                        self._namespace,
                        rebuild_safety_names,
                    )
            except GatewayError as error:
                raise DDLPlanningError(
                    "postgres_emptiness_check_failed", str(error), retryable=True
                ) from error

        requested_rebuild_ids = (
            set(request.rebuild_table_ids)
            if request.rebuild_table_ids is not None
            else {
                item.table_id
                for item in order_differences
                if item.table_name in empty_tables
                and not item.blocking_reasons
                and not rebuild_blockers.get(item.table_name)
            }
        )
        known_rebuild_ids = {item.table_id for item in order_differences}
        invalid_rebuild_ids = sorted(requested_rebuild_ids - known_rebuild_ids)
        order_rebuilds: list[MigrationColumnOrderRebuild] = []
        eligible_rebuild_ids: set[str] = set()
        populated_rebuild_ids: set[str] = set()
        selected_rebuild_blockers: list[MigrationWarning] = []
        for difference in order_differences:
            reasons = [
                *difference.blocking_reasons,
                *rebuild_blockers.get(difference.table_name, ()),
            ]
            selected = difference.table_id in requested_rebuild_ids
            eligible = not reasons
            contains_data = difference.table_name not in empty_tables
            order_rebuilds.append(
                MigrationColumnOrderRebuild(
                    table_id=difference.table_id,
                    table_name=difference.table_name,
                    current_order=list(difference.current_order),
                    desired_order=list(difference.desired_order),
                    selected=selected,
                    eligible=eligible,
                    contains_data=contains_data,
                    blocking_reasons=list(reasons),
                )
            )
            if selected and eligible:
                eligible_rebuild_ids.add(difference.table_id)
                if contains_data:
                    populated_rebuild_ids.add(difference.table_id)
            elif selected:
                selected_rebuild_blockers.append(
                    MigrationWarning(
                        code="physical_column_order_rebuild_blocked",
                        message=(
                            f"PostgreSQL column order for {difference.table_name} cannot be rebuilt: "
                            + " ".join(reasons)
                        ),
                        object_path=f"tables.{difference.table_name}.column_order",
                    )
                )
        for table_id in invalid_rebuild_ids:
            selected_rebuild_blockers.append(
                MigrationWarning(
                    code="physical_column_order_not_available",
                    message="The requested table no longer has a physical column-order difference.",
                    object_path=f"tables.{table_id}.column_order",
                )
            )
        selected_empty_rebuild_names = {
            item.table_name
            for item in order_rebuilds
            if item.selected and item.eligible and not item.contains_data
        }
        required_empty_preconditions = frozenset(
            {
                *(required_empty_tables & empty_tables),
                *selected_empty_rebuild_names,
            }
        )
        conversion_reviews = []
        pending_conversions = []
        choices = {choice.column_id: choice for choice in request.conversions}
        for before, after, old, new in conversion_candidates(
            request.live, request.desired
        ):
            choice = choices.pop(new.id, None)
            validation_error = None
            if choice:
                try:
                    compiled = compile_conversion(
                        self._namespace, before, after, old, new, choice
                    )
                except ValueError as error:
                    validation_error = str(error)
                else:
                    pending_conversions.append(compiled)
                    conversion_reviews.append(compiled.review)
                    continue
            conversion_reviews.append(
                ColumnTypeConversion(
                    column_id=new.id,
                    table_id=after.id,
                    table_name=after.name,
                    column_name=new.name,
                    source_type=old.data_type,
                    target_type=new.data_type,
                    reason=classify_type_change(old.data_type, new.data_type).reason,
                    default_expression=f"{quote_identifier(new.name)}::{new.data_type}",
                    strategy=choice.strategy if choice else None,
                    expression=choice.expression if choice else None,
                    validation_error=validation_error,
                )
            )
        if choices:
            raise DDLPlanningError(
                "column_conversion_changed",
                "A selected column no longer requires conversion. Refresh the review.",
            )

        conversions = {}
        try:
            with ColumnConversionBatch() as batch:
                for compiled in pending_conversions:
                    self._scope.recheck()
                    compiled.review.validation_error = (
                        self._gateway.validate_column_conversion(
                            self._target,
                            compiled.validation_sql,
                            batch=batch,
                        )
                    )
                    if not compiled.review.validation_error:
                        conversions[compiled.review.column_id] = compiled
        except GatewayError as error:
            raise DDLPlanningError(
                "conversion_validation_unavailable", str(error), retryable=True
            ) from error
        conversion_blockers = [
            MigrationWarning(
                code="column_type_conversion_invalid",
                message=review.validation_error,
                object_path=f"tables.{review.table_name}.columns.{review.column_name}",
            )
            for review in conversion_reviews
            if review.validation_error
        ]
        steps, compiler_blockers = compile_migration_steps(
            self._namespace,
            request.live,
            request.desired,
            empty_tables=empty_tables,
            rebuild_table_ids=eligible_rebuild_ids,
            populated_rebuild_table_ids=populated_rebuild_ids,
            column_type_conversions=conversions,
            order_differences=order_differences,
        )
        self._scope.recheck()
        return DDLPlan(
            binding=binding,
            target_identity=review[1].copy(),
            namespace=self._namespace,
            catalog_fingerprint=request.catalog.fingerprint,
            live=request.live,
            desired=request.desired,
            steps=tuple(steps),
            conversions=tuple(conversion_reviews),
            rebuilds=tuple(order_rebuilds),
            required_empty_tables=tuple(sorted(required_empty_preconditions)),
            rebuild_table_ids=tuple(sorted(eligible_rebuild_ids)),
            blockers=(
                *compiler_blockers,
                *conversion_blockers,
                *selected_rebuild_blockers,
            ),
        )

    def apply_ddl(
        self,
        plan: DDLPlan,
        on_started: Callable[[str, dict[str, Any]], None],
        on_intended: Callable[[SchemaModel], None],
    ) -> DDLResult:
        """Validate and apply one immutable server plan in one target transaction."""

        binding = self._scope.require(TargetOperation.MIGRATION_APPLY)
        if type(plan) is not DDLPlan or plan.namespace != self._namespace:
            raise TargetChangedError()
        binding.require_current(plan.binding)
        if plan.blockers or any(
            item.validation_error or not item.strategy for item in plan.conversions
        ):
            raise CatalogValidationError()
        tables = {table.id: table.name for table in plan.live.tables}
        conversions = {item.table_id for item in plan.conversions}
        rebuilds = {
            item.table_id: item.table_name for item in plan.rebuilds if item.selected
        }
        if (
            set(plan.rebuild_table_ids) != rebuilds.keys()
            or any(tables.get(key) != name for key, name in rebuilds.items())
            or not conversions.issubset(tables)
        ):
            raise CatalogValidationError()
        gateway = self._gateway
        namespace = gateway._validated_namespace(self._namespace)
        empty_preconditions = gateway._validated_table_names(plan.required_empty_tables)
        conversion_locks = gateway._validated_table_names(
            tuple(tables[key] for key in conversions)
        )
        rebuild_locks = gateway._validated_table_names(tuple(rebuilds.values()))
        lock_targets = sorted({*empty_preconditions, *conversion_locks, *rebuild_locks})
        fresh_snapshots = bool(conversion_locks or rebuild_locks)
        database_connection: Any | None = None
        completed = 0
        commit_attempted = False
        try:
            database_connection = gateway._connect(self._target)
            # A SERIALIZABLE snapshot must not predate another migration's
            # commit. Try the advisory lock on the very first read. In the
            # conversion/rebuild path READ COMMITTED permits bounded waiting
            # because inspection uses a fresh snapshot after all locks.
            isolation = "READ COMMITTED" if fresh_snapshots else "SERIALIZABLE"
            gateway._execute_statement(
                database_connection, f"BEGIN TRANSACTION ISOLATION LEVEL {isolation}"
            )
            if not fresh_snapshots:
                acquired = gateway._one(
                    gateway._execute_rows(
                        database_connection,
                        "SELECT pg_try_advisory_xact_lock(hashtext(current_database()), hashtext(%s)) AS acquired",
                        (namespace,),
                    )
                )
                if acquired.get("acquired") is not True:
                    raise MigrationExecutionError(0)
            for name, limit in (
                ("statement_timeout", gateway._migration_statement_timeout_ms),
                ("lock_timeout", gateway._lock_timeout_ms),
                ("idle_in_transaction_session_timeout", IDLE_TRANSACTION_TIMEOUT_MS),
            ):
                gateway._set_timeout_ceiling(database_connection, name, limit)
            if fresh_snapshots:
                gateway._execute_rows(
                    database_connection,
                    "SELECT pg_advisory_xact_lock(hashtext(current_database()), hashtext(%s))",
                    (namespace,),
                )
            wait = "" if fresh_snapshots else " NOWAIT"
            for table_name in lock_targets:
                gateway._execute_statement(
                    database_connection,
                    f"LOCK TABLE {gateway._qualified(namespace, table_name)} IN ACCESS EXCLUSIVE MODE{wait}",
                )
            if fresh_snapshots:
                # Fail if policies would silently filter staging or validation.
                gateway._execute_statement(
                    database_connection, "SET LOCAL row_security = off"
                )
            if conversion_locks:
                gateway._execute_statement(
                    database_connection, "SET LOCAL extra_float_digits = 3"
                )
            live = gateway._introspect_connection(
                database_connection, self._target, namespace
            )
            if live.fingerprint != plan.catalog_fingerprint:
                raise MigrationStaleError(live.fingerprint)
            if rebuild_locks:
                # Inheritance can cross the inspected namespace. Like column
                # grants and comments, it isn't covered by the fingerprint.
                blockers = gateway._table_column_rebuild_blockers_connection(
                    database_connection, namespace, rebuild_locks
                )
                if any(blockers.values()):
                    raise MigrationStaleError(live.fingerprint)
            emptiness = gateway._table_emptiness_connection(
                database_connection,
                namespace,
                empty_preconditions,
            )
            nonempty = tuple(
                name for name, is_empty in emptiness.items() if not is_empty
            )
            if nonempty:
                raise MigrationPreconditionError(nonempty)
            identity = physical_identity(
                gateway, database_connection, self._target.database
            )
            if identity != plan.target_identity:
                raise TargetChangedError()
            xid_row = gateway._one(
                gateway._execute_rows(
                    database_connection,
                    "SELECT pg_current_xact_id()::text AS transaction_id",
                )
            )
            transaction_id = xid_row.get("transaction_id")
            if not isinstance(transaction_id, str) or not transaction_id:
                raise CatalogValidationError()
            database_connection.check_access()
            on_started(transaction_id, identity)
            for step in plan.steps:
                if not step.sql.strip():
                    raise CatalogValidationError()
                gateway._execute_statement(database_connection, step.sql)
                completed += 1
            result_catalog = gateway._introspect_connection(
                database_connection,
                self._target,
                namespace,
            )
            database_connection.check_access()
            on_intended(normalize(result_catalog, identity=binding.identity))
            database_connection.check_access()
            commit_attempted = True
            try:
                database_connection.commit()
            except Exception:
                raise CommitUncertainError() from None
            return DDLResult(
                transaction_id=transaction_id,
                target_identity=identity,
                completed_step_count=completed,
            )
        except (
            MigrationStaleError,
            MigrationPreconditionError,
            CommitUncertainError,
        ):
            raise
        except GatewayError as error:
            if completed or commit_attempted:
                raise MigrationExecutionError(
                    completed,
                    sqlstate=getattr(error, "sqlstate", None)
                    if conversion_locks
                    else None,
                ) from error
            raise
        except Exception as error:
            if commit_attempted:
                raise CommitUncertainError() from None
            raise MigrationExecutionError(
                completed,
                sqlstate=getattr(error, "sqlstate", None) if conversion_locks else None,
            ) from error
        finally:
            gateway._cleanup(database_connection)

    def transaction_status(self, transaction_id: str) -> TransactionEvidence:
        self._scope.require(TargetOperation.MIGRATION_APPLY)
        gateway = self._gateway
        if not isinstance(transaction_id, str) or not transaction_id.isdigit():
            raise TransactionStatusError()
        database_connection: Any | None = None
        try:
            database_connection = gateway._connect(self._target)
            gateway._begin_read_only(database_connection)
            identity = physical_identity(
                gateway, database_connection, self._target.database
            )
            row = gateway._one(
                gateway._execute_rows(
                    database_connection,
                    "SELECT pg_xact_status(%s::xid8) AS status",
                    (transaction_id,),
                )
            )
            status = row.get("status")
            if status not in {"committed", "aborted", "in progress"}:
                raise TransactionStatusError()
            self._scope.recheck()
            return TransactionEvidence(
                status=status,
                target_identity=identity,
            )
        except (KeyError, TypeError, ValueError):
            raise TransactionStatusError() from None
        finally:
            gateway._cleanup(database_connection)
