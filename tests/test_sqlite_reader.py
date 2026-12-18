"""Managed reads of real, disposable, registry-pinned SQLite files."""

from asyncio import CancelledError
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import closing, contextmanager
from dataclasses import replace
import hashlib
import json
import sqlite3
from threading import Event, get_ident
from time import monotonic
from typing import cast

import pytest

from schemii.common.backends import TargetIdentity, TargetResource
from schemii.common.connections.models import SCHEMII_CONNECTION_OWNER_ID
from schemii.common.connections.operations import TargetBinding
from schemii.common.connections.service import ConnectionService
from schemii.common.connections.store import InMemoryConnectionRepository
from schemii.common.sqlite import policy, reader
from schemii.common.sqlite.errors import SnapshotError
from schemii.common.sqlite.reader import (
    ReadCancellation,
    ReadResult,
    SnapshotReader,
    SnapshotReadError,
)
from schemii.common.sqlite.snapshots import SnapshotRegistry
from tests.test_postgres_gateway import resolved_connection

_ID = "snapshot_" + "a" * 32
_OTHER = "snapshot_" + "b" * 32
_EXPENSIVE = "SELECT count(*) FROM items a, items b, items c, items d"


def _binding(actor="person", key=_ID, profile="profile"):
    return TargetBinding(
        actor,
        "schemii",
        TargetIdentity(
            TargetResource("sqlite", (key,), 1),
            SCHEMII_CONNECTION_OWNER_ID,
            profile,
            1,
            "read_only",
        ),
    )


@pytest.fixture(autouse=True)
def no_leaked_permits():
    yield
    assert not reader._actors
    assert not reader._resources


@pytest.fixture
def root(tmp_path):
    directory = tmp_path / "private operator files"
    directory.mkdir()
    yield directory
    directory.chmod(0o700)


def _publish(directory, keys=(_ID,), value="café"):
    entries = []
    for key in keys:
        path = directory / f"{key}.1.sqlite3"
        with closing(sqlite3.connect(path)) as db:
            db.execute("CREATE TABLE items(id INTEGER PRIMARY KEY, label, data)")
            db.executemany(
                "INSERT INTO items VALUES(?, ?, ?)",
                ((i, value, b"\x00\xff") for i in range(50)),
            )
            db.execute("CREATE VIEW labels AS SELECT label FROM items")
            db.commit()
        path.chmod(0o440)
        entries.append(
            {
                "snapshot_id": key,
                "generation": 1,
                "label": f"Demo {key[-1]}",
                "refreshed_at": "2026-12-13T00:00:00Z",
                "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
            }
        )
    manifest = directory / "manifest.json"
    manifest.write_text(json.dumps({"version": 1, "snapshots": entries}))
    manifest.chmod(0o440)
    directory.chmod(0o550)
    return entries[0]["sha256"]


@pytest.fixture
def store(root):
    approved = _publish(root)
    return SnapshotReader(SnapshotRegistry(root)), approved


@contextmanager
def _fails(code):
    with pytest.raises(SnapshotReadError) as caught:
        yield
    assert caught.value.code == code
    assert "private" not in repr(caught.value)
    assert caught.value.__cause__ is None


def test_distinct_scopes_and_bounded_native_values(store, root):
    worker, digest = store
    before = {p.name: p.read_bytes() for p in root.iterdir()}
    assert worker.probe(_binding, expected_sha256=digest) == sqlite3.sqlite_version
    assert worker.catalog(_binding, expected_sha256=digest) == ReadResult(
        ("type", "name"),
        (("table", "items"), ("view", "labels")),
    )
    result = worker.read(
        _binding,
        'SELECT id, label AS "MiXeD", data, ?, ?, ?, NULL FROM items '
        "WHERE id=? ORDER BY id;",
        (2**63 - 1, 1.5, "海;🌱", 1),
        expected_sha256=digest,
    )
    assert result.columns[:3] == ("id", "MiXeD", "data")
    assert result.rows == ((1, "café", b"\x00\xff", 2**63 - 1, 1.5, "海;🌱", None),)
    assert "café" not in repr(result)
    assert digest not in repr(result)
    assert worker.read(
        _binding, "SELECT count(*), sum(id) FROM items", expected_sha256=digest
    ).rows == ((50, 1225),)
    assert worker.read(
        _binding, "SELECT label FROM items WHERE 0", expected_sha256=digest
    ) == ReadResult(("label",), ())
    assert {p.name: p.read_bytes() for p in root.iterdir()} == before


