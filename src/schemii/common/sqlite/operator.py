"""Offline operator only. Invoked by start.sh while holding the lifecycle locks."""

from __future__ import annotations

from contextlib import nullcontext
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import secrets
import subprocess
import sys
from tempfile import TemporaryDirectory

if __name__ == "__main__":
    # -I excludes the current directory, ambient packages and PYTHONPATH.
    root = Path(__file__).resolve().parents[4]
    sys.path[:0] = [str(root), str(root / "src")]

from dev.sqlite_storage import (
    GID,
    InvalidStorage,
    check_sqlite,
    label_key,
    operator_directory,
    read_file,
    require,
    source_copy,
    sqlite3,
    store_for,
    sync_directory,
    write_new,
)
from schemii.common.sqlite import writable


def manifest(entries: list[dict]) -> bytes:
    raw = json.dumps(
        {"version": 1, "databases": entries}, ensure_ascii=False, separators=(",", ":")
    ).encode()
    writable.parse_manifest(raw)
    return raw


def initialize(store: Path) -> None:
    with TemporaryDirectory(dir=store) as temp:
        active = Path(temp) / "active"
        active.mkdir()
        os.chown(active, -1, GID)
        active.chmod(0o750)
        write_new(active / "manifest.json", manifest([]))
        sync_directory(active)
        active.rename(store / "active")
        sync_directory(store)


def publish(active: Path, entries: list[dict], source: Path, destination: Path) -> None:
    # One offline directory move keeps the main file and any journal together.
    # If interrupted between renames, the inventory mismatch blocks mounting.
    with TemporaryDirectory(dir=active.parent) as temp:
        pending = Path(temp) / "manifest.json"
        write_new(pending, manifest(entries))
        require(not os.path.lexists(destination), "writable ID already exists")
        source.rename(destination)
        try:
            sync_directory(destination.parent)
            sync_directory(source.parent)
            pending.replace(active / "manifest.json")
        except BaseException:
            destination.rename(source)
            raise
        sync_directory(active)


def add(active: Path, entries: list[dict], data: bytes, label: str) -> str:
    normalized = label_key(label)
    require(
        all(label_key(item["label"]) != normalized for item in entries),
        "choose a unique writable label",
    )
    require(len(entries) < writable.MAX_ENTRIES, "writable database limit reached")
    key = "writable_" + secrets.token_hex(16)
    require(not os.path.lexists(active.parent / "retired" / key))
    with TemporaryDirectory(dir=active.parent) as temp:
        folder = Path(temp) / key
        folder.mkdir()
        database = folder / writable.DATABASE
        write_new(database, data, 0o660)
        check_sqlite(database)
        require(read_file(database, len(data), 0o660) == data, "working copy changed")
        os.chown(folder, -1, GID)
        folder.chmod(0o3770)
        sync_directory(folder)
        item = {
            "writable_id": key,
            "label": label,
            "created_at": datetime.now(timezone.utc).strftime(writable.STAMP),
            **writable.identity(database),
        }
        publish(active, [*entries, item], folder, active / key)
    return key


def manage(primary: Path, name: str, action: str, *args: str) -> None:
    adding = action == "--writable-add"
    store = store_for(primary, name, adding, writable=True)
    writable.check_filesystem(store)
    if adding and not any(store.iterdir()):
        initialize(store)
    active = store / "active"
    info = operator_directory(active).stat()
    require(info.st_gid == GID and info.st_dev == store.stat().st_dev)
    if action in ("--select", "--mount"):
        if action == "--select":
            entries, pin = writable.selection(active)
        else:
            with writable.exclusive(active):
                entries, pin = writable.inventory(active)
        require(entries, "provision a writable copy before enabling the mount")
        require(str(active).isprintable(), "invalid installation directory")
        print(GID, pin, active, sep="\t")
        return

    listing = action == "--writable-list"
    with nullcontext() if listing else writable.exclusive(active):
        retiring = args[0] if action == "--writable-retire" else None
        entries, _ = writable.inventory(active, retiring=retiring, live=listing)
        if listing:
            for entry in entries:
                print(
                    entry["writable_id"],
                    entry["created_at"],
                    "writable",
                    entry["label"],
                    sep="\t",
                )
        elif adding:
            source, label = args
            data = source_copy(Path(source), primary / ".schemii")
            key = add(active, entries, data, label)
            print("Published", key)
        else:
            if not retiring:
                raise InvalidStorage("invalid writable management action")
            remaining = [item for item in entries if item["writable_id"] != retiring]
            require(len(remaining) < len(entries), "unknown writable ID")
            retired = operator_directory(store / "retired", create=True, private=True)
            publish(active, remaining, active / retiring, retired / retiring)
            print("Retired", retiring)


if __name__ == "__main__":
    os.umask(0o077)
    try:
        manage(Path(sys.argv[1]), *sys.argv[2:])
    except (InvalidStorage, writable.InvalidStorage) as exc:
        sys.exit(f"SQLite writable provisioning failed: {exc}")
    except FileNotFoundError:
        sys.exit(
            "SQLite writable provisioning failed: missing source, store or working file"
        )
    except (
        OSError,
        ValueError,
        TypeError,
        RecursionError,
        sqlite3.Error,
        subprocess.SubprocessError,
    ):
        sys.exit(
            "SQLite writable provisioning failed: check storage, manifest and SQLite integrity"
        )
