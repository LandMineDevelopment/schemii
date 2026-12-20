"""Standard-library file and offline seed checks for the two operator commands."""

from __future__ import annotations

from collections.abc import Callable
from contextlib import closing
import os
from pathlib import Path
import pwd
import re
import secrets
import stat
import sys
import time
import unicodedata

try:
    import sqlite3
except ImportError:
    sys.exit("SQLite provisioning requires a host Python installation with sqlite3")

MAX_FILE = 64 * 1024**2
MAX_MANIFEST = 64 * 1024
GID = pwd.getpwuid(os.geteuid()).pw_gid  # never inherit a transient launch group
STAMP = "%Y-%m-%dT%H:%M:%SZ"


class InvalidStorage(ValueError):
    pass


def require(valid: object, message: str = "invalid SQLite storage") -> None:
    if not valid:
        raise InvalidStorage(message)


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
        "SQLite storage must be operator-owned without links or shared write access",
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
            "unexpected SQLite file owner or permissions",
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
        require(unchanged(os.fstat(stream.fileno())), "SQLite file changed before copy")
        data = stream.read(before.st_size + 1)
        require(
            len(data) == before.st_size
            and unchanged(os.fstat(stream.fileno()))
            and unchanged(path.lstat())
            and path.resolve(strict=True) == path,
            "SQLite file changed during copy",
        )
    return data


def store_for(
    primary: Path, name: str, create: bool, *, writable: bool = False
) -> Path:
    require(primary.is_absolute() and primary.resolve(strict=True) == primary)
    state = operator_directory(primary / ".schemii", create)
    kind = "sqlite-writable" if writable else "sqlite-snapshots"
    stores = operator_directory(state / kind, create, private=True)
    if not name:
        return operator_directory(stores / "canonical", create, private=True)

    # A registration can be destroyed and its name reused. Only its private
    # selector is disposable. A new registration gets a fresh storage identity.
    require(re.fullmatch("[a-z][a-z0-9-]{0,20}", name))
    registration = operator_directory(operator_directory(state / "isolated") / name)
    selector = registration / ("writable-store" if writable else "snapshot-store")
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
        "SQLite labels cannot contain paths or URIs",
    )
    return normalized.casefold()


def source_copy(
    source: Path, stores: Path, reader: Callable[[Path, int], bytes] = read_file
) -> bytes:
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
            raise InvalidStorage(
                "close the database and export a clean snapshot without sidecars"
            )

    no_sidecars()
    data = reader(source, MAX_FILE)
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
