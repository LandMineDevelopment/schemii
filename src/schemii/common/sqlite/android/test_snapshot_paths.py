"""A search-only ancestor is traversable, but the registry must be readable."""

from contextlib import closing
from hashlib import sha256
import json
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from schemii.common.backends.files import SnapshotError

from ..snapshots import SnapshotRegistry, _directory


class SnapshotPaths(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.parent = self.base / "registry"
        self.root = self.parent / "user_de" / "registry"
        self.root.mkdir(parents=True)
        self.addCleanup(self.root.chmod, 0o700)
        self.addCleanup(self.parent.chmod, 0o700)
        self.addCleanup(self.root.parent.chmod, 0o700)

    def test_search_only_ancestors(self):
        key = "snapshot_" + "b" * 32
        database = self.root / f"{key}.1.sqlite3"
        with closing(sqlite3.connect(database)) as db:
            db.executescript("CREATE TABLE t(n INTEGER); INSERT INTO t VALUES(42);")
        digest = sha256(database.read_bytes()).hexdigest()
        item = dict(
            snapshot_id=key,
            generation=1,
            label="Fixture",
            refreshed_at="2026-12-31T03:04:05Z",
            sha256=digest,
        )
        manifest = self.root / "manifest.json"
        manifest.write_text(json.dumps(dict(version=1, snapshots=[item])))
        for file in (database, manifest):
            file.chmod(0o400)
        self.root.chmod(0o500)
        # The directory owner in this fixture gets only the Android app's
        # effective search permission. Record the flags even on privileged CI.
        self.parent.chmod(0o111)
        self.root.parent.chmod(0o111)
        with patch.object(os, "open", wraps=os.open) as opened:
            with _directory(self.root) as (fd, _):
                self.assertEqual(set(os.listdir(fd)), {manifest.name, database.name})
        self.assertEqual(
            [call.args[0] for call in opened.call_args_list], list(self.root.parts)
        )
        for i, call in enumerate(opened.call_args_list):
            flags = call.args[1]
            self.assertTrue(flags & os.O_DIRECTORY and flags & os.O_NOFOLLOW)
            self.assertEqual(bool(flags & os.O_PATH), i < len(self.root.parts) - 1)
            if i:
                self.assertIsInstance(call.kwargs["dir_fd"], int)
        registry = SnapshotRegistry(self.root)
        with registry.open_readonly(key, 1, expected_sha256=digest) as db:
            self.assertEqual(db.execute("SELECT n FROM t").fetchone(), (42,))
            with self.assertRaises(sqlite3.DatabaseError):
                db.execute("DELETE FROM t")

    def test_reject_links_and_changed_final_directory(self):
        self.root.chmod(0o550)
        alias = self.base / "alias"
        alias.symlink_to(self.parent, target_is_directory=True)
        leaf = self.base / "leaf"
        leaf.symlink_to(self.root, target_is_directory=True)
        for path in (alias / "user_de" / "registry", leaf):
            with self.assertRaises(SnapshotError), _directory(path):
                self.fail("accepted a symlink")
        with self.assertRaises(SnapshotError) as changed, _directory(self.root):
            self.root.chmod(0o700)
        self.assertEqual(changed.exception.code, "snapshot_stale")
        with self.assertRaises(SnapshotError), _directory(self.root):
            self.fail("accepted a writable registry")
