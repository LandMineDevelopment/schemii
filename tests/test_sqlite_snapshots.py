"""Only disposable, offline databases. No application wiring or live services."""

from asyncio import CancelledError
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import asdict
import hashlib
import json
from multiprocessing import get_context
import os
from pathlib import Path
import sqlite3
import sys
from threading import Event
from time import monotonic

import pytest

from schemii.common.sqlite import snapshots
from schemii.common.sqlite.errors import SnapshotError
from schemii.common.sqlite.snapshots import SnapshotRegistry, probe_sqlite

_KEY = "snapshot_" + "a" * 32
_OTHER = "snapshot_" + "b" * 32
_DATE = "2026-12-13T11:20:33Z"


@pytest.fixture
def root(tmp_path):
    directory = tmp_path / "offline ?#% private"
    directory.mkdir(mode=0o700)
    yield directory
    # Let pytest retire its own fixtures normally.
    for child in tmp_path.iterdir():
        if not child.is_symlink() and child.is_dir():
            child.chmod(0o700)


def _database(root, generation=1, key=_KEY):
    return root / f"{key}.{generation}.sqlite3"


def _write(path, data, mode=0o440):
    if path.exists():
        path.chmod(0o600)
    path.write_bytes(data)
    path.chmod(mode)


def _manifest(root, items):
    root.chmod(0o700)
    raw = json.dumps({"version": 1, "snapshots": items}).encode()
    _write(root / "manifest.json", raw)
    root.chmod(0o550)


def _snapshot(root, value="A", generation=1, key=_KEY, *, wal=False):
    root.chmod(0o700)
    path = _database(root, generation, key)
    with closing(sqlite3.connect(path)) as db:
        if wal:
            assert db.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
        db.execute("CREATE TABLE items(value TEXT)")
        db.execute("INSERT INTO items VALUES (?)", (value,))
        db.commit()
    path.chmod(0o440)
    return {
        "snapshot_id": key,
        "generation": generation,
        "label": "Café " + value,
        "refreshed_at": _DATE,
        "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
    }


def _publish(root, value="A", generation=1):
    item = _snapshot(root, value, generation)
    _manifest(root, [item])
    return item


def _assert_closed(connection):
    with pytest.raises(sqlite3.ProgrammingError, match="closed"):
        connection.execute("SELECT 1")


def test_probe_and_public_metadata_are_path_and_digest_free(root):
    assert probe_sqlite() == sqlite3.sqlite_version
    assert not list(root.iterdir())
    first = _snapshot(root)
    second = _snapshot(root, "B", 2**63 - 1, _OTHER)
    _manifest(root, [first, second])
    registry = SnapshotRegistry(root)
    info, other = registry.list_snapshots()
    assert asdict(info) == {
        "snapshot_id": _KEY,
        "generation": 1,
        "label": "Café A",
        "refreshed_at": _DATE,
        "mode": "read_only",
    }
    assert registry.validate(_OTHER, 2**63 - 1) == other
    assert registry.fingerprint(_KEY, 1) == first["sha256"]
    assert SnapshotRegistry(root).list_snapshots() == (info, other)
    assert str(root) not in repr(registry) and first["sha256"] not in repr(registry)


def test_worker_opens_read_only_with_transaction_and_no_writes(root):
    item = _publish(root)
    registry = SnapshotRegistry(root)
    before = {f.name: (f.read_bytes(), f.stat().st_mtime_ns) for f in root.iterdir()}
    with registry.open_readonly(_KEY, 1, expected_sha256=item["sha256"]) as db:
        assert db.in_transaction
        assert db.execute("PRAGMA query_only").fetchone() == (1,)
        assert db.execute("PRAGMA trusted_schema").fetchone() == (0,)
        assert db.execute("PRAGMA busy_timeout").fetchone() == (0,)
        assert db.execute("SELECT * FROM items").fetchall() == [("A",)]
        with pytest.raises(sqlite3.DatabaseError, match="authorized|no such function"):
            db.execute("SELECT load_extension('unused')")
        with pytest.raises(sqlite3.DatabaseError, match="readonly"):
            db.execute("DELETE FROM items")
        # Independently prove that the driver opened the file in mode=ro.
        db.execute("PRAGMA query_only=OFF")
        with pytest.raises(sqlite3.DatabaseError, match="readonly"):
            db.execute("UPDATE items SET value='B'")
    _assert_closed(db)
    assert {
        f.name: (f.read_bytes(), f.stat().st_mtime_ns) for f in root.iterdir()
    } == before


