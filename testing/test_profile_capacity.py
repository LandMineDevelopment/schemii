"""Concurrent immutable operations share a pin, but deletion stays exclusive."""

import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from threading import RLock
from types import SimpleNamespace

from schemii.common.backends import TargetIdentity, TargetOperation, TargetResource
from schemii.common.backends.files import SnapshotReadError
from schemii.common.connections.access import Decision, open_operation
from schemii.common.connections.models import ManagedSnapshotMetadata
from schemii.common.connections.operations import TargetBinding
from schemii.common.connections.service import ConnectionService
from schemii.common.connections.store import (
    ConnectionNotFoundError,
    InMemoryConnectionRepository,
)


class SnapshotAdmission(unittest.TestCase):
    def test_reads_overlap_and_deletion_waits_for_delivery(self):
        store = InMemoryConnectionRepository()
        profile = store.create_file(
            ManagedSnapshotMetadata(
                backend="sqlite",
                profile_version=1,
                name="Archive",
                snapshot_id="snapshot_" + "a" * 32,
                generation=1,
            ),
            sha256="1" * 64,
        )
        # Exercise operation lifetime and real in-memory deletion. No database I/O.
        service = ConnectionService(
            store, (), backends=SimpleNamespace(open=lambda *_: nullcontext())
        )
        service.set_authority(
            SimpleNamespace(
                enabled=True,
                is_admin=lambda _: True,
                store=SimpleNamespace(factory=None, lock=RLock()),
            )
        )
        identity = TargetIdentity(
            TargetResource("sqlite", (profile.snapshot_id,), 1),
            profile.owner_id,
            profile.id,
            profile.revision,
            "reader",
        )

        def operation(actor):
            def check(_):
                binding = TargetBinding(actor, "schemii", identity)
                return Decision(binding, file=store.resolve_file(profile.id))

            return open_operation(service, TargetOperation.CONSOLE_READ, check)

        def read():
            with operation("reader") as target:
                return target.binding.identity

        def remove():
            service.snapshots.delete("administrator", profile.id, profile.revision)

        with ThreadPoolExecutor(max_workers=1) as worker:
            with operation("author"):
                self.assertEqual(worker.submit(read).result(timeout=2), identity)
                with self.assertRaises(SnapshotReadError) as error:
                    worker.submit(remove).result(timeout=2)
                self.assertEqual(error.exception.code, "snapshot_busy")
            with service._lock_for(profile.owner_id, profile.id).mutation(profile.id):
                with self.assertRaises(SnapshotReadError) as error:
                    worker.submit(read).result(timeout=2)
                self.assertEqual(error.exception.code, "snapshot_busy")
            worker.submit(remove).result(timeout=2)
            with self.assertRaises(ConnectionNotFoundError):
                read()
