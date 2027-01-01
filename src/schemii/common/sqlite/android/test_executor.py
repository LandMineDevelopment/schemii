"""Signed startup checks never select a host from the wire or open a database."""

from socket import socketpair
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

from . import executor
from .protocol import Bootstrap


class AttachmentTests(TestCase):
    boot = Bootstrap(*(str(n) * 64 for n in range(1, 6)))

    def refused(self):
        host = Mock(epoch=self.boot.epoch)
        channel, peer = socketpair()
        with channel, peer:
            with self.assertRaisesRegex(
                executor.OwnerUnavailable, "^SQLite owner attachment refused$"
            ):
                executor.attach(channel, self.boot, host)
            host.invalidate.assert_called_once_with(self.boot.epoch)
            self.assertEqual(channel.fileno(), -1)
            self.assertEqual(peer.recv(1), b"")

    def test_no_desktop_fallback(self):
        with patch.object(executor, "import_module") as load:
            self.refused()
            load.assert_not_called()

    def test_cached_source_is_denied_even_with_closed_import_paths(self):
        with (
            patch.object(executor, "_isolated"),
            patch.object(executor, "import_module") as load,
        ):
            self.refused()
            load.assert_not_called()

    def test_unpaired_host_cannot_attach_or_start_native_probes(self):
        control = Mock(V1="0" * 64)
        with (
            patch.object(executor, "_isolated"),
            patch.object(executor, "_check_cache"),
            patch.object(executor, "import_module", return_value=control),
            patch.object(executor, "_read_probe") as probe,
        ):
            self.refused()
            probe.assert_not_called()
            control.Control.assert_not_called()

    def test_missing_native_dependency_closes_before_attach(self):
        control = Mock(V1=executor.CONTRACT)
        with (
            patch.object(executor, "_isolated"),
            patch.object(executor, "_check_cache"),
            patch.object(executor, "import_module", return_value=control),
            patch.object(
                executor,
                "_metadata_probe",
                side_effect=ImportError("private loader diagnostics"),
            ),
            patch("sqlite3.connect") as connect,
        ):
            self.refused()
            connect.assert_not_called()
            control.Control.assert_not_called()

    def test_native_modules_must_be_registered_builtins(self):
        spec = SimpleNamespace(loader=executor.FrozenImporter)
        with patch.dict(
            executor.sys.modules, {"_sqlite3": SimpleNamespace(__spec__=spec)}
        ):
            with self.assertRaises(executor.OwnerUnavailable):
                executor._native_modules()