def test_failure_in_worker_preserves_exception_and_releases_connection(root):
    _publish(root)
    registry = SnapshotRegistry(root)
    with pytest.raises(RuntimeError, match="interrupted"):
        with registry.open_readonly(_KEY, 1) as db:
            raise RuntimeError("interrupted")
    _assert_closed(db)


def test_exclusive_lock_reports_busy_and_same_generation_recovers(root):
    item = _publish(root)
    path = _database(root)
    # Keep a writer descriptor from before the operator seals the file.
    path.chmod(0o600)
    with closing(sqlite3.connect(path, timeout=0)) as writer:
        path.chmod(0o440)
        registry = SnapshotRegistry(root)
        writer.execute("BEGIN EXCLUSIVE")
        with pytest.raises(SnapshotError) as error:
            with registry.open_readonly(_KEY, 1):
                pytest.fail("read through exclusive lock")
        assert error.value.code == "snapshot_busy"
        writer.rollback()
    with registry.open_readonly(_KEY, 1, expected_sha256=item["sha256"]) as db:
        assert db.execute("SELECT * FROM items").fetchone() == ("A",)


def _writer_process(path, channel):
    with channel, closing(sqlite3.connect(path, timeout=0)) as db:
        while channel.recv():
            try:
                db.execute("BEGIN EXCLUSIVE")
            except sqlite3.OperationalError as error:
                if getattr(error, "sqlite_errorname", None) != "SQLITE_BUSY":
                    raise
                channel.send(False)
            else:
                db.rollback()
                channel.send(True)


@pytest.fixture
def can_write(root):
    # Only a separate process tests the actual OS locks. Open the writer
    # before sealing the file, and never change its contents or permissions again.
    _publish(root)
    path = _database(root)
    path.chmod(0o600)
    context = get_context("spawn")
    parent, child = context.Pipe()
    writer = context.Process(target=_writer_process, args=(path, child))
    writer.start()
    child.close()

    def probe():
        parent.send(True)
        assert parent.poll(5)
        return parent.recv()

    try:
        assert probe()
        path.chmod(0o440)
        yield probe
    finally:
        parent.send(False)
        parent.close()
        writer.join(5)
        assert writer.exitcode == 0


def test_shared_lock_lasts_until_the_final_reader_closes(root, can_write):
    registry = SnapshotRegistry(root)
    with registry.open_readonly(_KEY, 1) as first:
        assert first.in_transaction
        assert not can_write()
        other = SnapshotRegistry(root)
        with other.open_readonly(_KEY, 1) as second:
            assert second.in_transaction
            assert not can_write()
            for active in (registry, other):
                active.validate(_KEY, 1)
                active.fingerprint(_KEY, 1)
                active.list_snapshots()
                active.refresh()
                assert not can_write()
        assert not can_write()
    assert can_write()
    assert not snapshots._descriptors


def test_other_worker_keeps_lock_on_early_reader_failure(root, can_write):
    registry = SnapshotRegistry(root)
    opened, release = Event(), Event()

    def worker():
        other = SnapshotRegistry(root)
        with other.open_readonly(_KEY, 1) as db:
            opened.set()
            assert release.wait(5)
            assert db.execute("SELECT * FROM items").fetchone() == ("A",)

    with ThreadPoolExecutor(max_workers=1) as pool:
        try:
            with pytest.raises(RuntimeError, match="interrupted"):
                with registry.open_readonly(_KEY, 1):
                    job = pool.submit(worker)
                    assert opened.wait(5)
                    raise RuntimeError("interrupted")
            registry.validate(_KEY, 1)
            assert not can_write()
        finally:
            release.set()
        job.result(timeout=5)
    assert can_write()
    assert not snapshots._descriptors


def test_file_substitution_cannot_unlock_an_active_peer(root, can_write, monkeypatch):
    registry = SnapshotRegistry(root)
    original = os.open
    swapped = []

    def substitute(name, flags, **options):
        if name == "manifest.json":
            raw = original(_database(root).name, flags, **options)
            swapped.append(raw)
            return raw
        return original(name, flags, **options)

    with registry.open_readonly(_KEY, 1):
        with monkeypatch.context() as patch:
            patch.setattr(os, "open", substitute)
            with pytest.raises(SnapshotError) as error:
                registry.list_snapshots()
            assert error.value.code == "snapshot_stale"
        assert not can_write()
    with pytest.raises(OSError):
        os.fstat(swapped[0])
    assert can_write()


