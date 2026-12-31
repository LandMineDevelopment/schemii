"""Persisted reviews and physical custody must bind the same complete evidence."""

from dataclasses import replace
import json
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch
from uuid import UUID

from schemii.common.backends import TargetIdentity, TargetOperation, TargetResource
from schemii.common.backends.files import WorkingError
from schemii.common.backends.working import WorkingFile
from schemii.common.connections.models import SCHEMII_CONNECTION_OWNER_ID
from schemii.common.connections.operations import TargetBinding
from schemii.common.metadata.working_identity import file_columns, stored_file
from schemii.schemii.migrations import working_repository as reviews
from testing.test_working_identity import ANDROID


def review():
    file = WorkingFile(
        "a" * 64, "writable_" + "b" * 32, 7, 8, "2025-02-03 04:05:06.000000000 +0000"
    )
    identity = TargetIdentity(
        TargetResource("sqlite", (file.resource,)),
        SCHEMII_CONNECTION_OWNER_ID,
        "work_" + "1" * 32,
        1,
        "working",
    )
    return reviews.WorkingReview(
        UUID(int=1),
        TargetBinding("actor", "schemii", identity),
        "sw_" + "2" * 32,
        3,
        "4" * 64,
        "5" * 64,
        "role",
        TargetOperation.MIGRATION_APPLY,
        file,
        "6" * 64,
        None,
    )


class ReviewIdentityTests(TestCase):
    def read(self, original, content):
        cursor = Mock()
        saved = SimpleNamespace(id=original.workspace_id, binding=original.binding)
        cursor.fetchone.return_value = dict(
            workspace_id=saved.id, digest=original.digest, content=content.decode()
        )
        with patch.object(reviews.snapshot_store, "summary", return_value=saved):
            return reviews._read(cursor, "actor", original.id)

    def test_old_review_digest_and_both_shapes_round_trip(self):
        linux = review()
        self.assertEqual(
            linux.digest,
            "8cbef6cc8e5f35cf0fa1fbaab888542107343017d6eca0d7a954f0ed85845b44",
        )
        for original in (linux, replace(linux, file=ANDROID)):
            self.assertEqual(self.read(original, original.canonical()), original)
            with self.assertRaises(WorkingError):
                self.read(
                    original,
                    original.canonical().replace(b'"file":', b'"file":null,"file":'),
                )

    def test_restored_directory_or_database_invalidates_approval(self):
        original = replace(review(), file=ANDROID)
        for other in (
            review().file,
            replace(ANDROID, directory=replace(ANDROID.directory, creationId="f" * 64)),
            replace(ANDROID, database=replace(ANDROID.database, creationId="f" * 64)),
        ):
            with self.assertRaises(WorkingError):
                self.read(original, replace(original, file=other).canonical())

    def test_custody_checks_index_columns_against_evidence(self):
        d, i, birth, raw = file_columns(ANDROID)
        assert raw is not None
        row = dict(
            writable_id=ANDROID.resource,
            device=d,
            inode=i,
            birth=birth,
            android_file=json.loads(raw),
        )
        self.assertEqual(stored_file(ANDROID.store, row), ANDROID)
        for changes in (
            dict(writable_id="writable_" + "9" * 32),
            dict(device=d + 1),
            dict(inode=i - 1),
            dict(birth="-"),
            dict(android_file=None),
            dict(android_file={}),
        ):
            with self.assertRaises(WorkingError):
                stored_file(ANDROID.store, row | changes)
