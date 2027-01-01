"""Host-only. Run with the embedded probe and a paired phone source tree."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
import ctypes
import fcntl
from functools import partial
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Event
from types import SimpleNamespace
from unittest import TestCase, main
from unittest.mock import patch

from importlib import import_module

from schemii.common.backends.budgets import ReadBudget
from schemii.common.backends.files import SnapshotReadError
from schemii.common.backends.design import DefinitionDesign, DefinitionError
from schemii.common.sqlite.android.test_catalogs import inspect
from schemii.common.sqlite.ddl import (
    Designs,
    export_sqlite_json,
    sqlite_document_from_catalog,
)
from schemii.common.sqlite import reader
from schemii.common.sqlite.android.vfs import (
    _READ,
    _MEMORY,
    UnconfirmedClose,
    validate_design,
    _connection,
    elapsed_ms,
    working_read,
)

fixture = import_module("_qualification")
native = import_module("_schemii_vfs")
ipc = import_module("sqlite_ipc.host")
arena = import_module("sqlite_owner.arena")
SORT = """
WITH RECURSIVE n(i) AS (VALUES(1) UNION ALL SELECT i+1 FROM n WHERE i<?)
SELECT i, zeroblob(2048) FROM n ORDER BY i DESC
"""


def try_begin():
    """Run on a different thread so the current worker's token cannot mask admission."""
    try:
        native.begin(0)
    except (BlockingIOError, RuntimeError):
        return False
    if native.finish() != sqlite3.SQLITE_OK:
        raise AssertionError("failed to release sibling scope")
    return True


