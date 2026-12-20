"""Physical identity, journal, directory and permission controls."""

from contextlib import closing
from dataclasses import asdict
import json
import os
from pathlib import Path
import sqlite3

import pytest

from schemii.common.sqlite import writable
from tests.test_writable_provisioning import (
    active,
    add,
    invoke,
    primary as primary,
    seed as seed,
)


@pytest.fixture
def mounted(primary, seed, monkeypatch):
    key = add(primary, seed)
    root = active(primary)
    pin = invoke(primary, "--mount").split("\t")[1]
    monkeypatch.setattr(writable, "MOUNT", root)
    monkeypatch.setenv("SCHEMII_SQLITE_WRITABLE_ROOT", str(root))
    monkeypatch.setenv("SCHEMII_SQLITE_WRITABLE_PIN", pin)
    return root / key / writable.DATABASE


def test_only_labels_and_opaque_ids_are_available(mounted, monkeypatch):
    (item,) = writable.list_databases()
    assert asdict(item) == {"writable_id": mounted.parent.name, "label": "Demo"}
    with closing(sqlite3.connect(mounted)) as db:
        db.execute("CREATE TABLE edits(x)")
    assert writable.list_databases() == (item,)
    monkeypatch.setenv("SCHEMII_SQLITE_WRITABLE_PIN", "0" * 64)
    with pytest.raises(writable.InvalidStorage):
        writable.list_databases()
    monkeypatch.setenv("SCHEMII_SQLITE_WRITABLE_ROOT", "file:///tmp")
    with pytest.raises(writable.InvalidStorage):
        writable.list_databases()
    monkeypatch.delenv("SCHEMII_SQLITE_WRITABLE_ROOT")
    assert writable.list_databases() == ()


@pytest.mark.parametrize(
    "failure",
    [
        "replacement",
        "birth",
        "directory-link",
        "file-link",
        "hardlink",
        "missing",
        "manifest-link",
        "manifest-mode",
        "duplicate",
        "unknown",
        "oversize",
        "folder-mode",
        "file-mode",
        "root-mode",
        "invalid-header",
        "wal",
        "-shm",
        "-wal",
        "journal-link",
        "foreign-journal",
        "unexpected",
        "extra-database",
    ],
)
def test_reject_changed_files_and_incompatible_storage(mounted, seed, failure):
    folder = mounted.parent
    root = folder.parent
    manifest = root / "manifest.json"
    journal = folder / writable.JOURNAL
    if failure == "replacement":
        replacement = seed.parent / "identical"
        replacement.write_bytes(mounted.read_bytes())
        replacement.chmod(0o660)
        replacement.replace(mounted)
    elif failure in ("birth", "duplicate", "unknown", "oversize"):
        body = json.loads(manifest.read_bytes())
        (record,) = body["databases"]
        if failure == "birth":
            record["birth"] = "different"
        elif failure == "duplicate":
            body["databases"].append(record)
        elif failure == "unknown":
            record["path"] = str(seed)
        manifest.chmod(0o640)
        manifest.write_bytes(
            b"x" * (65536 + 1) if failure == "oversize" else json.dumps(body).encode()
        )
        manifest.chmod(0o440)
    elif failure in ("directory-link", "manifest-link", "file-link"):
        target = {
            "directory-link": folder,
            "manifest-link": manifest,
            "file-link": mounted,
        }[failure]
        moved = target.rename(seed.parent / "moved")
        target.symlink_to(moved, target_is_directory=moved.is_dir())
    elif failure == "hardlink":
        (seed.parent / "alias").hardlink_to(mounted)
    elif failure == "missing":
        mounted.unlink()
    elif failure == "manifest-mode":
        manifest.chmod(0o660)
    elif failure == "folder-mode":
        folder.chmod(0o770)
    elif failure == "root-mode":
        root.chmod(0o770)
    elif failure == "file-mode":
        mounted.chmod(0o666)
    elif failure == "invalid-header":
        mounted.write_bytes(b"bad")
    elif failure == "wal":
        with closing(sqlite3.connect(mounted)) as db:
            db.execute("PRAGMA journal_mode=WAL")
    elif failure.startswith("-"):
        Path(str(mounted) + failure).touch()
    elif failure == "journal-link":
        journal.symlink_to(seed)
    elif failure == "foreign-journal":
        journal.touch(mode=0o600)
    elif failure == "unexpected":
        (folder / "unsafe").touch()
    elif failure == "extra-database":
        (root / "other").touch()
    with pytest.raises((writable.InvalidStorage, OSError)):
        writable.inventory(root)
    if failure == "missing":
        assert not mounted.exists()


@pytest.mark.parametrize("kind", ["nfs", "tmpfs", "overlayfs", "unknown"])
def test_incompatible_filesystems_are_refused(monkeypatch, kind):
    monkeypatch.setattr(writable, "_stat", lambda *args: kind)
    with pytest.raises(writable.InvalidStorage, match="persistent local"):
        writable.check_filesystem(Path("/"))


def test_substitution_during_open_is_detected(mounted, seed, monkeypatch):
    original = os.open

    def swap(path, *args, **kwargs):
        if path == mounted:
            seed.replace(mounted)
        return original(path, *args, **kwargs)

    monkeypatch.setattr(os, "open", swap)
    with pytest.raises(writable.InvalidStorage):
        writable.list_databases()
