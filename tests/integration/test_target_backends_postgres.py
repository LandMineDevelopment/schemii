"""Exercise the registered target with a separate, disposable source database."""

from concurrent.futures import ThreadPoolExecutor
from time import monotonic, sleep

import psycopg
from psycopg import sql
import pytest

from schemii.common.connections.service import ConnectionService
from schemii.common.postgres import (
    PostgresConnectionCapacityError,
    PostgresConsoleCancelledError,
    PostgresConsoleQueryError,
    PsycopgPostgresGateway,
)
from schemii.common.query_executions.cancellation import QueryCancellationRegistry
from tests.integration.test_metadata_runtime_limits import (
    assembled_source_database as assembled_source_database,
)


@pytest.fixture
def target(postgres_metadata, assembled_source_database):
    """Keep the metadata policy and encrypted profile in the real resolution path."""
    metadata = postgres_metadata.repositories
    connections = ConnectionService(
        metadata.connections, (), target_policy=metadata.target_policy
    )
    owner = postgres_metadata.owner_id
    profile = connections.create(owner, assembled_source_database)
    gateway = PsycopgPostgresGateway(
        maximum_connections=2,
        maximum_connections_per_identity=2,
        connection_acquire_timeout=0.01,
        catalog_statement_timeout_seconds=5,
    )
    with connections.for_product("schemii").use(owner, profile.id) as resolved:
        adapter = connections.backends.resolve(resolved, gateway)
        assert adapter.identity.profile_id == profile.id
        assert adapter.identity.owner_id == owner
        assert adapter.identity.role == profile.username
        with psycopg.connect(
            host=resolved.host,
            port=resolved.port,
            dbname=resolved.database,
            user=resolved.username,
            password=resolved.password.get_secret_value(),
            sslmode=resolved.ssl_mode.value,
            connect_timeout=resolved.connect_timeout,
            autocommit=True,
        ) as source:
            yield adapter, gateway, source
    assert all(lane["permits"] == 0 for lane in gateway.observation_snapshot().values())


def test_native_catalog_and_bounded_reads_on_exact_names(target):
    adapter, gateway, source = target
    namespace, table, column = 'café."東京', 'Order.Detail"行', 'Qty."数'
    relation = sql.Identifier(namespace, table)
    source.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(namespace)))
    source.execute(
        sql.SQL("CREATE TABLE {} ({} numeric(20,4), label text, data bytea)").format(
            relation, sql.Identifier(column)
        )
    )
    source.execute(
        sql.SQL(
            "INSERT INTO {} VALUES (1234567891234567.2300, %s, %s), (NULL, NULL, NULL)"
        ).format(relation),
        ("niño 🍊", b"\x00\xff"),
    )
    assert adapter.test_connection().database == source.info.dbname
    assert (namespace, False) in [
        (item.name, item.system) for item in adapter.list_namespaces()
    ]
    full = adapter.introspect(namespace)
    catalog, readable = adapter.introspect_readable(namespace)
    assert catalog.fingerprint == full.fingerprint
    assert catalog.tables[0].columns[0].data_type == "numeric(20,4)"
    assert readable == {(table, name) for name in (column, "label", "data")}

    quote = adapter.quote_identifier
    query = [
        f"SELECT {quote(column)}, label, data FROM {quote(table)} ORDER BY 1 NULLS LAST"
    ]
    expected = (("1234567891234567.2300", "niño 🍊", "\\x00ff"), (None, None, None))
    (result,) = adapter.execute_read(namespace, query, on_started=lambda pid: pid > 0)
    assert result.columns[0].name == column
    assert result.rows == expected
    with adapter.open_read(
        namespace, query, on_started=lambda _: True, page_memory_bytes=4096
    ) as session:
        assert session.results[0].columns == result.columns
        assert session.page(0, 0, 1) == expected[:1]
        assert gateway.observation_snapshot()["ordinary"]["retainedPermits"] == 1
        with pytest.raises(PostgresConnectionCapacityError):
            with adapter.open_read(
                namespace, query, on_started=lambda _: True, page_memory_bytes=4096
            ):
                pytest.fail("a second retained read consumed the reserved fresh slot")
        assert adapter.test_connection().ok
        assert session.page(0, 1, 1) == expected[1:]
    assert gateway.observation_snapshot()["ordinary"]["permits"] == 0


def test_failed_and_cancelled_reads_release_the_gateway(target):
    adapter, gateway, source = target
    with pytest.raises(PostgresConsoleQueryError) as failed:
        adapter.execute_read("public", ["SELECT 1 / 0"], on_started=lambda _: True)
    assert failed.value.sqlstate == "22012"
    assert gateway.observation_snapshot()["ordinary"]["permits"] == 0
    with pytest.raises(PostgresConsoleQueryError) as failed_page:
        with adapter.open_read(
            "public",
            ["SELECT 1 / i FROM generate_series(0, 1) AS t(i)"],
            on_started=lambda _: True,
            page_memory_bytes=4096,
        ) as session:
            session.page(0, 0, 1)
    assert failed_page.value.sqlstate == "22012"
    assert gateway.observation_snapshot()["ordinary"]["permits"] == 0

    cancellation = QueryCancellationRegistry()
    scope = (adapter.identity.owner_id, "read", "page")
    with adapter.open_read(
        "public",
        ["SELECT pg_sleep(10)"],
        on_started=lambda _: True,
        page_memory_bytes=4096,
    ) as session:

        def fetch():
            with cancellation.scope(*scope):
                return session.page(0, 0, 1)

        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(fetch)
            deadline = monotonic() + 3
            while monotonic() < deadline:
                row = source.execute(
                    "SELECT wait_event FROM pg_stat_activity WHERE pid = %s",
                    (session.backend_pid,),
                ).fetchone()
                if row and row[0] == "PgSleep":
                    break
                sleep(0.01)
            else:
                pytest.fail("the retained query never entered pg_sleep")
            cancellation.cancel(*scope)
            with pytest.raises(PostgresConsoleCancelledError):
                future.result(timeout=2)
    assert gateway.observation_snapshot()["ordinary"]["permits"] == 0
    assert adapter.test_connection().ok