@pytest.mark.parametrize(
    "code",
    [
        "SQLITE_BUSY",
        "SQLITE_LOCKED",
        "SQLITE_BUSY_SNAPSHOT",
        "SQLITE_LOCKED_SHAREDCACHE",
    ],
)
def test_contention_at_connect_is_sanitized(root, monkeypatch, code):
    _publish(root)
    registry = SnapshotRegistry(root)

    def fail(*args, **kwargs):
        error = sqlite3.OperationalError("private driver detail")
        setattr(error, "sqlite_errorcode", getattr(sqlite3, code))
        raise error

    monkeypatch.setattr(sqlite3, "connect", fail)
    with pytest.raises(SnapshotError) as error:
        with registry.open_readonly(_KEY, 1):
            pytest.fail("unexpected handoff")
    assert error.value.code == "snapshot_busy"
    assert "private" not in str(error.value)


def test_isolated_roots_and_durable_fingerprint_prevent_rebinding(root, tmp_path):
    _publish(root)
    registry = SnapshotRegistry(root)
    digest = registry.fingerprint(_KEY, 1)
    other = tmp_path / "other"
    other.mkdir()
    _publish(other, "B")
    restarted = SnapshotRegistry(other)
    assert restarted.fingerprint(_KEY, 1) != digest
    with pytest.raises(SnapshotError) as caught:
        with restarted.open_readonly(_KEY, 1, expected_sha256=digest):
            pytest.fail("reused generation")
    assert caught.value.code == "snapshot_stale"
    with registry.open_readonly(_KEY, 1, expected_sha256=digest) as db:
        assert db.execute("SELECT * FROM items").fetchone() == ("A",)


def test_explicit_refresh_invalidates_retained_reference_and_blocks_rollback(
    root, tmp_path
):
    _publish(root)
    registry = SnapshotRegistry(root)
    registry.refresh()
    with pytest.raises(SnapshotError) as stale:
        with registry.open_readonly(_KEY, 1) as old:
            root.chmod(0o700)
            _database(root).rename(tmp_path / "previous")
            _publish(root, "B", 2)
            with pytest.raises(SnapshotError):
                registry.validate(_KEY, 2)
            registry.refresh()
            with pytest.raises(SnapshotError):
                registry.validate(_KEY, 1)
            with registry.open_readonly(_KEY, 2) as current:
                assert current.execute("SELECT * FROM items").fetchone() == ("B",)
            # The old scope must fail its final generation check.
    assert stale.value.code == "snapshot_stale"
    _assert_closed(old)
    root.chmod(0o700)
    _database(root, 2).rename(tmp_path / "second")
    _manifest(root, [])
    registry.refresh()
    assert registry.list_snapshots() == ()
    for generation in (1, 2):
        _publish(root, "X", generation)
        with pytest.raises(SnapshotError) as error:
            registry.refresh()
        assert error.value.code == "snapshot_stale"
        root.chmod(0o700)
        _database(root, generation).rename(tmp_path / f"declined-{generation}")
    _publish(root, "C", 3)
    registry.refresh()
    assert registry.validate(_KEY, 3).label == "Café C"


def test_changed_approved_bytes_require_new_generation_even_on_explicit_refresh(
    root, tmp_path
):
    _publish(root)
    registry = SnapshotRegistry(root)
    digest = registry.fingerprint(_KEY, 1)
    root.chmod(0o700)
    _database(root).rename(tmp_path / "archived")
    _publish(root, "B")
    with pytest.raises(SnapshotError):
        registry.refresh()
    with pytest.raises(SnapshotError):
        with SnapshotRegistry(root).open_readonly(_KEY, 1, expected_sha256=digest):
            pytest.fail("new registry rebound the old profile")


def test_refresh_rechecks_earlier_entries_before_publication(root, monkeypatch):
    _manifest(root, [])
    registry = SnapshotRegistry(root)
    first = _snapshot(root)
    second = _snapshot(root, "B", key=_OTHER)
    _manifest(root, [first, second])
    original = sqlite3.connect
    path = _database(root)
    approved = path.read_bytes()

    def connect(uri, /, **options):
        if _OTHER in uri:
            _write(path, approved[:-1] + bytes([approved[-1] ^ 1]))
        return original(uri, **options)

    with monkeypatch.context() as patch:
        patch.setattr(sqlite3, "connect", connect)
        with pytest.raises(SnapshotError) as error:
            registry.refresh()
        assert error.value.code == "snapshot_stale"
    # No part of the failed batch, including its generation history, was installed.
    _write(path, approved)
    registry.refresh()
    assert len(registry.list_snapshots()) == 2