@pytest.mark.parametrize(
    "sql",
    [
        "",
        "SELECT 1; SELECT 2",
        "SELECT 1; /* comment */ DELETE FROM items",
        "SELECT 1\0",
        "EXPLAIN SELECT 1",
        "BEGIN",
        "COMMIT",
        "ROLLBACK",
        "SAVEPOINT x",
        "PRAGMA query_only=OFF",
        "PRAGMA table_info(items)",
        "SELECT * FROM pragma_table_info('items')",
        "SELECT * FROM pragma_table_xinfo('items')",
        "SELECT * FROM pragma_index_list('items')",
        "SELECT * FROM pragma_foreign_key_list('items')",
        "SELECT sql FROM main.sqlite_schema",
        "ATTACH ':memory:' AS other",
        "DETACH other",
        "VACUUM INTO 'private.db'",
        "DELETE FROM items RETURNING id",
        "INSERT INTO items DEFAULT VALUES",
        "UPDATE items SET data=NULL",
        "DROP TABLE items",
        "CREATE TEMP TABLE t(a)",
        "WITH data AS (SELECT 1) DELETE FROM items",
        "SELECT load_extension('private')",
        "SELECT writefile('private', 'data')",
        "SELECT randomblob(100)",
        "SELECT sqlite_version()",
        "SELECT sqlite_compileoption_get(0)",
        "SELECT sql FROM sqlite_master",
        "SELECT COUNT(*) FROM sqlite_schema",
        "SELECT label FROM labels",
        "SELECT * FROM dbstat",
        "SELECT * FROM json_each('[1]')",
        "SELECT * FROM items ORDER BY label",
        "SELECT DISTINCT label FROM items",
        "SELECT * FROM private_table",
    ],
)
def test_deny_by_default_and_recover(store, sql):
    worker, digest = store
    with _fails("snapshot_denied"):
        worker.read(_binding, sql, expected_sha256=digest)
    assert worker.read(
        _binding, "SELECT count(*) FROM items", expected_sha256=digest
    ).rows == ((50,),)


@pytest.mark.parametrize("scope", list(policy.Scope))
def test_engine_authorizer_is_independent_of_statement_validation(root, scope):
    digest = _publish(root)
    registry = SnapshotRegistry(root)
    with registry.open_readonly(_ID, 1, expected_sha256=digest) as db:
        policy.install(db, scope)
        denied = [
            "PRAGMA query_only=OFF",
            "PRAGMA database_list",
            "ROLLBACK",
            "ATTACH ':memory:' AS memory",
            "DELETE FROM items",
            "SELECT random()",
            "PRAGMA main.table_info('items')",
            "PRAGMA temp.table_xinfo('items')",
            "PRAGMA main.writable_schema=ON",
        ]
        if scope is not policy.Scope.READ:
            denied.append("SELECT label FROM items")
        if scope is not policy.Scope.INSPECT:
            denied.extend(
                ["SELECT sql FROM sqlite_master", "PRAGMA main.table_xinfo('items')"]
            )
        if scope not in (policy.Scope.CATALOG, policy.Scope.INSPECT):
            denied.append("SELECT name FROM sqlite_master")
        for sql in denied:
            with pytest.raises(sqlite3.DatabaseError) as caught:
                db.execute(sql)
            assert getattr(caught.value, "sqlite_errorname") in {
                "SQLITE_AUTH",
                "SQLITE_ERROR",
            }
        assert db.in_transaction


@pytest.mark.parametrize(
    ("sql", "binds"),
    [
        ("SELECT 1" + " " * 8192, ()),
        ("SELECT ?", ("海" * 25000,)),
        ("SELECT ?", (b"a" * 65537,)),
        ("SELECT 1", (1,) * 65),
        ("SELECT ? || ?", (b"a" * 40000, b"b" * 40000)),
        ("SELECT ?1 || ?1", ("x" * 40000,)),
        ("SELECT ? FROM items", (b"x" * 22000,)),
        ("SELECT a.id FROM items a, items b", ()),
        (_EXPENSIVE, ()),
    ],
)
def test_fail_whole_result_on_size_rows_or_progress_limit(store, sql, binds):
    worker, digest = store
    with _fails("snapshot_limit"):
        worker.read(_binding, sql, binds, expected_sha256=digest)
    assert worker.probe(_binding, expected_sha256=digest)


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT " + ", ".join(["1"] * 65),
        "SELECT " + " + ".join(["1"] * 50),
        "SELECT " + " UNION ALL SELECT ".join(["1"] * 5),
    ],
)
def test_engine_compilation_limits(store, sql):
    worker, digest = store
    with _fails("snapshot_denied"):
        worker.read(_binding, sql, expected_sha256=digest)


