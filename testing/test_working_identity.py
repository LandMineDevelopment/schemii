"""Offline compatibility vectors for working-file evidence and alias exclusion."""

from dataclasses import asdict, replace
from unittest import TestCase

from schemii.common.backends import TargetIdentity, TargetResource
from schemii.common.backends.files import WorkingError, WritableInfo
from schemii.common.backends.working import (
    AndroidFile,
    AndroidObject,
    StoreImage,
    WorkingFile,
    WorkingIdentity,
    physical_key,
    read_file,
)
from schemii.common.backends.working_import import ImportBatch, ImportPlan
from schemii.common.connections.operations import TargetBinding

STORE = "a" * 64
RESOURCE = "writable_" + "b" * 32
LINUX = WorkingFile(STORE, RESOURCE, 42, 17, "2026-01-02 03:04:05 +0000")
ANDROID = AndroidFile(
    STORE,
    RESOURCE,
    AndroidObject("42", "17", "00000001", "c" * 64),
    AndroidObject("42", "18446744073709551615", "09abcdef", "d" * 64),
)


def plan(file: WorkingIdentity) -> ImportPlan:
    target = TargetResource("sqlite", (file.resource,))
    identity = TargetIdentity(target, "owner", "profile", 1, "writer")
    return ImportPlan(
        ImportBatch("ledger", ("id",), ((7,),)),
        file,
        TargetBinding("actor", "schemii", identity),
        "writer",
        1,
        "d" * 64,
        "e" * 64,
        "f" * 64,
    )


class WorkingIdentityTests(TestCase):
    def test_untagged_linux_vectors(self):
        doc = dict(
            store=STORE, resource=RESOURCE, device=42, inode=17, birth=LINUX.birth
        )
        self.assertEqual(asdict(LINUX), doc)
        self.assertEqual(read_file(doc), LINUX)
        self.assertEqual(physical_key(LINUX), "42:17:2026-01-02 03:04:05 +0000")
        self.assertEqual(
            plan(LINUX).digest,
            "0c608928ba4dd2055c0f7ab61286b4e0885c0adf1af40e433b5b73335a83a88f",
        )

    def test_android_approval_binds_directory_but_alias_key_follows_database(self):
        self.assertEqual(read_file(asdict(ANDROID)), ANDROID)
        key = physical_key(ANDROID)
        self.assertEqual(
            key, "22ecd116874b51cb149cf1b96a1e35f1c81c07ed0c6d8176e442deeff158e0d0"
        )
        directory = replace(ANDROID.directory, creationId="e" * 64)
        moved = replace(ANDROID, directory=directory)
        self.assertNotEqual(plan(moved).digest, plan(ANDROID).digest)
        alias = replace(moved, store="f" * 64, resource="writable_" + "a" * 32)
        self.assertEqual(physical_key(alias), key)
        for change in (dict(generation="09abcdee"), dict(creationId="f" * 64)):
            db = replace(ANDROID.database, **change)
            self.assertNotEqual(physical_key(replace(ANDROID, database=db)), key)

    def test_closed_shapes_and_canonical_values(self):
        linux, android = asdict(LINUX), asdict(ANDROID)
        invalid = [
            None,
            linux | {"version": 1},
            linux | {"device": True},
            linux | {"birth": "-"},
            android | {"birth": "-"},
            {k: v for k, v in android.items() if k != "version"},
            *(android | {"version": v} for v in (1, 2.0, "2", 3)),
        ]
        for patch in (
            {"extra": 1},
            {"inode": "0"},
            {"device": 42},
            {"device": "43"},
            {"inode": "01"},
            {"device": "٤٢"},
            {"inode": str(2**64)},
            {"generation": "0ABCDEF1"},
            {"generation": "1234567"},
            {"creationId": "a" * 63},
            {"creationId": ANDROID.directory.creationId},
            {"inode": "17"},
        ):
            invalid.append(android | {"database": android["database"] | patch})
        for doc in invalid:
            with self.subTest(doc=doc), self.assertRaises(WorkingError):
                read_file(doc)

    def test_inventory_rejects_mixed_versions_and_cross_entry_aliases(self):
        resource = "writable_" + "a" * 32
        first = WritableInfo(RESOURCE, "First"), ANDROID
        second = WritableInfo(resource, "Second")
        directory = AndroidObject("42", "18", "00000002", "e" * 64)
        database = AndroidObject("42", "19", "00000003", "f" * 64)
        other = AndroidFile(STORE, resource, directory, database)
        image = StoreImage((first, (second, other)), None)
        self.assertEqual(image.files, (other, ANDROID))
        linux = replace(LINUX, resource=resource, birth="different birth")
        with self.assertRaises(WorkingError):
            StoreImage(((first[0], LINUX), (second, linux)), None)
        for file in (
            replace(linux, inode=20),
            replace(other, database=replace(database, inode=ANDROID.directory.inode)),
            replace(
                other,
                directory=replace(directory, creationId=ANDROID.database.creationId),
            ),
        ):
            with self.assertRaises(WorkingError):
                StoreImage((first, (second, file)), None)
