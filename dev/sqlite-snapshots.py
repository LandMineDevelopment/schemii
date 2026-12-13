"""Offline operator helper for start.sh. No application packages needed on the host."""

from __future__ import annotations

from contextlib import closing
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import pwd
import re
import secrets
import stat
import sys
from tempfile import TemporaryDirectory
import time
import unicodedata

try:
    import sqlite3
except ImportError:
    sys.exit("SQLite provisioning requires a host Python installation with sqlite3")

MAX_FILE = 64 * 1024**2
MAX_MANIFEST = 64 * 1024
MAX_GENERATION = 2**63 - 1
GID = pwd.getpwuid(os.geteuid()).pw_gid  # never inherit a transient launch group
STAMP = "%Y-%m-%dT%H:%M:%SZ"


class InvalidSnapshot(ValueError):
    pass


def require(valid: object, message: str = "invalid snapshot set") -> None:
    if not valid:
        raise InvalidSnapshot(message)


def sync_directory(directory: Path) -> None:
    fd = os.open(directory, os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def operator_directory(
    path: Path, create: bool = False, *, private: bool = False
) -> Path:
    if create and not path.exists():
        path.mkdir(mode=0o700)
        sync_directory(path.parent)
    info = path.lstat()
    require(
        stat.S_ISDIR(info.st_mode)
        and info.st_uid == os.geteuid()
        and not info.st_mode & 0o022
        and (not private or stat.S_IMODE(info.st_mode) == 0o700)
        and path.resolve(strict=True) == path,
        "snapshot storage must be operator-owned without links or shared write access",
    )
    return path


def write_new(path: Path, data: bytes, mode: int = 0o440) -> None:
    with path.open("xb") as stream:
        stream.write(data)
        stream.flush()
        os.fchown(stream.fileno(), -1, GID)
        os.fchmod(stream.fileno(), mode)
        os.fsync(stream.fileno())


def read_file(path: Path, limit: int, mode: int | None = None) -> bytes:
    """Pin the source, detect replacement or writes and never open a device or FIFO."""
    before = path.lstat()
    require(
        stat.S_ISREG(before.st_mode)
        and before.st_nlink == 1
        and 0 < before.st_size <= limit
        and path.resolve(strict=True) == path,
        "expected a bounded regular file without links",
    )
    if mode is not None:
        require(
            before.st_uid == os.geteuid()
            and before.st_gid == GID
            and stat.S_IMODE(before.st_mode) == mode,
            "unexpected snapshot file owner or permissions",
        )

    def unchanged(info: os.stat_result) -> bool:
        return (
            os.path.samestat(before, info)
            and before.st_ctime_ns == info.st_ctime_ns
            and before.st_mtime_ns == info.st_mtime_ns
            and before.st_size == info.st_size
        )

    with os.fdopen(
        os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb"
    ) as stream:
        require(unchanged(os.fstat(stream.fileno())), "snapshot changed before copy")
        data = stream.read(before.st_size + 1)
        require(
            len(data) == before.st_size
            and unchanged(os.fstat(stream.fileno()))
            and unchanged(path.lstat())
            and path.resolve(strict=True) == path,
            "snapshot changed during copy",
        )
    return data


def store_for(primary: Path, name: str, create: bool) -> Path:
    require(primary.is_absolute() and primary.resolve(strict=True) == primary)
    state = operator_directory(primary / ".schemii", create)
    stores = operator_directory(state / "sqlite-snapshots", create, private=True)
    if not name:
        return operator_directory(stores / "canonical", create, private=True)

    # A registration can be destroyed and its name reused. Only its private
    # selector is disposable. A new registration gets a fresh storage identity.
    require(re.fullmatch("[a-z][a-z0-9-]{0,20}", name))
    registration = operator_directory(operator_directory(state / "isolated") / name)
    selector = registration / "snapshot-store"
    if create and not selector.exists():
        write_new(selector, secrets.token_hex(16).encode(), 0o600)
        sync_directory(registration)
    token = read_file(selector, 32, 0o600).decode("ascii")
    require(re.fullmatch("[0-9a-f]{32}", token))
    isolated = operator_directory(stores / "isolated", create, private=True)
    return operator_directory(isolated / f"{name}-{token}", create, private=True)


def label_key(value: str) -> str:
    require(
        isinstance(value, str)
        and 1 <= len(value) <= 128
        and value.strip() == value
        and value.isprintable(),
        "use a trimmed printable public label of 1–128 characters",
    )
    normalized = unicodedata.normalize("NFKC", value)
    require(
        normalized not in (".", "..")
        and not any(mark in normalized for mark in "/\\:"),
        "snapshot labels cannot contain paths or URIs",
    )
    return normalized.casefold()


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


def source_copy(source: Path, stores: Path) -> bytes:
    require(
        source.is_absolute() and not source.is_relative_to(stores),
        "use an absolute external snapshot file",
    )

    def no_sidecars() -> None:
        for suffix in ("-wal", "-shm", "-journal"):
            try:
                source.with_name(source.name + suffix).lstat()
            except FileNotFoundError:
                continue
            raise InvalidSnapshot(
                "close the database and export a clean snapshot without sidecars"
            )

    no_sidecars()
    data = read_file(source, MAX_FILE)
    no_sidecars()
    require(
        len(data) >= 512
        and data[:16] == b"SQLite format 3\0"
        and data[18:20] == b"\x01\x01",
        "expected a clean rollback-journal SQLite snapshot",
    )
    page_size = int.from_bytes(data[16:18], "big")
    if page_size == 1:
        page_size = 65536
    require(
        page_size in (512, 1024, 2048, 4096, 8192, 16384, 32768, 65536)
        and len(data) % page_size == 0,
        "invalid SQLite page size or truncated snapshot",
    )
    return data


def check_sqlite(path: Path) -> None:
    # Inspect only the staged copy. Opening the operator's original through
    # SQLite could attempt journal recovery or create adjacent files.
    deadline = time.monotonic() + 30
    with closing(
        sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True, timeout=0)
    ) as db:
        db.set_progress_handler(lambda: time.monotonic() >= deadline, 1000)
        db.execute("PRAGMA query_only=ON")
        db.execute("PRAGMA trusted_schema=OFF")
        require(
            db.execute("PRAGMA trusted_schema").fetchone() == (0,),
            "SQLite 3.31 or later required",
        )
        # Like the registry, reject trailing whole pages that integrity_check
        # can ignore beyond the logical end of the database.
        pages = db.execute("PRAGMA page_count").fetchone()
        size = db.execute("PRAGMA page_size").fetchone()
        require(
            pages and size and pages[0] * size[0] == path.stat().st_size,
            "snapshot page count does not match file size",
        )
        require(
            db.execute("PRAGMA integrity_check(1)").fetchone() == ("ok",),
            "snapshot failed integrity check",
        )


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