@pytest.mark.parametrize(
    "field,value",
    [
        ("snapshot_id", "../elsewhere"),
        ("snapshot_id", _KEY.upper()),
        ("snapshot_id", _KEY + "\n"),
        ("snapshot_id", _KEY[:-1]),
        ("generation", 0),
        ("generation", True),
        ("generation", -1),
        ("generation", 1.0),
        ("generation", "1"),
        ("generation", 2**63),
        ("label", ""),
        ("label", "."),
        ("label", ".."),
        ("label", "．"),
        ("label", "．．"),
        ("label", "a／b"),
        ("label", " spaced "),
        ("label", "a\nb"),
        ("label", "x" * 129),
        ("label", "file:private"),
        ("label", "/mount/file"),
        ("label", "a\\b"),
        ("label", "a\u202eb"),
        ("refreshed_at", "2026-02-30T00:00:00Z"),
        ("refreshed_at", "2026-01-02"),
        ("refreshed_at", 0),
        ("sha256", "A" * 64),
        ("sha256", "a" * 63),
        ("sha256", "a" * 64),
        ("url", "file:private"),
        ("path", "unauthorized"),
        ("mode", "writable"),
    ],
)
def test_manifest_fields_are_strict_and_sanitized(root, field, value):
    item = _snapshot(root)
    _manifest(root, [{**item, field: value}])
    with pytest.raises(SnapshotError) as error:
        SnapshotRegistry(root)
    assert str(root) not in str(error.value) and _KEY not in str(error.value)
    assert "private" not in str(error.value)


@pytest.mark.parametrize(
    "raw",
    [
        b"",
        b"\xff",
        b"null",
        b"[]",
        b"{}",
        b'{"version":1,"snapshots":[null]}',
        b'{"version":true,"snapshots":[]}',
        b'{"version":2,"snapshots":[]}',
        b'{"version":1,"snapshots":[],"snapshots":[]}',
        b'{"version":1,"snapshots":[],"path":"private"}',
        b"[" * 4096,
        b" " * (64 * 1024 + 1),
        json.dumps({"version": 1, "snapshots": [{}] * 129}).encode(),
    ],
)
def test_invalid_or_oversized_operator_manifest(root, raw):
    _write(root / "manifest.json", raw)
    root.chmod(0o500)
    with pytest.raises(SnapshotError):
        SnapshotRegistry(root)


@pytest.mark.parametrize("duplicate", ["id", "label"])
def test_duplicate_ids_or_ambiguous_public_labels_are_refused(root, duplicate):
    first = _snapshot(root)
    second = _snapshot(root, "B", 2, _KEY if duplicate == "id" else _OTHER)
    if duplicate == "label":
        second["label"] = "CAFE\u0301 a"
    _manifest(root, [first, second])
    with pytest.raises(SnapshotError):
        SnapshotRegistry(root)


def test_equal_bytes_in_distinct_files_do_not_alias_resources(root):
    first = _snapshot(root)
    second = {**first, "snapshot_id": _OTHER, "label": "Independent copy"}
    _write(_database(root, key=_OTHER), _database(root).read_bytes(), 0o400)
    _manifest(root, [first, second])
    root.chmod(0o500)
    registry = SnapshotRegistry(root)
    assert registry.fingerprint(_KEY, 1) == registry.fingerprint(_OTHER, 1)
    assert [info.snapshot_id for info in registry.list_snapshots()] == [_KEY, _OTHER]


@pytest.mark.parametrize(
    "key,generation",
    [
        (_OTHER, 1),
        (_KEY, 2),
        (_KEY, True),
        (_KEY, 1.0),
        (_KEY, None),
        ("file:private", 1),
        ("../private", 1),
        ([], 1),
    ],
)
def test_unknown_or_mistyped_references_never_reach_sqlite(
    root, monkeypatch, key, generation
):
    _publish(root)
    registry = SnapshotRegistry(root)
    monkeypatch.setattr(sqlite3, "connect", lambda *a, **kw: pytest.fail("opened"))
    with pytest.raises(SnapshotError):
        with registry.open_readonly(key, generation):
            pytest.fail("accepted")