def test_no_bind_adapters_or_driver_details(store):
    worker, digest = store
    called = []

    class Custom(str):
        def __conform__(self, protocol):
            called.append(protocol)
            return "private"

    for value in (Custom("private"), 2**64, "\ud800"):
        with _fails("snapshot_denied"):
            worker.read(_binding, "SELECT ?", (value,), expected_sha256=digest)
    assert not called


def test_no_digest_fallback_after_restart_or_rebinding(store, tmp_path):
    _, old_digest = store
    other = tmp_path / "other"
    other.mkdir()
    try:
        current = _publish(other, value="replacement")
        worker = SnapshotReader(SnapshotRegistry(other))
        for invalid in (None, "", old_digest, "f" * 64):
            for method, args in (
                (worker.probe, ()),
                (worker.catalog, ()),
                (worker.inspect_catalog, ()),
                (worker.read, ("SELECT 1",)),
            ):
                with _fails("snapshot_stale"):
                    method(_binding, *args, expected_sha256=cast(str, invalid))
        assert worker.probe(_binding, expected_sha256=current)
    finally:
        other.chmod(0o700)


@pytest.mark.parametrize("stage", [1, 2, 3, 4, 5])
@pytest.mark.parametrize("change", ["revoked", "rebound"])
def test_authorization_is_fresh_on_open_after_wait_and_delivery(store, stage, change):
    worker, digest = store
    calls = []

    def check():
        calls.append(True)
        if len(calls) == stage:
            if change == "revoked":
                raise PermissionError("private grant")
            return _binding(profile="changed")
        return _binding()

    if stage == 1 and change == "rebound":
        # The first binding is the selection. A different second one is stale.
        expected_calls = 2
    else:
        expected_calls = stage
    with _fails("snapshot_denied" if change == "revoked" else "snapshot_stale"):
        worker.read(check, "SELECT * FROM items", expected_sha256=digest)
    assert len(calls) == expected_calls
    assert worker.probe(_binding, expected_sha256=digest)


def test_only_managed_read_only_bindings(store):
    worker, digest = store
    binding = _binding()
    for identity in (
        replace(binding.identity, owner_id="private"),
        replace(binding.identity, role="admin"),
        replace(binding.identity, resource=TargetResource("postgresql", (_ID,), 1)),
    ):
        with _fails("snapshot_denied"):
            worker.probe(
                lambda: replace(binding, identity=identity), expected_sha256=digest
            )


@pytest.mark.parametrize("stage", [3, 4])
def test_no_delivery_after_storage_changes_during_read(store, root, stage):
    worker, digest = store
    calls = 0

    def check():
        nonlocal calls
        calls += 1
        if calls == stage:
            (root / f"{_ID}.1.sqlite3").chmod(0o400)
        return _binding()

    with _fails("snapshot_stale"):
        worker.read(check, "SELECT * FROM items", expected_sha256=digest)


def test_unsupported_driver_refuses_registry_without_postgres_impact(root, monkeypatch):
    _publish(root)
    monkeypatch.setattr(sqlite3, "sqlite_version_info", (3, 30, 0))
    with pytest.raises(SnapshotError) as error:
        SnapshotRegistry(root)
    assert error.value.code == "sqlite_unavailable"
    service = ConnectionService(InMemoryConnectionRepository(), ())
    adapter = service.backends.resolve(resolved_connection(), object())
    assert adapter.identity.resource.backend == "postgresql"


def test_file_contention_fails_fast_then_recovers(root):
    digest = _publish(root)
    path = root / f"{_ID}.1.sqlite3"
    path.chmod(0o600)
    with closing(sqlite3.connect(path)) as locker:
        path.chmod(0o440)
        worker = SnapshotReader(SnapshotRegistry(root))
        locker.execute("BEGIN EXCLUSIVE")
        with _fails("snapshot_busy"):
            worker.probe(_binding, expected_sha256=digest)
        locker.rollback()
    assert worker.probe(_binding, expected_sha256=digest)


