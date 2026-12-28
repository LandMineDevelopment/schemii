"""Check only the named launcher's offline input boundary. No runtime action."""

import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from schemii.common.admin_config import AdminConfig
from schemii.common.backends import BackendUnavailableError
from schemii.common.backends.registry import BackendRegistry


class IsolatedPublicationTests(unittest.TestCase):
    def test_explicit_mount_failure_prevents_startup(self):
        with patch.dict(
            os.environ, SCHEMII_DUCKDB_BINDING="resource_" + "0" * 32 + ":1"
        ):
            with self.assertRaises(BackendUnavailableError):
                BackendRegistry.from_config(AdminConfig())

    def test_offline_directory_and_stable_identity(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve() / "release one"
            root.mkdir()
            source = root / "duckdb"
            source.write_bytes(b"offline input")
            source.chmod(0o440)

            def identity(path=root, name="lane"):
                probe = subprocess.run(
                    [
                        "bash",
                        "-eu",
                        "-c",
                        """
                        source dev/instances.sh
                        instance_name=$1
                        duckdb_directory=$2
                        instance_duckdb_identity
                    """,
                        "fixture",
                        name,
                        str(path),
                    ],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                return probe.stdout if probe.returncode == 0 else None

            root.chmod(0o550)
            try:
                before = identity()
                self.assertTrue(before)
                self.assertEqual(before, identity())
                self.assertIsNone(identity(name=""))
                link = root.parent / "alias"
                link.symlink_to(root)
                self.assertIsNone(identity(link))
                source.chmod(0o640)
                self.assertIsNone(identity())
                source.chmod(0o440)
                root.chmod(0o750)
                self.assertIsNone(identity())
                for entry in ("duckdb.wal", ".hidden"):
                    extra = root / entry
                    extra.touch()
                    root.chmod(0o550)
                    self.assertIsNone(identity())
                    root.chmod(0o750)
                    extra.unlink()
                replacement = root / "new"
                replacement.write_bytes(source.read_bytes())
                replacement.chmod(0o440)
                replacement.replace(source)
                root.chmod(0o550)
                self.assertTrue(identity())
                self.assertNotEqual(before, identity())
                root.chmod(0o750)
                source.unlink()
                source.symlink_to(root.parent / "outside")
                root.chmod(0o550)
                self.assertIsNone(identity())
            finally:
                root.chmod(0o700)
