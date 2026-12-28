"""Offline and live verification of operator-approved, local working files.

This module has no application dependencies. The launcher uses the same checks
as the packaged probe. It never opens a working database through SQLite. Even
opening one to inspect its schema could recover (and remove) a hot journal.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import ExitStack, closing, contextmanager
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING
import unicodedata

if TYPE_CHECKING:
    from schemii.common.backends.files import WritableInfo
    from schemii.common.backends.working import WorkingFile

MOUNT = Path("/run/schemii/writable")
APP_UID = 10001
MAX_MANIFEST = 64 * 1024
MAX_ENTRIES = 128
STAMP = "%Y-%m-%dT%H:%M:%SZ"
DATABASE = "database.sqlite3"
JOURNAL = DATABASE + "-journal"


class InvalidStorage(ValueError):
    """An operator-facing failure. Do not include paths or manifest values."""


def _require(ok: object, message: str = "invalid writable inventory") -> None:
    if not ok:
        raise InvalidStorage(message)


def _stat(path: Path, *options: str) -> str:
    # Python 3.10 has no Linux statx birth time. Require GNU stat and a local
    # filesystem that supplies it. A deleted inode number alone can be reused.
    return subprocess.run(
        ["stat", *options, "--", path],
        env={"PATH": os.defpath, "TZ": "UTC0", "LC_ALL": "C"},
        capture_output=True,
        check=True,
        text=True,
        timeout=5,
    ).stdout.strip()


def check_filesystem(path: Path) -> None:
    _require(
        _stat(path, "-f", "-c", "%T") in {"ext2/ext3", "btrfs", "xfs"},
        "use a persistent local ext4, Btrfs or XFS filesystem",
    )


def identity(path: Path) -> dict:
    info = path.lstat()
    birth = _stat(path, "-c", "%w")
    _require(
        birth != "-" and birth and os.path.samestat(info, path.lstat()),
        "cannot establish writable file identity",
    )
    return {"device": info.st_dev, "inode": info.st_ino, "birth": birth}


def _unique(pairs: list[tuple]) -> dict:
    mapping = dict(pairs)
    _require(len(mapping) == len(pairs))
    return mapping


def parse_manifest(raw: bytes) -> list[dict]:
    _require(0 < len(raw) <= MAX_MANIFEST, "invalid writable manifest size")
    body = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique)
    _require(
        isinstance(body, dict)
        and body.keys() == {"version", "databases"}
        and type(body["version"]) is int
        and body["version"] == 1
    )
    entries = body["databases"]
    _require(isinstance(entries, list) and len(entries) <= MAX_ENTRIES)
    ids, labels, files = set(), set(), set()
    for entry in entries:
        _require(
            isinstance(entry, dict)
            and entry.keys()
            == {"writable_id", "label", "created_at", "device", "inode", "birth"}
        )
        key = entry["writable_id"]
        _require(
            isinstance(key, str)
            and re.fullmatch("writable_[0-9a-f]{32}", key)
            and key not in ids
        )
        label = entry["label"]
        _require(
            isinstance(label, str)
            and 1 <= len(label) <= 128
            and label.strip() == label
            and label.isprintable()
        )
        normalized = unicodedata.normalize("NFKC", label).casefold()
        _require(
            normalized not in labels
            and normalized not in {".", ".."}
            and not any(c in normalized for c in "/\\:")
        )
        stamp = entry["created_at"]
        _require(
            isinstance(stamp, str)
            and datetime.strptime(stamp, STAMP).strftime(STAMP) == stamp
        )
        signature = entry["device"], entry["inode"]
        _require(
            all(type(n) is int and n > 0 for n in signature) and signature not in files
        )
        _require(isinstance(entry["birth"], str) and 0 < len(entry["birth"]) < 64)
        ids.add(key)
        labels.add(normalized)
        files.add(signature)
    return entries


def _check_path(path: Path, root: os.stat_result, mode: int) -> os.stat_result:
    info = path.lstat()
    _require(
        info.st_mode == mode
        and (info.st_dev, info.st_uid, info.st_gid)
        == (root.st_dev, root.st_uid, root.st_gid)
        and (stat.S_ISDIR(mode) or info.st_nlink == 1)
        and path.resolve(strict=True) == path,
        "unexpected writable file type, owner, permissions or link",
    )
    return info


def _read(
    path: Path, info: os.stat_result, size: int, *, writable: bool = False
) -> bytes:
    flags = os.O_RDWR if writable else os.O_RDONLY
    fd = os.open(path, flags | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        _require(os.path.samestat(info, os.fstat(fd)))
        data = os.read(fd, size)
        _require(
            os.path.samestat(info, path.lstat()) and path.resolve(strict=True) == path
        )
        return data
    finally:
        os.close(fd)


def _verify_entry(
    folder: Path, root: os.stat_result, entry: dict, *, image: bool, live: bool = False
) -> None:
    _check_path(folder, root, stat.S_IFDIR | 0o3770)
    for item in folder.iterdir():
        if item.name == DATABASE:
            continue
        _require(item.name == JOURNAL, "unexpected writable sidecar or file")
        # SQLite creates its journal under the service UID. The sticky bit
        # lets that UID unlink it during recovery, but protects the main file.
        try:
            info = item.lstat()
        except FileNotFoundError:
            # A concurrent SQLite writer can finish between readdir and stat.
            if live:
                continue
            raise
        _require(
            stat.S_ISREG(info.st_mode)
            and info.st_nlink == 1
            and info.st_uid == APP_UID
            and info.st_gid == root.st_gid
            and info.st_dev == root.st_dev
            and stat.S_IMODE(info.st_mode) in (0o600, 0o640, 0o660)
            and (
                not image
                or os.access(item, os.R_OK | os.W_OK)
                or (live and not item.exists())
            ),
            "unusable SQLite rollback journal",
        )
    database = folder / DATABASE
    info = _check_path(database, root, stat.S_IFREG | 0o660)
    _require(
        identity(database).items() <= entry.items(), "writable database was replaced"
    )
    if live:
        # A separate open/close can drop this process's SQLite locks. Only
        # SQLite may open a live database, even for a header check.
        _require(info.st_size >= 512 and os.access(database, os.R_OK | os.W_OK))
        return
    header = _read(database, info, 20, writable=image)
    size = int.from_bytes(header[16:18], "big")
    if size == 1:
        size = 65536
    _require(
        header[:16] == b"SQLite format 3\0"
        and header[18:20] == b"\1\1"
        and size in {512, 1024, 2048, 4096, 8192, 16384, 32768, 65536}
        and info.st_size % size == 0,
        "expected a rollback-journal SQLite working file",
    )


def _manifest(root: Path) -> tuple[os.stat_result, os.stat_result, list[dict], str]:
    info = root.lstat()
    _require(
        info.st_uid != APP_UID, "the operator and application must have different UIDs"
    )
    _check_path(root, info, stat.S_IFDIR | 0o750)
    check_filesystem(root)
    manifest = root / "manifest.json"
    before = _check_path(manifest, info, stat.S_IFREG | 0o440)
    _require(0 < before.st_size <= MAX_MANIFEST)
    raw = _read(manifest, before, MAX_MANIFEST + 1)
    _require(len(raw) == before.st_size)
    entries = parse_manifest(raw)
    expected = {"manifest.json", *(item["writable_id"] for item in entries)}
    for item in root.iterdir():
        _require(item.name in expected, "unexpected writable storage contents")
        expected.remove(item.name)
    _require(not expected, "missing writable directory")
    pin = hashlib.sha256(f"{info.st_dev}:{info.st_ino}:".encode() + raw).hexdigest()
    return info, before, entries, pin


class StoreBusy(InvalidStorage):
    """Another launch, operator or service owns a physical directory."""


def selection(root: Path) -> tuple[list[dict], str]:
    _, _, entries, pin = _manifest(root)
    return entries, pin


@contextmanager
def exclusive(root: Path) -> Iterator[None]:
    """Claim directories, never a SQLite file whose close could drop native locks."""
    import fcntl

    with ExitStack() as locks:

        def claim(path: Path) -> None:
            fd = os.open(path, os.O_DIRECTORY | os.O_NOFOLLOW)
            locks.callback(os.close, fd)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise StoreBusy("writable storage is already in use") from None
            _require(os.path.samestat(os.fstat(fd), path.lstat()))

        claim(root)
        entries, _ = selection(root)
        # Also exclude a folder shared by bind mounts into distinct stores.
        for entry in entries:
            claim(root / entry["writable_id"])
        yield


def inventory(
    root: Path, *, image: bool = False, retiring: str | None = None, live: bool = False
) -> tuple[list[dict], str]:
    """A live listing checks metadata only. Full header validation requires exclusion."""
    info, before, entries, pin = _manifest(root)
    for entry in entries:
        folder = root / entry["writable_id"]
        if entry["writable_id"] == retiring:
            # An explicit offline retirement must still preserve a damaged
            # or incomplete database. Only move the verified whole directory.
            _check_path(folder, info, stat.S_IFDIR | 0o3770)
        else:
            _verify_entry(folder, info, entry, image=image, live=live)
    _require(
        os.path.samestat(info, root.lstat())
        and os.path.samestat(before, (root / "manifest.json").lstat())
    )
    return entries, pin


def enabled() -> bool:
    root = os.getenv("SCHEMII_SQLITE_WRITABLE_ROOT")
    pin = os.getenv("SCHEMII_SQLITE_WRITABLE_PIN")
    if root is None and pin is None and not os.path.lexists(MOUNT):
        return False
    _require(root == str(MOUNT) and pin, "invalid writable mount selection")
    return True


def _live(
    expected_pin: str, selected: str | None = None
) -> tuple[tuple[WritableInfo, WorkingFile], ...]:
    from schemii.common.backends.files import WritableInfo
    from schemii.common.backends.working import WorkingFile

    try:
        _require(enabled())
        info, before, entries, pin = _manifest(MOUNT)
        _require(
            entries and pin == expected_pin == os.getenv("SCHEMII_SQLITE_WRITABLE_PIN")
        )
        # Unlike the launch pin this identity survives inventory edits.
        # Check the same physical directory that supplied the manifest.
        root = identity(MOUNT)
        _require((root["device"], root["inode"]) == (info.st_dev, info.st_ino))
        store = hashlib.sha256(
            json.dumps(root, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()
        verified = []
        for entry in entries:
            key = entry["writable_id"]
            if selected is None or selected == key:
                _verify_entry(MOUNT / key, info, entry, image=True, live=True)
                file = WorkingFile(
                    store, key, entry["device"], entry["inode"], entry["birth"]
                )
                verified.append((WritableInfo(key, entry["label"]), file))
        _require(
            verified
            and os.path.samestat(info, MOUNT.lstat())
            and os.path.samestat(before, (MOUNT / "manifest.json").lstat())
        )
        return tuple(verified)
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
        raise InvalidStorage("working database unavailable") from None


def store_inventory(expected_pin: str) -> tuple[tuple[WritableInfo, WorkingFile], ...]:
    return _live(expected_pin)


def handoff_digest(file: WorkingFile, check: Callable[[], None]) -> str:
    """Only after local exclusion and quiescence. A hot journal needs recovery."""
    folder = MOUNT / file.resource
    path = folder / DATABASE
    _require(not os.path.lexists(folder / JOURNAL))
    digest = hashlib.sha256()
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as source:
        before = os.fstat(source.fileno())
        _require((before.st_dev, before.st_ino) == (file.device, file.inode))
        while chunk := source.read(1024 * 1024):
            check()
            digest.update(chunk)
        after = path.lstat()
        _require(
            os.path.samestat(before, after)
            and before.st_size == after.st_size
            and before.st_mtime_ns == after.st_mtime_ns
            and before.st_ctime_ns == after.st_ctime_ns
            and not os.path.lexists(folder / JOURNAL)
        )
    return digest.hexdigest()


def list_databases(expected_pin: str) -> tuple[WritableInfo, ...]:
    return tuple(info for info, _ in _live(expected_pin))


def working_file(writable_id: str, expected_pin: str) -> WorkingFile:
    """Keep physical claim evidence private to the exact verified entry."""
    _require(type(writable_id) is str)
    ((_, file),) = _live(expected_pin, writable_id)
    return file


def _probe_folder(folder: Path) -> None:
    import sqlite3

    # Never let a pre-existing name, sidecar or link direct the probe.
    with TemporaryDirectory(dir=folder) as temporary:
        database = Path(temporary) / DATABASE
        journal = database.with_name(JOURNAL)
        with closing(sqlite3.connect(database, timeout=0)) as db:
            _require(db.execute("PRAGMA journal_mode=DELETE").fetchone() == ("delete",))
            db.execute("CREATE TABLE probe(id INTEGER)")
            db.execute("BEGIN IMMEDIATE")
            db.execute("INSERT INTO probe VALUES(1)")
            _require(journal.is_file() and journal.stat().st_size > 0)
            db.rollback()
            _require(
                not journal.exists()
                and db.execute("SELECT * FROM probe").fetchall() == []
            )


@contextmanager
def mounted_image() -> Iterator[tuple[str, str]]:
    """The service owns the verified directories continuously through shutdown."""
    import sqlite3

    with exclusive(MOUNT):
        try:
            verified = _probe_image()
        except sqlite3.Error:
            raise InvalidStorage("writable rollback probe failed") from None
        yield verified


def _probe_image() -> tuple[str, str]:
    from .snapshots import probe_sqlite

    scratch = os.statvfs("/tmp")
    _require(
        (os.geteuid(), os.getegid()) == (APP_UID, APP_UID)
        and MOUNT.stat().st_gid in {os.getegid(), *os.getgroups()}
        and not os.statvfs(MOUNT).f_flag & os.ST_RDONLY
        and os.environ.get("SQLITE_TMPDIR") == "/tmp"
        and os.access("/tmp", os.W_OK)
        and 0 < scratch.f_blocks * scratch.f_frsize <= 16 * 1024**2
    )
    version = probe_sqlite()
    _require(enabled())
    entries, pin = inventory(MOUNT, image=True)
    _require(entries and pin == os.getenv("SCHEMII_SQLITE_WRITABLE_PIN"))
    for entry in entries:
        _probe_folder(MOUNT / entry["writable_id"])
    _require((entries, pin) == inventory(MOUNT, image=True))
    return version, pin
