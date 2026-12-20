"""Offline operator helper for start.sh. No application packages needed on the host."""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import stat
import sys
from tempfile import TemporaryDirectory

if __name__ == "__main__":  # start.sh uses python -I
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from dev.sqlite_storage import (
    GID,
    MAX_FILE,
    MAX_MANIFEST,
    STAMP,
    InvalidStorage as InvalidSnapshot,
    check_sqlite,
    label_key,
    read_file,
    require,
    source_copy as copy_seed,
    sqlite3,
    store_for,
    sync_directory,
    write_new,
)

MAX_GENERATION = 2**63 - 1


def source_copy(source: Path, stores: Path) -> bytes:
    return copy_seed(source, stores, read_file)


def filename(entry: dict) -> str:
    return f"{entry['snapshot_id']}.{entry['generation']}.sqlite3"


def unique_keys(pairs: list[tuple]) -> dict:
    result = dict(pairs)
    require(len(result) == len(pairs))
    return result


def read_set(root: Path) -> list[dict]:
    info = root.lstat()
    require(
        stat.S_ISDIR(info.st_mode)
        and info.st_uid == os.geteuid()
        and info.st_gid == GID
        and stat.S_IMODE(info.st_mode) == 0o550
        and root.resolve(strict=True) == root,
        "unexpected snapshot directory owner or permissions",
    )
    raw = read_file(root / "manifest.json", MAX_MANIFEST, 0o440)
    manifest = json.loads(raw.decode("utf-8"), object_pairs_hook=unique_keys)
    require(isinstance(manifest, dict) and set(manifest) == {"version", "snapshots"})
    require(type(manifest["version"]) is int and manifest["version"] == 1)
    entries = manifest["snapshots"]
    require(isinstance(entries, list) and len(entries) <= 128)
    expected = {"manifest.json"}
    ids: set[str] = set()
    labels: set[str] = set()
    for entry in entries:
        require(
            isinstance(entry, dict)
            and set(entry)
            == {"snapshot_id", "label", "generation", "refreshed_at", "sha256"}
        )
        key, generation = entry["snapshot_id"], entry["generation"]
        require(re.fullmatch("snapshot_[0-9a-f]{32}", key) and key not in ids)
        require(type(generation) is int and 1 <= generation <= MAX_GENERATION)
        label = label_key(entry["label"])
        require(label not in labels)
        stamp = entry["refreshed_at"]
        require(datetime.strptime(stamp, STAMP).strftime(STAMP) == stamp)
        require(re.fullmatch("[0-9a-f]{64}", entry["sha256"]))
        ids.add(key)
        labels.add(label)
        expected.add(filename(entry))
    identities = set()
    for item in root.iterdir():
        require(item.name in expected, "unexpected snapshot files")
        expected.remove(item.name)
        info = item.lstat()
        identity = (info.st_dev, info.st_ino)
        require(identity not in identities, "snapshot files must be independent")
        identities.add(identity)
    require(not expected, "missing snapshot files")
    return entries


def checked_data(root: Path, entry: dict) -> bytes:
    data = read_file(root / filename(entry), MAX_FILE, 0o440)
    require(
        hashlib.sha256(data).hexdigest() == entry["sha256"],
        "snapshot checksum mismatch",
    )
    return data


def publish(
    store: Path,
    current: Path | None,
    entries: list[dict],
    changed: dict | None,
    data: bytes,
) -> None:
    # Only the selector is replaced in place. An interrupted copy cannot mix
    # generations or affect the last published directory.
    raw = json.dumps(
        {"version": 1, "snapshots": entries},
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode()
    require(len(raw) <= MAX_MANIFEST, "snapshot manifest exceeds 64 KiB")
    with TemporaryDirectory(dir=store) as temporary:
        stage = Path(temporary) / "data"
        stage.mkdir(mode=0o700)
        for entry in entries:
            destination = stage / filename(entry)
            if entry is changed:
                write_new(destination, data)
                check_sqlite(destination)
            else:
                assert current is not None
                write_new(destination, checked_data(current, entry))
        write_new(stage / "manifest.json", raw)
        os.chown(stage, -1, GID)
        identifier = secrets.token_hex(16)
        selector = Path(temporary) / "current"
        write_new(selector, identifier.encode(), 0o600)
        # Moving between parents requires write access to the moved directory.
        # Seal and verify it before switching the selector.
        published = stage.rename(store / identifier)
        published.chmod(0o550)
        require(read_set(published) == entries)
        for entry in entries:
            checked_data(published, entry)
        sync_directory(published)
        sync_directory(store)
        selector.replace(store / "current")
        sync_directory(store)


def manage(primary: Path, name: str, action: str, *args: str) -> None:
    adding = action == "--snapshot-add"
    store = store_for(primary, name, adding)
    selector = store / "current"
    current = None
    entries: list[dict] = []
    if not adding or any(store.iterdir()):
        identifier = read_file(selector, 32, 0o600).decode("ascii")
        require(re.fullmatch("[0-9a-f]{32}", identifier))
        current = store / identifier
        entries = read_set(current)
    if action in ("--mount", "--snapshot-list"):
        assert current is not None
        for entry in entries:
            checked_data(current, entry)
        if action == "--mount":
            require(entries, "provision a snapshot before enabling the mount")
            print(current)
        else:
            for entry in entries:
                print(
                    entry["snapshot_id"],
                    entry["generation"],
                    entry["refreshed_at"],
                    "read_only",
                    entry["label"],
                    sep="\t",
                )
        return

    if adding:
        source, label = args
        key = label_key(label)
        require(
            all(label_key(entry["label"]) != key for entry in entries),
            "choose a unique snapshot label",
        )
        require(len(entries) < 128, "snapshot limit reached")
        item: dict = {
            "snapshot_id": "snapshot_" + secrets.token_hex(16),
            "generation": 0,
            "label": label,
        }
        entries.append(item)
    else:
        require(action in ("--snapshot-refresh", "--snapshot-retire"))
        assert current is not None
        item = next((entry for entry in entries if entry["snapshot_id"] == args[0]), {})
        require(item, "unknown snapshot ID")
        checked_data(current, item)
        if action == "--snapshot-retire":
            entries.remove(item)
            publish(store, current, entries, None, b"")
            print("Retired", item["snapshot_id"])
            return
        source = args[1]
    require(item["generation"] < MAX_GENERATION, "snapshot generation limit reached")
    data = source_copy(Path(source), primary / ".schemii/sqlite-snapshots")
    item.update(
        generation=item["generation"] + 1,
        refreshed_at=datetime.now(timezone.utc).strftime(STAMP),
        sha256=hashlib.sha256(data).hexdigest(),
    )
    publish(store, current, entries, item, data)
    print("Published", item["snapshot_id"], "generation", item["generation"])


if __name__ == "__main__":
    os.umask(0o077)
    try:
        manage(Path(sys.argv[1]), *sys.argv[2:])
    except InvalidSnapshot as exc:
        sys.exit(f"SQLite provisioning failed: {exc}")
    except FileNotFoundError:
        sys.exit(
            "SQLite provisioning failed: missing source, store or selected file. "
            "Use --snapshot-add for a new installation or recover a verified copy."
        )
    except (OSError, ValueError, TypeError, RecursionError, sqlite3.Error):
        sys.exit(
            "SQLite provisioning failed: check private storage, manifest and snapshot integrity"
        )