def test_shared_capacity_across_readers_actors_and_profile_aliases(root):
    third = "snapshot_" + "c" * 32
    digest = _publish(root, (_ID, _OTHER, third))
    registry = SnapshotRegistry(root)
    worker = SnapshotReader(registry)
    release = Event()

    def hold(actor, key):
        opened = Event()
        calls = 0

        def check():
            nonlocal calls
            calls += 1
            if calls == 3:
                opened.set()
                assert release.wait(5)
            return _binding(actor, key)

        jobs.append(pool.submit(worker.probe, check, expected_sha256=digest))
        assert opened.wait(5)

    def probe(actor, key):
        return SnapshotReader(registry).probe(
            lambda: _binding(actor, key, "alias"), expected_sha256=digest
        )

    jobs: list[Future[str]] = []
    with ThreadPoolExecutor(max_workers=8) as pool:
        try:
            hold("same", _ID)
            hold("same", _ID)
            with _fails("snapshot_busy"):
                probe("same", _OTHER)
            hold("one", _ID)
            hold("two", _ID)
            with _fails("snapshot_busy"):
                probe("another", _ID)
            for i in range(4):
                hold(f"other-{i}", _OTHER)
            with _fails("snapshot_busy"):
                probe("spare", third)
        finally:
            release.set()
        for job in jobs:
            assert job.result(timeout=5) == sqlite3.sqlite_version
    assert probe("same", _ID)
    assert probe("spare", third)


def test_cancel_in_flight_only_interrupt_crosses_threads_and_permit_survives_close(
    store, monkeypatch
):
    worker, digest = store
    started, resume = Event(), Event()
    closing_db, finish = Event(), Event()
    owners, interrupts, transactions = [], [], []
    connect = sqlite3.connect

    class ObservedConnection(sqlite3.Connection):
        def set_progress_handler(self, handler, interval):
            def progress():
                owners.append(get_ident())
                started.set()
                resume.wait(5)
                return handler()

            super().set_progress_handler(progress if handler else None, interval)

        def interrupt(self):
            interrupts.append(get_ident())
            super().interrupt()

        def close(self):
            owners.append(get_ident())
            transactions.append(self.in_transaction)
            closing_db.set()
            finish.wait(5)
            super().close()

    def observed(*args, **kwargs):
        owners.append(get_ident())
        return connect(*args, **kwargs, factory=ObservedConnection)

    monkeypatch.setattr(sqlite3, "connect", observed)
    cancel = ReadCancellation()
    with ThreadPoolExecutor(max_workers=1) as pool:
        job = pool.submit(
            worker.read, _binding, _EXPENSIVE, expected_sha256=digest, cancel=cancel
        )
        try:
            assert started.wait(5)
            cancel.cancel()
            resume.set()
            assert closing_db.wait(5)
            cancel.cancel()  # Already detached while close is blocked.
            assert interrupts == [get_ident()]
            assert reader._actors == {"person": 1}
            assert reader._resources == {_ID: 1}
        finally:
            resume.set()
            finish.set()
        with _fails("snapshot_cancelled"):
            job.result(timeout=5)
    assert len(set(owners)) == 1 and get_ident() not in owners
    assert transactions == [True]
    cancel.cancel()
    assert interrupts == [get_ident()]
    assert worker.probe(_binding, expected_sha256=digest)


@pytest.mark.parametrize("stage", [0, 2, 3, 4, 5])
def test_disconnect_before_open_after_wait_or_at_delivery(store, stage):
    worker, digest = store
    cancel = ReadCancellation()
    calls = 0

    def check():
        nonlocal calls
        calls += 1
        if calls == stage:
            cancel.cancel()
        return _binding()

    if stage == 0:
        cancel.cancel()
    with _fails("snapshot_cancelled"):
        worker.catalog(check, expected_sha256=digest, cancel=cancel)
    assert calls == stage
    assert worker.probe(_binding, expected_sha256=digest)


def test_cancelled_client_unwinds_without_converting_cancellation(store):
    worker, digest = store
    calls = 0

    def interrupted():
        nonlocal calls
        calls += 1
        if calls == 3:
            raise CancelledError
        return _binding()

    with pytest.raises(CancelledError):
        worker.probe(interrupted, expected_sha256=digest)
    assert worker.probe(_binding, expected_sha256=digest)


