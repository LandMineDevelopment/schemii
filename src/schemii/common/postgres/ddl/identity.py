"""Physical PostgreSQL evidence shared by DDL execution and recovery."""

from typing import Any

from schemii.common.backends.errors import CatalogValidationError

from ..admission import Lease
from ..gateway import PsycopgPostgresGateway


def physical_identity(
    gateway: PsycopgPostgresGateway, database_connection: Lease, expected_database: str
) -> dict[str, Any]:
    """Bind the database OID to a cluster, or conservatively to this server incarnation."""

    identity = gateway._one(
        gateway._execute_rows(
            database_connection,
            """
            SELECT current_database() AS database,
                   (SELECT oid::text FROM pg_catalog.pg_database WHERE datname = current_database()) AS database_oid,
                   current_setting('server_version_num') AS server_version_num,
                   COALESCE(inet_server_addr()::text, 'local') AS server_address,
                   COALESCE(inet_server_port(), 0) AS server_port,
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
