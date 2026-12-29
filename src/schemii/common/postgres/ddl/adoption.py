"""Read-only catalog fence for a reviewed workspace synchronization."""

from collections.abc import Callable, Iterator
from contextlib import contextmanager

from schemii.common.backends import TargetOperation
from schemii.common.backends.ddl import DDLPlan
from schemii.common.backends.errors import CatalogValidationError, MigrationStaleError
from schemii.common.backends.schema import SchemaModel
from schemii.common.connections.models import ResolvedPostgresConnection
from schemii.common.connections.operations import TargetChangedError

from ..admission import Lease
from ..codec import normalize
from ..gateway import IDLE_TRANSACTION_TIMEOUT_MS, PsycopgPostgresGateway
from ..transactions import physical_identity


def namespace_oid(gateway: PsycopgPostgresGateway, lease: Lease, namespace: str) -> str:
    """A dropped and recreated schema can have the same name and contents."""
    row = gateway._one(
        gateway._execute_rows(
            lease,
            "SELECT oid::text AS id FROM pg_catalog.pg_namespace WHERE nspname = %s",
            (namespace,),
        )
    )
    oid = row.get("id")
    if not isinstance(oid, str) or not oid.isdigit():
        raise CatalogValidationError()
    return oid


@contextmanager
def locked_catalog(
    gateway: PsycopgPostgresGateway,
    target: ResolvedPostgresConnection,
    namespace: str,
    plan: DDLPlan,
) -> Iterator[Callable[[], SchemaModel]]:
    binding = gateway.scope.require(TargetOperation.MIGRATION_REVIEW)
    if type(plan) is not DDLPlan or namespace != plan.namespace:
        raise TargetChangedError()
    binding.require_current(plan.binding)
    if (
        plan.steps
        or plan.blockers
        or plan.conversions
        or plan.rebuild_table_ids
        or plan.required_empty_tables
        or any(item.selected for item in plan.rebuilds)
    ):
        raise CatalogValidationError()

    lease = gateway._connect(target)
    try:
        # Never inherit a repeatable snapshot taken before an advisory or table
        # lock wait. ACCESS SHARE blocks ALTER COLUMN without blocking row edits.
        gateway._execute_statement(lease, "BEGIN ISOLATION LEVEL READ COMMITTED, READ ONLY")
        gateway._execute_statement(lease, "SET LOCAL search_path TO pg_catalog, pg_temp")
        for setting, ceiling in (
            ("statement_timeout", gateway._catalog_statement_timeout_ms),
            ("lock_timeout", gateway._lock_timeout_ms),
            ("idle_in_transaction_session_timeout", IDLE_TRANSACTION_TIMEOUT_MS),
        ):
            gateway._set_timeout_ceiling(lease, setting, ceiling)
        gateway._execute_rows(
            lease,
            "SELECT pg_catalog.pg_advisory_xact_lock("
            "pg_catalog.hashtext(pg_catalog.current_database()), pg_catalog.hashtext(%s))",
            (namespace,),
        )
        names = gateway._validated_table_names(tuple(t.name for t in plan.live.tables))
        if names:
            relations = ", ".join("ONLY " + gateway._qualified(namespace, name) for name in names)
            gateway._execute_statement(lease, f"LOCK TABLE {relations} IN ACCESS SHARE MODE")

        def inspect() -> SchemaModel:
            native = gateway._introspect_connection(lease, target, namespace)
            if native.fingerprint != plan.catalog_fingerprint:
                raise MigrationStaleError(native.fingerprint)
            identity = physical_identity(gateway, lease, target.database)
            identity["namespace_oid"] = namespace_oid(gateway, lease, namespace)
            if identity != plan.target_identity:
                raise TargetChangedError()
            lease.check_access()
            return normalize(native, identity=binding.identity)

        lease.check_access()
        yield inspect
    finally:
        gateway._cleanup(lease)