def test_deadline_interrupt_and_late_authorization_discard_results(store, monkeypatch):
    worker, digest = store
    now = monotonic()
    monkeypatch.setattr(reader, "monotonic", lambda: now)
    connect = sqlite3.connect
    interrupted = False

    class TimedConnection(sqlite3.Connection):
        def set_progress_handler(self, handler, interval):
            def expire_during_query():
                nonlocal now, interrupted
                now += 3
                interrupted = True
                return handler()

            if handler and interval == reader._PROGRESS_INTERVAL:
                super().set_progress_handler(expire_during_query, interval)
            else:
                super().set_progress_handler(handler, interval)

    with monkeypatch.context() as patch:
        patch.setattr(
            sqlite3,
            "connect",
            lambda *a, **kw: connect(*a, **kw, factory=TimedConnection),
        )
        with _fails("snapshot_timeout"):
            worker.read(_binding, _EXPENSIVE, expected_sha256=digest)
        assert interrupted

    def delayed():
        nonlocal now
        now += 3
        return _binding()

    with _fails("snapshot_timeout"):
        worker.probe(delayed, expected_sha256=digest)
    assert worker.probe(_binding, expected_sha256=digest)


@pytest.mark.parametrize("method", ["probe", "catalog", "inspect_catalog", "read"])
def test_inherited_deadline_includes_first_authorization(store, method, monkeypatch):
    worker, digest = store
    now = monotonic()
    deadline = now + 1
    monkeypatch.setattr(reader, "monotonic", lambda: now)
    calls = 0

    def slow_grant():
        nonlocal now, calls
        calls += 1
        now = deadline
        return _binding()

    args = ("SELECT 1",) if method == "read" else ()
    with _fails("snapshot_timeout"):
        getattr(worker, method)(
            slow_grant, *args, expected_sha256=digest, deadline=deadline
        )
    assert calls == 1
    with _fails("snapshot_timeout"):
        worker.probe(slow_grant, expected_sha256=digest, deadline=deadline)
    assert calls == 1


@pytest.mark.parametrize("method", ["probe", "inspect_catalog"])
@pytest.mark.parametrize("stage", ["open", "close", "fingerprint"])
@pytest.mark.parametrize("reason", ["snapshot_cancelled", "snapshot_timeout"])
def test_registry_and_delivery_share_remaining_budget(
    store, method, stage, reason, monkeypatch
):
    worker, digest = store
    registry = worker._registry
    cancel = ReadCancellation()
    now = monotonic()
    deadline = now + 1
    monkeypatch.setattr(reader, "monotonic", lambda: now)
    original_open = registry.open_readonly
    original_fingerprint = registry.fingerprint
    observed = []

    def observe(name, options):
        nonlocal now
        observed.append((name, options["deadline"]))
        assert reader._actors == {"person": 1}
        assert reader._resources == {_ID: 1}
        if name == stage:
            if reason == "snapshot_cancelled":
                cancel.cancel()
            else:
                now = deadline
            options["check"]()
            pytest.fail("registry used a fresh deadline or lost cancellation")

    @contextmanager
    def opening(*args, **kwargs):
        observe("open", kwargs)
        with original_open(*args, **kwargs) as connection:
            yield connection
            observe("close", kwargs)

    def fingerprint(*args, **kwargs):
        observe("fingerprint", kwargs)
        return original_fingerprint(*args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(registry, "open_readonly", opening)
        patch.setattr(registry, "fingerprint", fingerprint)
        with _fails(reason):
            getattr(worker, method)(
                _binding, expected_sha256=digest, cancel=cancel, deadline=deadline
            )
    assert observed[-1] == (stage, deadline)
    assert all(limit == deadline for _, limit in observed)
    assert not reader._actors and not reader._resources
    assert worker.probe(_binding, expected_sha256=digest)


@pytest.mark.parametrize("failure", [RuntimeError, sqlite3.NotSupportedError])
def test_setup_failure_never_opens_an_unrestricted_read(store, monkeypatch, failure):
    worker, digest = store
    connect = sqlite3.connect
    closed = []

    class MissingAuthorizer(sqlite3.Connection):
        def set_authorizer(self, handler):
            if handler is not None:
                raise failure("private control failure")
            super().set_authorizer(handler)

        def close(self):
            super().close()
            closed.append(True)

    with monkeypatch.context() as patch:
        patch.setattr(
            sqlite3,
            "connect",
            lambda *args, **kwargs: connect(*args, **kwargs, factory=MissingAuthorizer),
        )
        with _fails("sqlite_unavailable"):
            worker.probe(_binding, expected_sha256=digest)
    assert closed == [True]
    assert worker.probe(_binding, expected_sha256=digest)
