"""Concurrent immutable operations share a pin, but deletion stays exclusive."""

import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from threading import RLock
from types import SimpleNamespace

from schemii.common.auth.store import AuthStore
from schemii.common.backends import TargetIdentity, TargetOperation, TargetResource
from schemii.common.backends.files import SnapshotReadError
from schemii.common.connections.access import Decision, open_operation
from schemii.common.connections.models import ManagedSnapshotMetadata
from schemii.common.connections.operations import TargetBinding, TargetPermissions
from schemii.common.connections.service import ConnectionService
from schemii.common.connections.store import (
    ConnectionNotFoundError,
    InMemoryConnectionRepository,
)
from schemii.schemii.console.snapshot_reads import ReadScope, SnapshotReads


class SnapshotAdmission(unittest.TestCase):
    def setUp(self):
        self.store = InMemoryConnectionRepository()
        self.profile = self.store.create_file(
            ManagedSnapshotMetadata(
                backend="sqlite",
                profile_version=1,
                name="Archive",
                snapshot_id="snapshot_" + "a" * 32,
                generation=1,
            ),
            sha256="1" * 64,
        )

    def test_retained_revision_survives_until_grant_removal_commits(self):
        profile = self.profile
        identity = TargetIdentity(
            TargetResource("sqlite", (profile.snapshot_id,), 1),
            profile.owner_id,
            profile.id,
            profile.revision,
            "read_only",
        )
        grant = dict(
            owner_id=profile.owner_id,
            connection_id=profile.id,
            role_id="reader",
            allow_authoring=True,
        )
        bind = AuthStore().observe_grants("alice", "schemii", profile.id)
        rights = bind(TargetPermissions(role_id="reader", grant_revision=7))
        scope = ReadScope(
            "sheet", TargetBinding("alice", "schemii", identity), "1" * 64, rights
        )
        reads = SnapshotReads()
        self.addCleanup(reads.close)

        def granted(_actors):
            return {"alice": iter([("source", grant)])}

        for action in ("unrelated", "rollback", "commit"):
            with self.subTest(action=action):
                token = reads.reserve(
                    "alice",
                    "sheet",
                    TargetOperation.CONSOLE_READ,
                    check=lambda *_: scope,
                )
                commit = reads.grants_changing(
                    granted, granted if action == "unrelated" else lambda _: {}
                )
                if action == "commit":
                    self.assertIsNotNone(commit)
                    commit()
                self.assertEqual(
                    reads.cancel("alice", "sheet", token.read_id), action != "commit"
                )

    def test_reads_overlap_and_deletion_waits_for_delivery(self):
        store, profile = self.store, self.profile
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
