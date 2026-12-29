"""One post-lock statement for all reviewed PostgreSQL catalog facts."""

from typing import Any

from schemii.common.backends.errors import CatalogValidationError

from ..admission import Lease
from ..gateway import PsycopgPostgresGateway, ddl_search_path
from ..models import PostgresCatalog
from ..queries import CATALOG_NAMESPACE_QUERY, METADATA_QUERY


_NAMESPACE_OID_QUERY = "SELECT oid::text AS namespace_oid FROM pg_catalog.pg_namespace WHERE nspname = %s"
_HEADER_QUERY = f"""
    SELECT ({_NAMESPACE_OID_QUERY}) AS namespace_oid, metadata.*, ns.*
    FROM ({METADATA_QUERY}) AS metadata CROSS JOIN ({CATALOG_NAMESPACE_QUERY}) AS ns
"""


def _oid(row: dict[str, Any]) -> str:
    oid = row.get("namespace_oid")
    if not isinstance(oid, str) or not oid.isdigit():
        raise CatalogValidationError()
    return oid


def namespace_oid(gateway: PsycopgPostgresGateway, lease: Lease, namespace: str) -> str:
    """Review already holds a repeatable snapshot for this lookup."""
    return _oid(gateway._one(gateway._execute_rows(lease, _NAMESPACE_OID_QUERY, (namespace,))))


def read_locked_catalog(
    gateway: PsycopgPostgresGateway,
    lease: Lease,
    database: str,
    namespace: str,
) -> tuple[PostgresCatalog, str]:
    """Use one MVCC snapshot even for objects outside relation locks.

    A named cursor streams tagged rows instead of materializing a schema-sized
    JSON aggregate. Each subquery retains its own ORDER BY and LIMIT + 1.
    """
    specs = gateway._catalog_groups()
    limits = gateway._limits
    statements = [_HEADER_QUERY, *(spec.query for spec in specs)]
    query = " UNION ALL ".join(
        f"SELECT {section} AS section, pg_catalog.row_to_json(facts) AS item FROM ({sql}) AS facts"
        for section, sql in enumerate(statements)
    )
    parameters: list[Any] = [namespace, ddl_search_path(namespace), namespace]
    for spec in specs:
        parameters.extend(spec.parameters(namespace, limits.maximum_definition_bytes))

    text_budget = [0]
    headers: list[dict[str, Any]] = []
    groups: list[list[dict[str, Any]]] = [[] for _ in specs]

    def consume(row: dict[str, Any]) -> None:
        section, item = row.get("section"), row.get("item")
        if type(section) is not int or not 0 <= section <= len(specs) or not isinstance(item, dict):
            raise CatalogValidationError()
        if section == 0:
            gateway._require_database(item, database)
            gateway._require_namespace(item)
            headers.append(item)
            return
        gateway._consume_catalog_row(specs[section - 1], text_budget, groups[section - 1], item)

    # Deparse every group under the reviewed path, regardless of UNION order.
    gateway._execute_statement(lease, f"SET LOCAL search_path TO {ddl_search_path(namespace)}")
    gateway._read_rows(
        lease,
        query,
        tuple(parameters),
        maximum=limits.maximum_total_objects + 1,
        consume=consume,
    )
    header = gateway._one(headers)
    return gateway._catalog_from_groups(namespace, header, groups), _oid(header)