@pytest.mark.parametrize(
    "suffix", ["-wal", "-shm", "-journal", "-mj123", ".bak", ".SQLITE3"]
)
def test_any_sidecar_or_unlisted_alias_is_rejected_without_recovery(root, suffix):
    item = _snapshot(root)
    extra = root / (_database(root).name + suffix)
    _write(extra, b"sentinel")
    _manifest(root, [item])
    with pytest.raises(SnapshotError):
        SnapshotRegistry(root)
    assert extra.read_bytes() == b"sentinel"


def test_standalone_wal_mode_file_is_not_a_clean_backup(root):
    item = _snapshot(root, wal=True)
    assert list(root.iterdir()) == [_database(root)]
    _manifest(root, [item])
    with pytest.raises(SnapshotError) as error:
        SnapshotRegistry(root)
    assert error.value.code == "snapshot_invalid"


@pytest.mark.parametrize(
    "damage", ["empty", "header", "page", "truncated", "oversized"]
)
def test_file_integrity_is_checked_even_with_operator_hash(root, damage):
    item = _snapshot(root)
    path = _database(root)
    raw = bytearray(path.read_bytes())
    if damage == "empty":
        raw.clear()
    elif damage == "header":
        raw[0] = 0
    elif damage == "page":
        # The schema page is still valid, but the root of items is corrupt.
        raw[int.from_bytes(raw[16:18], "big")] = 0
    elif damage == "truncated":
        raw = raw[:-1]
    else:
        path.chmod(0o600)
        with path.open("r+b") as stream:
            stream.truncate(64 * 1024 * 1024 + 1)
        path.chmod(0o440)
    if damage != "oversized":
        _write(path, raw)
        item["sha256"] = hashlib.sha256(raw).hexdigest()
    _manifest(root, [item])
    with pytest.raises(SnapshotError) as error:
        SnapshotRegistry(root)
    assert error.value.code == (
        "snapshot_limit" if damage == "oversized" else "snapshot_invalid"
    )
    assert str(root) not in str(error.value)


@pytest.mark.parametrize("kind", ["manifest", "database"])
@pytest.mark.parametrize(
    "problem",
    [
        "missing",
        "symlink",
        "hardlink",
        "directory",
        "fifo",
        "writable",
        "world",
        "unreadable",
    ],
)
def test_file_type_links_permissions_and_absence(root, tmp_path, kind, problem):
    _publish(root)
    root.chmod(0o700)
    path = _database(root) if kind == "database" else root / "manifest.json"
    saved = path.rename(tmp_path / "private")
    if problem == "symlink":
        path.symlink_to(saved)
    elif problem == "hardlink":
        path.hardlink_to(saved)
    elif problem == "directory":
        path.mkdir()
    elif problem == "fifo":
        os.mkfifo(path, 0o400)
    elif problem != "missing":
        _write(
            path,
            saved.read_bytes(),
            {"writable": 0o600, "world": 0o444, "unreadable": 0}[problem],
        )
    root.chmod(0o550)
    with pytest.raises(SnapshotError) as error:
        SnapshotRegistry(root)
    assert error.value.code == "snapshot_unavailable"
    if problem == "missing":
        assert not path.exists()


@pytest.mark.parametrize(
    "kind",
    [
        "relative",
        "missing",
        "file",
        "symlink",
        "ancestor",
        "dotdot",
        "writable",
        "world",
        "inaccessible",
    ],
)
def test_only_fixed_read_only_directory_with_no_symlink_ancestors(root, tmp_path, kind):
    _publish(root)
    path = root
    if kind == "relative":
        path = Path("private")
    elif kind == "missing":
        path = tmp_path / "absent"
    elif kind == "file":
        path = root / "manifest.json"
    elif kind in ("symlink", "ancestor"):
        link = tmp_path / "alias"
        link.symlink_to(
            root if kind == "symlink" else tmp_path, target_is_directory=True
        )
        path = link if kind == "symlink" else link / root.name
    elif kind == "dotdot":
        path = root / ".." / root.name
    else:
        root.chmod({"writable": 0o700, "world": 0o555, "inaccessible": 0o400}[kind])
    with pytest.raises(SnapshotError):
        SnapshotRegistry(path)


