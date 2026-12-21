"""Real in-memory controls, bounded work, cancellation and driver failure paths."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import sqlite3
import sys
from threading import Event

import pytest

from schemii.common.sqlite import policy, reader
from schemii.common.sqlite.reader import ReadBudget, ReadCancellation
from schemii.schemii.designs.sqlite_definitions import (
    SQLiteDefinition,
    SQLiteDesignError,
)
from schemii.schemii.designs.sqlite_validation import validate_sqlite_definitions


def _table(sql="CREATE TABLE t(i)", ordinal=0):
    return SQLiteDefinition(
        ordinal=ordinal, kind="table", name="t", table_name="t", sql=sql
    )


def _failure(items, code, **options):
    with pytest.raises(SQLiteDesignError) as caught:
        validate_sqlite_definitions(items, **options)
    error = caught.value
    assert error.code == str(error) == code
    assert error.__cause__ is error.__context__ is None
    return error


def _connect_as(monkeypatch, factory):
    connect = sqlite3.connect
    calls = []

    def connect_in_memory(path, **kwargs):
        calls.append((path, kwargs))
        assert path == ":memory:"
        return connect(path, factory=factory, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", connect_in_memory)
    return calls


def test_fresh_memory_only_with_controls_and_no_data_or_trigger_execution(monkeypatch):
    settings = []
    changes = []
    programs = []

    class Observed(sqlite3.Connection):
        def set_authorizer(self, callback, /):
            settings.append(
                (
                    self.execute("PRAGMA database_list").fetchall(),
                    self.execute("PRAGMA trusted_schema").fetchone(),
                    self.execute("PRAGMA foreign_keys").fetchone(),
                    self.execute("PRAGMA temp_store").fetchone(),
                    self.getlimit(sqlite3.SQLITE_LIMIT_ATTACHED),
                    self.getconfig(sqlite3.SQLITE_DBCONFIG_ENABLE_LOAD_EXTENSION),
                    self.getconfig(sqlite3.SQLITE_DBCONFIG_DEFENSIVE),
                    self.getconfig(sqlite3.SQLITE_DBCONFIG_DQS_DML),
                    self.getconfig(sqlite3.SQLITE_DBCONFIG_DQS_DDL),
                )
            )
            super().set_authorizer(callback)

        def execute(self, sql, *args):
            if sql.startswith("EXPLAIN "):
                programs.append(sql)
            return super().execute(sql, *args)

        def close(self):
            changes.append(
                (self.total_changes, self.execute("PRAGMA query_only").fetchone())
            )
            super().close()

    calls = _connect_as(monkeypatch, Observed)
    trigger = SQLiteDefinition(
        ordinal=1,
        kind="trigger",
        name="never",
        table_name="t",
        sql="CREATE TRIGGER never BEFORE INSERT ON t BEGIN SELECT raise(ABORT,'failed'); END",
    )
    for _ in range(2):
        result = validate_sqlite_definitions((_table(), trigger))
        assert [obj.name for obj in result.objects] == ["t", "never"]
    assert len(calls) == 2
    assert all(
        kwargs["cached_statements"] == 0 and kwargs["timeout"] == 0
        for _, kwargs in calls
    )
    assert (
        settings
        == [([(0, "main", "")], (0,), (1,), (2,), 0, False, True, False, False)] * 2
    )
    assert changes == [(0, (1,))] * 2
    assert programs == ['EXPLAIN INSERT INTO main."t" DEFAULT VALUES'] * 2


@pytest.mark.parametrize("version, thread_safety", [((3, 36, 0), 1), ((3, 37, 0), 0)])
def test_unsupported_runtime_fails_before_open(monkeypatch, version, thread_safety):
    calls = _connect_as(monkeypatch, sqlite3.Connection)
    monkeypatch.setattr(sqlite3, "sqlite_version_info", version)
    monkeypatch.setattr(sqlite3, "threadsafety", thread_safety)
    _failure((_table(),), "sqlite_unavailable")
    assert not calls


def test_optional_driver_failure_is_sanitized(monkeypatch):
    monkeypatch.setitem(sys.modules, "sqlite3", None)
    _failure((_table(),), "sqlite_unavailable")


@pytest.mark.parametrize(
    "missing", ["authorizer", "progress", "limit", "config", "trusted_schema"]
)
def test_absent_or_ineffective_controls_fail_closed(monkeypatch, missing):
    submitted = []
    closed = []

    class Unsupported(sqlite3.Connection):
        def set_authorizer(self, callback, /):
            if missing != "authorizer":
                super().set_authorizer(callback)

        def set_progress_handler(self, callback, interval, /):
            if missing != "progress":
                super().set_progress_handler(callback, interval)

        def getlimit(self, category, /):
            if missing == "limit":
                return 1234567
            return super().getlimit(category)

        def setconfig(self, key, value, /):
            if missing == "config":
                raise sqlite3.NotSupportedError("sensitive driver diagnostic")
            return super().setconfig(key, value)

        def execute(self, sql, *args):
            if sql.startswith("CREATE"):
                submitted.append(sql)
            if missing == "trusted_schema" and sql == "PRAGMA trusted_schema":
                return super().execute("SELECT 1")
            return super().execute(sql, *args)

        def close(self):
            closed.append(True)
            super().close()

    _connect_as(monkeypatch, Unsupported)
    _failure((_table(),), "sqlite_unavailable")
    assert not submitted and closed == [True]


def test_cancellation_and_deadline_precede_acquisition(monkeypatch):
    calls = _connect_as(monkeypatch, sqlite3.Connection)
    stop = ReadCancellation()
    stop.cancel()
    _failure((_table(),), "snapshot_cancelled", budget=ReadBudget(float("inf"), stop))
    _failure((_table(),), "snapshot_timeout", budget=ReadBudget(0, ReadCancellation()))
    assert not calls


def test_inflight_interrupt_detaches_and_closes_even_on_abort(monkeypatch):
    started, release = Event(), Event()
    events = []
    budget = ReadBudget.start()

    class Observed(sqlite3.Connection):
        def execute(self, sql, *args):
            if sql.startswith("CREATE TABLE"):
                started.set()
                assert release.wait(5)
            return super().execute(sql, *args)

        def interrupt(self):
            events.append("interrupt")
            super().interrupt()

        def close(self):
            events.append("close")
            super().close()

    _connect_as(monkeypatch, Observed)
    with ThreadPoolExecutor(max_workers=1) as worker:
        job = worker.submit(_failure, (_table(),), "snapshot_cancelled", budget=budget)
        try:
            assert started.wait(5)
            budget.cancel.cancel()
        finally:
            release.set()
        job.result(timeout=5)
    budget.cancel.cancel()
    assert events == ["interrupt", "close"]
    assert budget.cancel._connection is None


def test_busy_signal_cannot_be_rebound_and_does_not_leak_capacity():
    budget = ReadBudget.start()
    with closing(sqlite3.connect(":memory:")) as other, budget.cancel._attach(other):
        _failure((_table(),), "snapshot_busy", budget=budget)
        assert budget.cancel._connection is other
    assert validate_sqlite_definitions((_table(),), budget=budget).objects


@pytest.mark.parametrize(
    "limit, ceiling", [("_MAX_STEPS", 10), ("_MAX_ROWS", 2), ("_MAX_BYTES", 200)]
)
def test_limits_cover_ddl_and_cumulative_inspection(monkeypatch, limit, ceiling):
    monkeypatch.setattr(reader, limit, ceiling)
    _failure((_table(),), "snapshot_limit")


def test_sql_limits_measure_bytes_and_aggregate_before_execution(monkeypatch):
    sql = "CREATE TABLE t(i) /*" + "é" * (policy._MAX_SQL // 2) + "*/"
    assert len(sql) < policy._MAX_SQL
    assert _failure((_table(sql, 3),), "snapshot_limit").ordinal == 3
    monkeypatch.setattr(reader, "_MAX_BYTES", 28)
    other = SQLiteDefinition(
        ordinal=1, kind="table", name="u", table_name="u", sql="CREATE TABLE u(i)"
    )
    assert _failure((_table(), other), "snapshot_limit").ordinal == 1


@pytest.mark.parametrize(
    "query",
    [
        "SELECT * FROM main.'pragma_table_info'('t')",
        "SELECT * FROM t, ('json_each')",
        "SELECT * FROM (t JOIN 'sqlite_schema')",
        "SELECT i IN 'pragma_database_list' FROM t",
        "SELECT 'json_tree'.value FROM t",
    ],
)
def test_quoted_references_are_rejected_before_creation(monkeypatch, query):
    submitted = []

    class Observed(sqlite3.Connection):
        def execute(self, sql, *args):
            if sql.startswith("CREATE"):
                submitted.append(sql)
            return super().execute(sql, *args)

    _connect_as(monkeypatch, Observed)
    view = SQLiteDefinition(
        ordinal=1,
        kind="view",
        name="v",
        table_name="v",
        sql="CREATE VIEW v AS " + query,
    )
    assert _failure((_table(), view), "unsupported_definition").ordinal == 1
    assert not submitted


@pytest.mark.parametrize("source", ["v{}", "('v{}')"])
def test_nested_view_expansion_is_bounded_before_inspection(source):
    definitions = tuple(
        SQLiteDefinition(
            ordinal=i,
            kind="view",
            name=f"v{i}",
            table_name=f"v{i}",
            sql=(
                f"CREATE VIEW v{i} AS SELECT * FROM {source.format(i + 1)} "
                f"UNION ALL SELECT * FROM {source.format(i + 1)}"
                if i < 9
                else "CREATE VIEW v9 AS SELECT 1"
            ),
        )
        for i in range(10)
    )
    _failure(definitions, "snapshot_limit")


def test_native_failure_exposes_only_fixed_code_and_original_ordinal():
    error = _failure(
        (_table("CREATE TABLE t(i STRANGE PRIVATE NAME, i)", 6),), "invalid_definition"
    )
    assert error.ordinal == 6
    assert "PRIVATE" not in repr(error)
    assert validate_sqlite_definitions((_table(),)).objects