class OwnerTests(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.path = self.home / "database.sqlite3"
        with closing(sqlite3.connect(self.path, isolation_level=None)) as db:
            db.execute("CREATE TABLE source (i INTEGER PRIMARY KEY)")
            db.execute("INSERT INTO source VALUES (1), (2), (3)")
        self.path.chmod(0o600)
        self.folder = os.open(tmp.name, os.O_DIRECTORY | os.O_RDONLY)
        self.addCleanup(os.close, self.folder)
        fcntl.flock(self.folder, fcntl.LOCK_EX | fcntl.LOCK_NB)
        self.anchor = os.open(self.path, os.O_RDONLY)
        self.addCleanup(os.close, self.anchor)
        fixture.start(self.folder)
        self.addCleanup(self.stop)
        # Only Android acquisition, marks and metadata custody are simulated.
        # Use the real phone Host, reference lifetime and reservation code.
        entry = SimpleNamespace(writable_id="one")
        selection = SimpleNamespace(
            pin=SimpleNamespace(installation="i", digest="d"), store_id="s"
        )
        self.verified = []

        @contextmanager
        def acquire(_selection):
            yield SimpleNamespace(
                manifest_bytes=b"",
                manifest=SimpleNamespace(root="r", databases=(entry,)),
                backup_root="b",
                backup_objects=(),
                verify=self.verified.append,
                _inventory=SimpleNamespace(folders={"one": self.folder}),
                _anchors={"one": self.anchor},
            )

        scratch = arena.Scratch(ctypes.CDLL(None), ipc.Refused)
        self.host = ipc.Host(
            home_fd=self.folder,
            owner_uid=os.geteuid(),
            runtime_uid=-1,
            package="fixture",
            qualification=SimpleNamespace(selection=selection, userdata_device=1),
            epoch="a" * 64,
            custody=lambda *args: True,
            scratch=scratch,
        )
        self.host._store = SimpleNamespace(acquire=acquire)
        self.lease = self.host.acquire("i", "s", "d", self.host.epoch)
        self.scope = ipc.Scope(
            "s", entry, ipc.Purpose.READ, "grant", "read", elapsed_ms() + 15000
        )

    def stop(self):
        self.host.drain(self.lease)
        self.assertEqual(fixture.counts()[:5], (0, 0, 0, 0, 0))
        self.assertEqual(fixture.stop(), sqlite3.SQLITE_OK)
        self.host.release(self.lease)

    def read(self, budget=None, *, reserve=0, deadline=None):
        return working_read(
            self.host,
            self.lease,
            self.host.retain(self.lease, self.scope),
            self.scope,
            budget or ReadBudget.start(),
            deadline_ms=deadline if deadline is not None else self.scope.expires_ms,
            reserve_bytes=reserve,
        )

    def test_design(self):
        source = sqlite_document_from_catalog(
            inspect(ddl="CREATE TABLE t(id INTEGER PRIMARY KEY);")
        )
        document = DefinitionDesign(export_sqlite_json(source), source.eligibility)
        seen = list(self.verified)
        Designs.validate_design(document)
        validate_design(document, ReadBudget.start(), deadline_ms=self.scope.expires_ms)
        with self.assertRaises(DefinitionError):
            validate_design(
                DefinitionDesign("{}", ()),
                ReadBudget.start(),
                deadline_ms=self.scope.expires_ms,
            )
        self.assertEqual(self.verified, seen)
        self.assertEqual(fixture.counts()[:5], (0, 0, 0, 0, 0))

    def test_read(self):
        budget = ReadBudget.start()
        with self.read(budget, reserve=4096) as db:
            self.assertEqual(fixture.counts()[:5], (0, 1, 0, 0, 1))
            self.assertEqual(reader.probe(db, budget), "3.55.0")
            with reader._execution(db, reader.Scope.READ, budget) as query:
                self.assertEqual(query("SELECT sum(i) FROM source", ()).rows, ((6,),))
            with self.assertRaises(sqlite3.Error):
                db.execute("DELETE FROM source")
            with self.assertRaises(RuntimeError):
                native.begin(0)
            with self.assertRaises(sqlite3.Error):
                sqlite3.connect(_READ, uri=True)
            self.assertEqual(native.finish(), sqlite3.SQLITE_BUSY)
        self.assertGreaterEqual(len(self.verified), 6)
        self.assertEqual(fixture.counts()[:5], (0, 0, 0, 0, 0))

    def test_drain(self):
        with self.read(), ThreadPoolExecutor(1) as workers:
            self.assertEqual(fixture.stop(), sqlite3.SQLITE_BUSY)
            with self.assertRaises(RuntimeError):
                workers.submit(native.begin, 0).result(timeout=2)

    def test_overlapping_clean_closes(self):
        inside, resume = Event(), Event()

        class PausedClose(sqlite3.Connection):
            def close(self):
                inside.set()
                try:
                    if not resume.wait(3):
                        raise AssertionError("close was never released")
                finally:
                    super().close()

        def sibling():
            with self.read():
                pass

        with ThreadPoolExecutor(1) as workers:
            try:
                with (
                    self.read(),
                    patch.object(
                        sqlite3,
                        "connect",
                        partial(sqlite3.connect, factory=PausedClose),
                    ),
                ):
                    closing_peer = workers.submit(sibling)
                    self.assertTrue(inside.wait(2))
                # The first close completed while the other is still in progress.
                with self.assertRaises(SnapshotReadError) as busy, self.read():
                    self.fail("admitted while a peer was still closing")
                self.assertEqual(busy.exception.code, "snapshot_busy")
            finally:
                resume.set()
            closing_peer.result(timeout=2)
            self.assertTrue(try_begin())

    def test_unfinished(self):
        for kind in ("disk", "memory", "disarmed"):
            subprocess.run(
                [sys.executable, "-B", __file__, "--defer", kind], check=True, timeout=5
            )

    def test_bad_anchors(self):
        for suffix in ("-journal", "-wal", "-shm"):
            path = Path(str(self.path) + suffix)
            path.write_bytes(b"preserve")
            with self.assertRaises(SnapshotReadError), self.read():
                self.fail("sidecar accepted")
            self.assertEqual(path.read_bytes(), b"preserve")
            path.unlink()
        self.path.chmod(0o644)
        with self.assertRaises(SnapshotReadError), self.read():
            self.fail("wrong mode")
        self.path.chmod(0o600)
        copy = self.home / "other"
        os.link(self.path, copy)
        with self.assertRaises(SnapshotReadError), self.read():
            self.fail("linked")
        copy.unlink()
        self.path.rename(copy)
        self.path.symlink_to(copy)
        with self.assertRaises(SnapshotReadError), self.read():
            self.fail("substituted")
        self.path.unlink()
        self.path.write_bytes(copy.read_bytes())
        self.path.chmod(0o600)
        with self.assertRaises(SnapshotReadError), self.read():
            self.fail("different inode")

    def test_binding(self):
        with self.assertRaises(sqlite3.Error):
            sqlite3.connect(_READ, uri=True)
        token = native.begin(0)
        try:
            self.assertEqual(native.bind_read(self.folder, self.anchor), 0)
            for uri in (
                _READ + "&immutable=1",
                _READ + "&nolock=1",
                _READ + "&mode=ro",
                _READ.replace("mode=ro", "mode=rw"),
                _READ.replace("/schemii-owner", str(self.path)),
            ):
                with self.assertRaises(sqlite3.Error, msg=uri):
                    sqlite3.connect(uri, uri=True)
        finally:
            self.assertEqual(native.finish(), 0)
        with self.assertRaises(RuntimeError):
            native.begin(token)
        self.assertNotEqual(native.cancel(token), 0)

    def other_process_locked(self):
        # A separate interpreter attempts SQLite's exclusive shared-byte range.
        program = """
import fcntl, os, sys
fd = os.open(sys.argv[1], os.O_RDWR)
try:
    fcntl.lockf(fd, fcntl.LOCK_EX | fcntl.LOCK_NB, 510, 0x40000002)
except BlockingIOError:
    sys.exit(22)
"""
        rc = subprocess.run(
            [sys.executable, "-ISB", "-c", program, str(self.path)], timeout=2
        ).returncode
        self.assertIn(rc, (0, 22))
        return rc == 22

    def test_reader_lock(self):
        def sibling():
            with self.read(reserve=16384) as db:
                self.assertEqual(
                    db.execute("SELECT max(i) FROM source").fetchone(), (3,)
                )
                self.assertEqual(fixture.counts()[4], 2)

        with self.read(), ThreadPoolExecutor(1) as workers:
            self.assertTrue(self.other_process_locked())
            workers.submit(sibling).result(timeout=2)
            self.assertTrue(self.other_process_locked())
        self.assertFalse(self.other_process_locked())

    def test_cancellation(self):
        budget = ReadBudget.start()
        with (
            self.assertRaisesRegex(SnapshotReadError, "timed out"),
            self.read(deadline=0),
        ):
            self.fail("expired operation")
        with (
            self.assertRaisesRegex(SnapshotReadError, "cancelled"),
            self.read(budget) as db,
        ):
            started = Event()

            def cancel():
                self.assertTrue(started.wait(2))
                budget.cancel.cancel()

            with ThreadPoolExecutor(1) as workers:
                done = workers.submit(cancel)
                db.set_progress_handler(lambda: started.set() or 0, 50)
                try:
                    db.execute(SORT, (1024,)).fetchall()
                except sqlite3.OperationalError:
                    pass
                done.result(timeout=2)
                self.assertEqual(native.status(), sqlite3.SQLITE_INTERRUPT)
        with self.read() as db:
            self.assertEqual(db.execute("SELECT min(i) FROM source").fetchone(), (1,))

    def test_delivery_fence(self):
        with self.assertRaises(ipc.Refused), self.read() as db:
            db.execute("SELECT * FROM source").fetchall()
            self.host.invalidate(self.host.epoch)

    @contextmanager
    def memory(self):
        native.begin(0)
        try:
            with closing(
                sqlite3.connect(
                    _MEMORY,
                    uri=True,
                    timeout=0,
                    isolation_level=None,
                    cached_statements=0,
                )
            ) as db:
                db.execute("PRAGMA temp_store=FILE")
                db.setlimit(sqlite3.SQLITE_LIMIT_WORKER_THREADS, 0)
                yield db
        finally:
            self.assertEqual(native.finish(), 0)

    def test_spills(self):
        with self.memory() as db:
            db.execute("CREATE TABLE marker(v)")
            db.execute("INSERT INTO marker VALUES (42)")
            image = db.serialize()
            for restored in (False, True):
                if restored:
                    db.execute("DELETE FROM marker")
                    db.deserialize(image)
                self.assertEqual(db.execute("SELECT * FROM marker").fetchone(), (42,))
                db.execute("PRAGMA main.cache_size=8")
                with closing(db.execute(SORT, (1024,))) as rows:
                    self.assertGreater(fixture.counts()[0], 0)
                    self.assertEqual([r[0] for r in rows], list(range(1024, 0, -1)))
                self.assertEqual(fixture.counts()[:4], (0, 0, 0, 0))
            db.execute("PRAGMA temp.cache_size=8")
            db.execute("CREATE TEMP TABLE spill(data)")
            db.execute(
                "INSERT INTO spill SELECT zeroblob(4096) FROM json_each(?)",
                ("[" + ",".join(["1"] * 160) + "]",),
            )
            self.assertGreater(fixture.counts()[0], 0)
            db.execute("BEGIN")
            db.execute("UPDATE spill SET data=zeroblob(4095)")
            db.execute("SAVEPOINT s")
            db.execute("UPDATE spill SET data=zeroblob(4094)")
            self.assertGreaterEqual(fixture.counts()[2], 2)
            db.execute("ROLLBACK TO s")
            self.assertEqual(
                db.execute("SELECT min(length(data)) FROM spill").fetchone(), (4095,)
            )
            db.execute("ROLLBACK")
            self.assertEqual(db.execute("PRAGMA integrity_check").fetchone(), ("ok",))

    def test_exhaustion(self):
        with self.assertRaisesRegex(SnapshotReadError, "exceeded"), self.read() as db:
            db.execute("PRAGMA main.cache_size=8")
            try:
                db.execute(SORT, (10000,)).fetchall()
            except sqlite3.Error:
                pass
            self.assertEqual(native.status(), sqlite3.SQLITE_FULL)
        counts = fixture.counts()
        self.assertLessEqual(counts[5], 4096)
        self.assertGreater(counts[6], 0)
        with self.read() as db:
            self.assertEqual(db.execute("PRAGMA integrity_check").fetchone(), ("ok",))


if __name__ == "__main__":
    if sys.argv[1:2] == ["--defer"]:
        # This process must remain fenced. It can never rejoin the live pool.
        case = OwnerTests()
        case.setUp()
        ctx = (
            case.read(reserve=4096)
            if sys.argv[2] == "disk"
            else _connection(native, None, None, ReadBudget.start())
        )
        attempts = []

        class Overlap(sqlite3.Connection):
            def close(self):
                # Give a real sibling a deterministic turn inside close(),
                # on both sides of sqlite3_close_v2, before the caller resumes.
                attempts.append(workers.submit(try_begin).result(timeout=2))
                super().close()
                attempts.append(workers.submit(try_begin).result(timeout=2))

        with (
            ThreadPoolExecutor(1) as workers,
            patch.object(sqlite3, "connect", partial(sqlite3.connect, factory=Overlap)),
        ):
            with case.assertRaises(UnconfirmedClose), ctx as connection:
                if sys.argv[2] == "disarmed":
                    # A witness lost before close cannot prove finalization.
                    connection.create_function("_schemii_close_witness", 0, None)
                else:
                    leaked = connection.execute("SELECT 1 UNION ALL SELECT 2")
            case.assertEqual(attempts, [False, False])
            # stop() also seals admission. Check the permanent fence first.
            with case.assertRaises(RuntimeError):
                workers.submit(native.begin, 0).result(timeout=2)
        case.assertEqual(fixture.stop(), sqlite3.SQLITE_BUSY)
        if sys.argv[2] == "disk":
            with case.assertRaises(ipc.Refused):
                case.host.drain(case.lease)
    else:
        main(verbosity=2)
