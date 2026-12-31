"""Android manifest and domain vectors using synthetic owner records only."""

from dataclasses import asdict, replace
from hashlib import sha256
import json
from unittest import TestCase

from schemii.common.backends.files import WorkingError
from schemii.common.backends.working import AndroidFile, AndroidObject

from .inventory import read_inventory


ROOT = AndroidObject("7", "90", "80000001", "a" * 64)
BACKUP = AndroidObject("7", "91", "ffffffff", "b" * 64)
INSTALLATION = "1" * 64


def entry(n: int) -> dict:
    def record(number: int) -> dict:
        return dict(
            device="7",
            inode=str(number),
            generation=f"{number:08x}",
            creationId=f"{number:064x}",
        )

    return dict(
        writable_id=f"writable_{n:032x}",
        label=f"Café {n}",
        created_at="2024-02-29T23:59:59Z",
        directory=record(1000 + n * 2),
        database=record(1001 + n * 2),
    )


def manifest(*rows: dict) -> bytes:
    doc = dict(version=2, root=asdict(ROOT), databases=rows)
    return json.dumps(doc, ensure_ascii=False, separators=(",", ":")).encode()


def read(raw: bytes, *, root=ROOT, backup=BACKUP, installation=INSTALLATION):
    return read_inventory(
        raw,
        installation=installation,
        expected_pin=sha256(raw).hexdigest(),
        root=root,
        backup_root=backup,
    )


class InventoryTests(TestCase):
    def test_domain_vectors_and_edit_stability(self):
        # sha256sum of literal compact arrays, independently of the JSON codec.
        store = "e0329aa95014728c59ae5a84052f131e0cce26136b7eb25183c4c4e76c8602bc"
        backup = "12b13e689b57ff93855c5ea87432ec475cd9e7d2e50bd195640da051d5e39c07"
        row = entry(1)
        raw = manifest(row)
        image = read(raw)
        self.assertEqual(image.backup, backup)
        expected = AndroidFile(
            store,
            row["writable_id"],
            AndroidObject(**row["directory"]),
            AndroidObject(**row["database"]),
        )
        self.assertEqual(image.files, (expected,))
        edited = read(manifest(entry(2), dict(row, label="Renamed")))
        self.assertEqual(edited.files[0], expected)
        self.assertEqual(edited.backup, backup)
        moved = read(raw, installation="2" * 64)
        self.assertNotEqual(moved.files[0].store, store)
        self.assertNotEqual(moved.backup, backup)
        replaced = read(raw, backup=replace(BACKUP, creationId="c" * 64))
        self.assertEqual(replaced.files, image.files)
        self.assertNotEqual(replaced.backup, backup)
        self.assertIsNone(read(raw, backup=None).backup)

    def test_exact_pin_and_trusted_host_facts(self):
        raw = manifest(entry(1))
        with self.assertRaises(WorkingError):
            read_inventory(
                raw + b"\n",
                installation=INSTALLATION,
                expected_pin=sha256(raw).hexdigest(),
                root=ROOT,
                backup_root=BACKUP,
            )
        with self.assertRaises(WorkingError):
            read(raw, root=replace(ROOT, generation="80000002"))
        with self.assertRaises(WorkingError):
            read(raw, installation="A" * 64)

    def test_size_and_entry_limits_apply_independently(self):
        rows = [entry(i) for i in range(129)]
        self.assertLess(len(manifest(*rows)), 65536)
        padded = manifest(*rows[:128]).ljust(65536)
        self.assertEqual(len(read(padded).files), 128)
        for invalid in (manifest(), manifest(*rows), padded + b" "):
            with self.assertRaises(WorkingError):
                read(invalid)

    def test_reject_ambiguous_or_mixed_documents_and_invalid_fields(self):
        row = entry(1)
        raw = manifest(row)
        database = row["database"]
        for bad in (
            raw.replace(b'"version":2', b'"version":1'),
            raw.replace(b'"version":2', b'"version":2.0'),
            raw.replace(b'"version":2', b'"version":2,"pin":null'),
            raw.replace(b'"device":"7"', b'"device":"7","device":"7"', 1),
            raw.replace(b"Caf", b"\xff"),
            manifest(dict(row, birth="-")),
            manifest(dict(row, database=dict(database, inode="01"))),
            manifest(dict(row, directory=dict(row["directory"], device="8"))),
            manifest(dict(row, writable_id="snapshot_" + "a" * 32)),
            manifest(dict(row, label="bad／name")),
            manifest(dict(row, created_at="2023-02-29T12:30:00Z")),
            manifest(dict(row, created_at="2024-2-29T12:30:00Z")),
        ):
            with self.subTest(bad=bad), self.assertRaises(WorkingError):
                read(bad)

    def test_collisions_include_normalized_labels_and_both_roots(self):
        first, other = entry(1), entry(2)
        for duplicate in (
            dict(other, writable_id=first["writable_id"]),
            dict(other, label="CAFE\u0301 1"),
            dict(other, directory=dict(other["directory"], creationId=ROOT.creationId)),
            dict(other, database=dict(other["database"], inode=BACKUP.inode)),
            dict(other, directory=first["database"]),
        ):
            with self.subTest(duplicate=duplicate), self.assertRaises(WorkingError):
                read(manifest(first, duplicate))
        with self.assertRaises(WorkingError):
            read(manifest(first), backup=ROOT)
