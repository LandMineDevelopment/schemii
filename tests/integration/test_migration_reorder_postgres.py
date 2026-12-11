"""Coordinated physical reorders on a disposable PostgreSQL target."""

from concurrent.futures import Future, ThreadPoolExecutor
import time
from typing import Any

import pytest
from psycopg import sql

from schemii.common.postgres import PsycopgPostgresGateway
from schemii.common.postgres.errors import (
    PostgresMigrationPreconditionError,
    PostgresMigrationStaleError,
)
from schemii.schemii.designs.importer import import_postgres_catalog
from schemii.schemii.migrations.planner import compile_migration_steps
from tests.integration import test_postgres_gateway_execution as gateway_execution
from tests.integration.postgres_fixture import PostgresMetadataHarness


gateway_target = gateway_execution.gateway_target
external_target = gateway_execution.gateway_target


def _wait_for_rebuild_lock(writer: Any, namespace: str, future: Future) -> None:
    # The writer itself observes the wait. No timing assumption or third
    # connection is needed to establish the snapshot/commit ordering.
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        if future.done():
            future.result()
            pytest.fail("migration finished without waiting for the writer")
        if writer.execute(
            """
            SELECT 1 FROM pg_locks
            WHERE locktype = 'relation' AND relation = %s::regclass
              AND mode = 'AccessExclusiveLock' AND NOT granted
              AND pg_backend_pid() = ANY(pg_blocking_pids(pid))
            """,
            (f"{namespace}.events",),
        ).fetchone():
            break
        time.sleep(0.01)
    else:
        pytest.fail("migration never waited for the writer's table lock")


@pytest.mark.parametrize(
    ("populated", "change", "expected_error"),
    [
        (True, "insert", None),
        (False, "insert", PostgresMigrationPreconditionError),
        (True, "comment", PostgresMigrationStaleError),
        (True, "inheritance", PostgresMigrationStaleError),
        (False, "force_rls", PostgresMigrationStaleError),
        (True, "catalog", PostgresMigrationStaleError),
    ],
)
def test_physical_reorder_revalidates_changes_committed_while_waiting_for_lock(
    request: pytest.FixtureRequest,
    gateway_target: gateway_execution.GatewayTarget,
    postgres_metadata: PostgresMetadataHarness,
    populated: bool,
    change: str,
    expected_error: type[
        PostgresMigrationStaleError | PostgresMigrationPreconditionError
    ]
    | None,
) -> None:
    gateway = PsycopgPostgresGateway(lock_timeout_seconds=10)
    namespace = gateway_target.namespace
    target = gateway_target.connection
    table = sql.Identifier(namespace, "events")
    if change == "inheritance":
        # Allocate a second fixture-owned schema outside the reviewed catalog.
        external = request.getfixturevalue("external_target").namespace
        assert external != namespace
        child = sql.Identifier(external, "child")
    events: list[str] = []
    expected_rows: list[dict[str, object]] = []
    # On an assertion failure, release the writer before joining the waiting worker.
    with (
        ThreadPoolExecutor(max_workers=1) as pool,
        postgres_metadata.connection_factory() as writer,
    ):
        writer.execute(sql.SQL("CREATE TABLE {} (id bigint, label text)").format(table))
        if populated:
            writer.execute(
                sql.SQL("INSERT INTO {} VALUES (1, 'original')").format(table)
            )
            expected_rows.append({"id": 1, "label": "original"})
        writer.commit()

        reviewed = gateway.introspect(target, namespace)
        assert gateway.table_emptiness(target, namespace, ["events"]) == {
            "events": not populated
        }
        assert gateway.table_column_rebuild_blockers(target, namespace, ["events"]) == {
            "events": ()
        }
        live = import_postgres_catalog(reviewed).content
        desired = live.model_copy(deep=True)
        desired.tables[0].columns.reverse()
        selected = {live.tables[0].id}
        steps, blockers = compile_migration_steps(
            namespace,
            live,
            desired,
            rebuild_table_ids=selected,
            populated_rebuild_table_ids=selected if populated else set(),
        )
        assert steps and not blockers

        if change == "insert":
            writer.execute(
                sql.SQL("INSERT INTO {} VALUES (2, 'during review')").format(table)
            )
            expected_rows.append({"id": 2, "label": "during review"})
        elif change == "comment":
            writer.execute(
                sql.SQL("COMMENT ON COLUMN {}.label IS 'keep me'").format(table)
            )
        elif change == "inheritance":
            writer.execute(
                sql.SQL("CREATE TABLE {} (private_detail text) INHERITS ({})").format(
                    child, table
                )
            )
            writer.execute(
                sql.SQL(
                    "INSERT INTO {} (id, label, private_detail) "
                    "VALUES (2, 'child row', 'private value')"
                ).format(child)
            )
        elif change == "force_rls":
            writer.execute(
                sql.SQL("ALTER TABLE {} ENABLE ROW LEVEL SECURITY").format(table)
            )
            writer.execute(
                sql.SQL("ALTER TABLE {} FORCE ROW LEVEL SECURITY").format(table)
            )
        else:
            writer.execute(
                sql.SQL(
                    "ALTER TABLE {} ALTER COLUMN label SET DEFAULT 'changed'"
                ).format(table)
            )

        future = pool.submit(
            gateway.execute_migration,
            target,
            namespace,
            reviewed.fingerprint,
            [step.sql for step in steps],
            rebuild_tables=("events",),
            required_empty_tables=() if populated else ("events",),
            on_started=lambda *_: events.append("started"),
            on_intended=lambda *_: events.append("intended"),
        )
        _wait_for_rebuild_lock(writer, namespace, future)
        assert events == []
        writer.commit()

        if expected_error is None:
            result = future.result(timeout=10)
            assert result.completed_step_count == len(steps)
            assert events == ["started", "intended"]
        else:
            with pytest.raises(expected_error) as caught:
                future.result(timeout=10)
            assert events == []
            if isinstance(caught.value, PostgresMigrationPreconditionError):
                assert caught.value.tables == ("events",)
            else:
                # Only the changed default is visible in the reviewed catalog.
                assert (caught.value.current_fingerprint != reviewed.fingerprint) == (
                    change == "catalog"
                )

        rows = writer.execute(
            sql.SQL("SELECT * FROM ONLY {} ORDER BY id").format(table)
        )
        assert [column.name for column in rows.description] == (
            ["label", "id"] if expected_error is None else ["id", "label"]
        )
        assert rows.fetchall() == expected_rows
        if change in {"comment", "force_rls", "inheritance"}:
            assert gateway.table_column_rebuild_blockers(target, namespace, ["events"])[
                "events"
            ]
        if change == "inheritance":
            assert writer.execute(
                sql.SQL("SELECT * FROM ONLY {}").format(child)
            ).fetchall() == [
                {"id": 2, "label": "child row", "private_detail": "private value"}
            ]
            assert gateway.table_column_rebuild_blockers(target, external, ["child"])[
                "child"
            ]