@pytest.mark.parametrize(
    "change", ["directory", "database", "manifest", "sidecar", "bytes", "permissions"]
)
def test_retained_use_revalidates_every_pin(root, tmp_path, change):
    _publish(root)
    registry = SnapshotRegistry(root)
    path = _database(root)
    if change == "directory":
        root.rename(tmp_path / "old")
        root.mkdir()
        _publish(root)
        with pytest.raises(SnapshotError):
            registry.refresh()
    elif change == "bytes":
        raw = path.read_bytes()
        _write(path, raw[:-1] + bytes([raw[-1] ^ 1]))
    elif change == "permissions":
        path.chmod(0o600)
    else:
        root.chmod(0o700)
        if change == "sidecar":
            _write(root / (path.name + "-journal"), b"")
        else:
            replaced = root / "manifest.json" if change == "manifest" else path
            saved = replaced.rename(tmp_path / "old")
            _write(replaced, saved.read_bytes())
        root.chmod(0o550)
    with pytest.raises(SnapshotError):
        registry.list_snapshots()
    for operation in (registry.validate, registry.fingerprint):
        with pytest.raises(SnapshotError):
            operation(_KEY, 1)
    with pytest.raises(SnapshotError):
        with registry.open_readonly(_KEY, 1):
            pytest.fail("changed pin")


def test_same_metadata_cannot_hide_changed_bytes(root, monkeypatch):
    _publish(root)
    registry = SnapshotRegistry(root)
    path = _database(root)
    raw = path.read_bytes()
    stamp = snapshots._Stamp.of(path.stat())
    original = snapshots._Stamp.of
    monkeypatch.setattr(
        snapshots._Stamp,
        "of",
        staticmethod(lambda s: stamp if s.st_ino == stamp.inode else original(s)),
    )
    _write(path, raw[:-1] + bytes([raw[-1] ^ 1]))
    with pytest.raises(SnapshotError) as error:
        registry.validate(_KEY, 1)
    assert error.value.code == "snapshot_stale"


@pytest.mark.parametrize(
    "swap", ["different_driver_image", "changed_after_open", "same_bytes_replaced"]
)
def test_actual_connection_and_path_are_both_checked_before_handoff(
    root, tmp_path, monkeypatch, swap
):
    _publish(root)
    registry = SnapshotRegistry(root)
    _snapshot(tmp_path, "B")
    original = sqlite3.connect
    opened = []

    def connect(uri, /, **options):
        assert uri == _database(root).as_uri() + "?mode=ro&cache=private"
        assert options["uri"] is True and options["cached_statements"] == 0
        if swap == "different_driver_image":
            # Model a transient substitution at open with the approved path restored.
            uri = _database(tmp_path).as_uri() + "?mode=ro"
        connection = original(uri, **options)
        opened.append(connection)
        if swap == "changed_after_open":
            _write(root / "manifest.json", b"{}")
        elif swap == "same_bytes_replaced":
            root.chmod(0o700)
            saved = _database(root).rename(tmp_path / "saved")
            _write(_database(root), saved.read_bytes())
            root.chmod(0o550)
        return connection

    monkeypatch.setattr(sqlite3, "connect", connect)
    with pytest.raises(SnapshotError):
        with registry.open_readonly(_KEY, 1):
            pytest.fail("handed off unverified connection")
    assert len(opened) == 1
    _assert_closed(opened[0])


@pytest.mark.parametrize("missing", ["driver", "version", "controls", "pragma"])
def test_engine_probe_fails_closed_without_leaking_driver_details(monkeypatch, missing):
    if missing == "driver":
        monkeypatch.setitem(sys.modules, "sqlite3", None)
    elif missing == "version":
        monkeypatch.setattr(sqlite3, "sqlite_version_info", (3, 30, 1))
    elif missing == "controls":
        monkeypatch.setattr(sqlite3, "Connection", object)
    else:

        def fail(*args, **kwargs):
            raise sqlite3.OperationalError("private driver detail")

        monkeypatch.setattr(sqlite3, "connect", fail)
    with pytest.raises(SnapshotError) as error:
        probe_sqlite()
    assert error.value.code == "sqlite_unavailable"
    assert "private" not in str(error.value)


