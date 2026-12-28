"""Physical PostgreSQL evidence shared by DDL, bulk execution and recovery."""

import hashlib
import json
from typing import Any

from schemii.common.backends.ddl import TransactionEvidence
from schemii.common.backends.errors import (
    CatalogValidationError,
    TransactionStatusError,
)

from .admission import Lease
from .gateway import PsycopgPostgresGateway


def physical_identity(
    gateway: PsycopgPostgresGateway, database_connection: Lease, expected_database: str
) -> dict[str, Any]:
    """Bind the database OID to a cluster, or conservatively to this server incarnation."""

    identity = gateway._one(
        gateway._execute_rows(
            database_connection,
            """
            SELECT pg_catalog.current_database() AS database,
                   (SELECT oid::text FROM pg_catalog.pg_database WHERE datname = pg_catalog.current_database()) AS database_oid,
                   pg_catalog.current_setting('server_version_num') AS server_version_num,
                   COALESCE(pg_catalog.inet_server_addr()::text, 'local') AS server_address,
                   COALESCE(pg_catalog.inet_server_port(), 0) AS server_port,
                   EXTRACT(EPOCH FROM pg_catalog.pg_postmaster_start_time())::text AS server_started,
                   pg_catalog.has_function_privilege(
                       pg_catalog.to_regprocedure('pg_catalog.pg_control_system()'), 'EXECUTE'
                   ) AS can_identify_cluster
            """,
        )
    )
    gateway._require_database(identity, expected_database)
    # Never issue a forbidden function call inside the target transaction.
    # Without access, recovery is conclusive only until this server restarts.
    if identity.pop("can_identify_cluster"):
        cluster = gateway._one(
            gateway._execute_rows(
                database_connection,
                "SELECT system_identifier::text AS id FROM pg_catalog.pg_control_system()",
            )
        )
        if not isinstance(cluster.get("id"), str) or not cluster["id"].isdigit():
            raise CatalogValidationError()
        identity["system_identifier"] = cluster["id"]
        del identity["server_started"]
    elif (
        not isinstance(identity.get("server_started"), str)
        or not identity["server_started"]
    ):
        raise CatalogValidationError()
    if (
        not isinstance(identity.get("database_oid"), str)
        or not identity["database_oid"]
        or not isinstance(identity.get("server_version_num"), str)
        or not identity["server_version_num"].isdigit()
        or not isinstance(identity.get("server_address"), str)
        or not identity["server_address"]
        or isinstance(identity.get("server_port"), bool)
        or not isinstance(identity.get("server_port"), int)
        or identity["server_port"] < 0
    ):
        raise CatalogValidationError()
    return identity


def current_transaction(gateway: PsycopgPostgresGateway, lease: Lease) -> str:
    row = gateway._one(
        gateway._execute_rows(
            lease, "SELECT pg_catalog.pg_current_xact_id()::text AS transaction_id"
        )
    )
    xid = row.get("transaction_id")
    if not isinstance(xid, str) or not xid.isascii() or not xid.isdigit():
        raise CatalogValidationError()
    return xid


def identity_token(identity: dict[str, Any]) -> str:
    return hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()


def bulk_identity(gateway: PsycopgPostgresGateway, lease: Lease, database: str) -> str:
    """Refuse the mode up front if this role lacks the mandatory recovery primitives."""
    row = gateway._one(
        gateway._execute_rows(
            lease,
            """SELECT pg_catalog.has_function_privilege(
              pg_catalog.to_regprocedure('pg_catalog.pg_xact_status(pg_catalog.xid8)'), 'EXECUTE'
           ) AND pg_catalog.has_function_privilege(
              pg_catalog.to_regprocedure('pg_catalog.pg_current_xact_id()'), 'EXECUTE'
           ) AS supported""",
        )
    )
    if row.get("supported") is not True:
        raise TransactionStatusError()
    return identity_token(physical_identity(gateway, lease, database))


def transaction_status(
    gateway: PsycopgPostgresGateway, lease: Lease, database: str, transaction_id: str
) -> TransactionEvidence:
    if (
        not isinstance(transaction_id, str)
        or not transaction_id.isascii()
        or not transaction_id.isdigit()
    ):
        raise TransactionStatusError()
    identity = physical_identity(gateway, lease, database)
    row = gateway._one(
        gateway._execute_rows(
            lease,
            "SELECT pg_catalog.pg_xact_status(%s::pg_catalog.xid8) AS status",
            (transaction_id,),
        )
    )
    status = row.get("status")
    if status not in ("committed", "aborted", "in progress"):
        raise TransactionStatusError()
    return TransactionEvidence(status=status, target_identity=identity)