def test_timed_out_open_releases_driver(root, monkeypatch):
    _publish(root)
    registry = SnapshotRegistry(root)
    opened = []
    original = sqlite3.connect

    def connect(*args, **kwargs):
        opened.append(original(*args, **kwargs))
        return opened[-1]

    monkeypatch.setattr(sqlite3, "connect", connect)
    monkeypatch.setattr(snapshots, "monotonic", lambda: 100 if opened else 0)
    with pytest.raises(SnapshotError) as error:
        with registry.open_readonly(_KEY, 1):
            pytest.fail("handed off expired read")
    assert error.value.code == "snapshot_limit"
    _assert_closed(opened[0])


def _use_registry(registry, operation, **options):
    if operation == "open_readonly":
        with registry.open_readonly(_KEY, 1, **options):
            pytest.fail("unexpected handoff")
    else:
        getattr(registry, operation)(_KEY, 1, **options)


@pytest.mark.parametrize("operation", ["validate", "fingerprint", "open_readonly"])
def test_blocked_registry_honors_short_deadline_and_recovers(root, operation):
    _publish(root)
    registry = SnapshotRegistry(root)
    # Hold the lock until after the outcome is known. A broken implementation
    # still unwinds cleanly when the bounded future wait raises.
    with ThreadPoolExecutor(max_workers=1) as pool:
        with registry._lock:
            job = pool.submit(
                _use_registry, registry, operation, deadline=monotonic() + 0.05
            )
            with pytest.raises(SnapshotError) as error:
                job.result(timeout=1)
            assert error.value.code == "snapshot_limit"
    assert registry.validate(_KEY, 1).generation == 1


def test_blocked_registry_notices_cancellation_before_deadline(root):
    _publish(root)
    registry = SnapshotRegistry(root)
    waiting, cancelled = Event(), Event()

    def check():
        if cancelled.is_set():
            raise CancelledError
        waiting.set()

    with ThreadPoolExecutor(max_workers=1) as pool:
        with registry._lock:
            job = pool.submit(registry.fingerprint, _KEY, 1, check=check)
            assert waiting.wait(1)
            cancelled.set()
            with pytest.raises(CancelledError):
                job.result(timeout=1)
    assert not snapshots._descriptors


@pytest.mark.parametrize("operation", ["validate", "fingerprint", "open_readonly"])
def test_cancel_during_hashing_stops_before_next_chunk(root, monkeypatch, operation):
    _publish(root)
    registry = SnapshotRegistry(root)
    original = os.pread
    offsets = []

    def read(fd, size, offset):
        if offset:
            offsets.append(offset)
        return original(fd, size, offset)

    def check():
        if offsets:
            raise CancelledError

    with monkeypatch.context() as patch:
        patch.setattr(snapshots, "_HASH_CHUNK", 512)
        patch.setattr(os, "pread", read)
        with pytest.raises(CancelledError):
            _use_registry(registry, operation, check=check)
    assert offsets == [100]
    assert not snapshots._descriptors
    assert registry.validate(_KEY, 1).generation == 1


@pytest.mark.parametrize("deadline", [None, 999.0, 12.0])
def test_single_budget_includes_first_hash_and_post_open_verification(
    root, monkeypatch, deadline
):
    _publish(root)
    registry = SnapshotRegistry(root)
    original_read = os.pread
    original_connect = sqlite3.connect
    opened = []
    now = 10.0

    def read(fd, size, offset):
        nonlocal now
        if offset:
            now += 3 if deadline != 12.0 else 1.25
        return original_read(fd, size, offset)

    def connect(*args, **kwargs):
        opened.append(original_connect(*args, **kwargs))
        return opened[-1]

    monkeypatch.setattr(snapshots, "monotonic", lambda: now)
    monkeypatch.setattr(os, "pread", read)
    monkeypatch.setattr(sqlite3, "connect", connect)
    with pytest.raises(SnapshotError) as error:
        _use_registry(registry, "open_readonly", deadline=deadline)
    assert error.value.code == "snapshot_limit"
    assert len(opened) == 1
    _assert_closed(opened[0])
    assert not snapshots._descriptors


def test_deadline_covers_retained_use_and_exit(root, monkeypatch):
    _publish(root)
    registry = SnapshotRegistry(root)
    now = 10.0
    monkeypatch.setattr(snapshots, "monotonic", lambda: now)
    with pytest.raises(SnapshotError) as error:
        with registry.open_readonly(_KEY, 1, deadline=11.0) as db:
            assert db.execute("SELECT * FROM items").fetchone() == ("A",)
            now = 11.0
    assert error.value.code == "snapshot_limit"
    _assert_closed(db)
    assert not snapshots._descriptors
