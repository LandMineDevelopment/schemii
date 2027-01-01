"""Trusted, instance-local registry on a dedicated read-only mount.
Publish manifest.json and <snapshot_id>.<generation>.sqlite3 offline and refresh.
Never reuse generations. Persist fingerprints across restarts. Only admitted,
authorized workers may open a read lease. Install policy before querying.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import ExitStack, closing, contextmanager
from dataclasses import dataclass, field
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import stat
from threading import Lock
from time import monotonic
from typing import TYPE_CHECKING
import unicodedata

from schemii.common.backends.files import SnapshotError, SnapshotInfo

if TYPE_CHECKING:
    import sqlite3

    from schemii.common.backends.budgets import ReadBudget

_MANIFEST = "manifest.json"
_MAX_MANIFEST = 64 * 1024
_MAX_FILE = 64 * 1024 * 1024
_MAX_ENTRIES = 128
_HASH_CHUNK = 1024 * 1024
_ID = re.compile(r"snapshot_[0-9a-f]{32}")
_SHA256 = re.compile(r"[0-9a-f]{64}")


@dataclass(frozen=True)
class _Budget:
    """One absolute deadline for admission, verification and final release."""

    deadline: float
    check: Callable[[], None] | None = None

    @classmethod
    def read(cls, deadline: float | None, check: Callable[[], None] | None) -> _Budget:
        ceiling = monotonic() + 5
        return cls(ceiling if deadline is None else min(ceiling, deadline), check)

    def remaining(self) -> float:
        if self.check is not None:
            self.check()
        remaining = self.deadline - monotonic()
        if remaining <= 0:
            raise SnapshotError("snapshot_limit")
        return remaining

    @contextmanager
    def acquire(self, lock: Lock) -> Iterator[None]:
        # A waiting worker must still observe cancellation.
        while not lock.acquire(timeout=min(self.remaining(), 0.025)):
            pass
        try:
            yield
        finally:
            lock.release()


@dataclass(frozen=True)
class _Stamp:
    device: int
    inode: int
    owner: int
    size: int
    changed_ns: int
    modified_ns: int

    @classmethod
    def of(cls, value: os.stat_result) -> _Stamp:
        return cls(
            value.st_dev,
            value.st_ino,
            value.st_uid,
            value.st_size,
            value.st_ctime_ns,
            value.st_mtime_ns,
        )


@dataclass(frozen=True)
class _Entry:
    info: SnapshotInfo
    digest: str = field(repr=False)
    stamp: _Stamp


def _filename(info: SnapshotInfo) -> str:
    return f"{info.snapshot_id}.{info.generation}.sqlite3"


def _unique_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise SnapshotError("snapshot_invalid")
    return result


def _reference(snapshot_id: str, generation: int) -> bool:
    return (
        type(snapshot_id) is str
        and _ID.fullmatch(snapshot_id) is not None
        and type(generation) is int
        and 1 <= generation < 2**63
    )


def _parse(raw: bytes) -> list[tuple[SnapshotInfo, str]]:
    try:
        data = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_keys)
        if (
            not isinstance(data, dict)
            or data.keys() != {"version", "snapshots"}
            or type(data["version"]) is not int
            or data["version"] != 1
            or not isinstance(data["snapshots"], list)
        ):
            raise ValueError
        if len(data["snapshots"]) > _MAX_ENTRIES:
            raise SnapshotError("snapshot_limit")
        labels: set[str] = set()
        ids: set[str] = set()
        results = []
        for item in data["snapshots"]:
            if not isinstance(item, dict) or item.keys() != {
                "snapshot_id",
                "generation",
                "label",
                "refreshed_at",
                "sha256",
            }:
                raise ValueError
            key, generation = item["snapshot_id"], item["generation"]
            label, stamp, digest = item["label"], item["refreshed_at"], item["sha256"]
            if (
                not _reference(key, generation)
                or key in ids
                or not isinstance(label, str)
                or not 1 <= len(label) <= 128
                or not label.isprintable()
                or label != label.strip()
                or not isinstance(stamp, str)
                or not re.fullmatch(
                    r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z", stamp
                )
                or not isinstance(digest, str)
                or not _SHA256.fullmatch(digest)
            ):
                raise ValueError
            normalized = unicodedata.normalize("NFKC", label).casefold()
            if (
                normalized in {".", ".."}
                or normalized in labels
                or any(char in normalized for char in "/\\:")
            ):
                raise ValueError
            datetime.strptime(stamp, "%Y-%m-%dT%H:%M:%SZ")
            ids.add(key)
            labels.add(normalized)
            results.append((SnapshotInfo(key, generation, label, stamp), digest))
        return results
    except (ValueError, RecursionError):
        raise SnapshotError("snapshot_invalid") from None


@contextmanager
def _directory(root: Path) -> Iterator[tuple[int, _Stamp]]:
    # Never resolve an operator path through a symlink, even in a parent.
    try:
        # Android ancestors can be searchable without being listable. Only
        # the final registry needs read permission for the inventory scan.
        flags = os.O_DIRECTORY | os.O_NOFOLLOW
        search = flags | os.O_PATH
        fd = os.open("/", search)
        try:
            for index, part in enumerate(root.parts[1:], start=1):
                mode = flags | os.O_RDONLY if index == len(root.parts) - 1 else search
                previous, fd = fd, os.open(part, mode, dir_fd=fd)
                os.close(previous)
            info = os.fstat(fd)
            if stat.S_IMODE(info.st_mode) not in (0o500, 0o550):
                raise SnapshotError("snapshot_unavailable")
            stamp = _Stamp.of(info)
            yield fd, stamp
            if _Stamp.of(os.fstat(fd)) != stamp:
                raise SnapshotError("snapshot_stale")
        finally:
            os.close(fd)
    except (OSError, ValueError):
        raise SnapshotError("snapshot_unavailable") from None


@dataclass
class _Descriptor:
    fd: int
    users: int = 0
    deferred: list[int] = field(default_factory=list)


# POSIX record locks belong to the process. Closing *any* descriptor for a
# database can drop SQLite's locks, including those of another registry.
# Share one verification descriptor per inode and use positional reads.
_descriptors: dict[tuple[int, int], _Descriptor] = {}
_descriptor_lock = Lock()


@contextmanager
def _descriptor(
    directory: int, name: str, stamp: _Stamp, budget: _Budget
) -> Iterator[int]:
    key = stamp.device, stamp.inode
    with budget.acquire(_descriptor_lock):
        shared = _descriptors.get(key)
        if shared is None:
            flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
            raw = os.open(name, flags, dir_fd=directory)
            try:
                actual = os.fstat(raw)
            except BaseException:
                os.close(raw)
                raise
            identity = actual.st_dev, actual.st_ino
            if identity != key:
                # A swap between stat and open may have selected a live peer.
                peer = _descriptors.get(identity)
                if peer is None:
                    os.close(raw)
                else:
                    peer.deferred.append(raw)
                raise SnapshotError("snapshot_stale")
            shared = _descriptors[key] = _Descriptor(raw)
        shared.users += 1
    try:
        yield shared.fd
    finally:
        # Cleanup must run even for expired or cancelled operations. This
        # mutex never covers hashing, SQLite, or a caller's cancellation check.
        with _descriptor_lock:
            shared.users -= 1
            if not shared.users:
                del _descriptors[key]
                os.close(shared.fd)
                for raw in shared.deferred:
                    os.close(raw)


@contextmanager
def _file(
    fd: int, name: str, limit: int, budget: _Budget, lifetime: ExitStack | None = None
) -> Iterator[tuple[int, _Stamp]]:
    info = os.stat(name, dir_fd=fd, follow_symlinks=False)
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_nlink != 1
        or info.st_uid != os.fstat(fd).st_uid
        or stat.S_IMODE(info.st_mode) not in (0o400, 0o440)
    ):
        raise SnapshotError("snapshot_unavailable")
    if info.st_size > limit:
        raise SnapshotError("snapshot_limit")
    stamp = _Stamp.of(info)
    with ExitStack() as local:
        # A reader retains its reference until after its SQLite connection
        # closes. Standalone checks only need it for the duration of this read.
        raw = (lifetime or local).enter_context(_descriptor(fd, name, stamp, budget))
        if _Stamp.of(os.fstat(raw)) != stamp:
            raise SnapshotError("snapshot_stale")
        yield raw, stamp
        if (
            _Stamp.of(os.fstat(raw)) != stamp
            or _Stamp.of(os.stat(name, dir_fd=fd, follow_symlinks=False)) != stamp
        ):
            raise SnapshotError("snapshot_stale")


def _manifest(fd: int, budget: _Budget) -> tuple[bytes, _Stamp]:
    with _file(fd, _MANIFEST, _MAX_MANIFEST, budget) as (raw, stamp):
        data = os.pread(raw, stamp.size + 1, 0)
        budget.remaining()
        if len(data) != stamp.size:
            raise SnapshotError("snapshot_stale")
        return data, stamp


def _inventory(fd: int, names: set[str]) -> None:
    # Stop on the first extra file, including journals, WAL, SHM and aliases.
    with os.scandir(fd) as files:
        for file in files:
            if file.name not in names:
                raise SnapshotError("snapshot_invalid")
            names.remove(file.name)
    if names:
        raise SnapshotError("snapshot_unavailable")


def _verify(
    fd: int, name: str, digest: str, budget: _Budget, lifetime: ExitStack | None = None
) -> _Stamp:
    with _file(fd, name, _MAX_FILE, budget, lifetime) as (raw, stamp):
        header = os.pread(raw, 100, 0)
        # A WAL-mode database with missing sidecars is still not an offline backup.
        if (
            len(header) != 100
            or header[:16] != b"SQLite format 3\0"
            or header[18:20] != b"\x01\x01"
        ):
            raise SnapshotError("snapshot_invalid")
        actual = hashlib.sha256(header)
        offset = len(header)
        while offset < stamp.size:
            budget.remaining()
            chunk = os.pread(raw, min(stamp.size - offset, _HASH_CHUNK), offset)
            if not chunk:
                raise SnapshotError("snapshot_stale")
            actual.update(chunk)
            offset += len(chunk)
        budget.remaining()
        if actual.hexdigest() != digest:
            raise SnapshotError("snapshot_stale")
        return stamp


def _configure(connection: sqlite3.Connection) -> None:
    import sqlite3

    # These controls arrived after Python 3.10. The probe requires them before
    # a registry can be constructed. Limit values even during integrity checks.
    set_limit = getattr(connection, "setlimit")
    set_limit(getattr(sqlite3, "SQLITE_LIMIT_LENGTH"), _MAX_FILE)
    set_limit(getattr(sqlite3, "SQLITE_LIMIT_ATTACHED"), 0)
    disable = getattr(connection, "enable_load_extension", None)
    if disable is not None:
        disable(False)
    elif not connection.execute(
        "SELECT sqlite_compileoption_used('OMIT_LOAD_EXTENSION')"
    ).fetchone()[0]:
        raise SnapshotError("sqlite_unavailable")
    connection.execute("PRAGMA trusted_schema=OFF")
    connection.execute("PRAGMA query_only=ON")
    trusted = connection.execute("PRAGMA trusted_schema").fetchone()
    restricted = connection.execute("PRAGMA query_only").fetchone()
    if trusted != (0,) or restricted != (1,):
        raise SnapshotError("sqlite_unavailable")


def probe_sqlite() -> str:
    """Probe the installed engine without opening or creating an on-disk file."""
    try:
        import sqlite3
    except ImportError:
        raise SnapshotError("sqlite_unavailable") from None
    required = ("serialize", "set_authorizer", "set_progress_handler")
    controls = ("interrupt", "setlimit", "getlimit")
    if (
        sqlite3.sqlite_version_info < (3, 31, 0)
        or not sqlite3.threadsafety
        or not all(
            callable(getattr(sqlite3.Connection, name, None))
            for name in required + controls
        )
    ):
        raise SnapshotError("sqlite_unavailable")
    try:
        with closing(sqlite3.connect(":memory:")) as connection:
            _configure(connection)
            return sqlite3.sqlite_version
    except sqlite3.Error:
        raise SnapshotError("sqlite_unavailable") from None


def _connect(
    root: Path, entry: _Entry, *, inspect: bool, budget: _Budget
) -> sqlite3.Connection:
    import sqlite3

    connection = None
    try:
        budget.remaining()
        uri = (root / _filename(entry.info)).as_uri() + "?mode=ro&cache=private"
        connection = sqlite3.connect(
            uri, uri=True, timeout=0, isolation_level=None, cached_statements=0
        )
        _configure(connection)
        connection.set_progress_handler(
            lambda: int(monotonic() >= budget.deadline), 1000
        )
        connection.execute("BEGIN")
        pages = connection.execute("PRAGMA page_count").fetchone()
        size = connection.execute("PRAGMA page_size").fetchone()
        if not pages or not size or pages[0] * size[0] != entry.stamp.size:
            raise SnapshotError("snapshot_invalid")
        # sqlite3 opens a path independently of our file descriptor. Compare
        # its actual pinned read transaction, even if a path swap was undone.
        serialize = getattr(connection, "serialize")
        budget.remaining()
        actual = hashlib.sha256()
        with memoryview(serialize()) as image:
            for offset in range(0, len(image), _HASH_CHUNK):
                budget.remaining()
                actual.update(image[offset : offset + _HASH_CHUNK])
        budget.remaining()
        if actual.hexdigest() != entry.digest:
            raise SnapshotError("snapshot_stale")
        if inspect:
            result = connection.execute("PRAGMA integrity_check(1)").fetchone()
            if result != ("ok",):
                raise SnapshotError("snapshot_invalid")
        connection.set_progress_handler(None, 0)
        budget.remaining()
        return connection
    except BaseException as error:
        if connection is not None:
            connection.close()
        if isinstance(error, MemoryError):
            raise SnapshotError("snapshot_limit") from None
        if isinstance(error, sqlite3.Error):
            # Extended result codes retain the primary code in the low byte.
            primary = getattr(error, "sqlite_errorcode", 0) & 0xFF
            if primary in (
                getattr(sqlite3, "SQLITE_BUSY"),
                getattr(sqlite3, "SQLITE_LOCKED"),
            ):
                raise SnapshotError("snapshot_busy") from None
            if connection is None:
                raise SnapshotError("snapshot_unavailable") from None
            budget.remaining()
            raise SnapshotError("snapshot_invalid") from None
        raise


class SnapshotRegistry:
    """Atomic publication. Read checks must be fast and non-reentrant."""

    def __init__(self, root: Path) -> None:
        if (
            not isinstance(root, Path)
            or root.anchor != "/"
            or len(root.parts) < 2
            or ".." in root.parts
        ):
            raise SnapshotError("snapshot_unavailable")
        probe_sqlite()
        self._root = root
        self._lock = Lock()
        self._directory_stamp: _Stamp | None = None
        self._entries: dict[str, _Entry] = {}
        self._generations: dict[str, int] = {}
        self.refresh()

    def _inspect(self, fd: int, raw: bytes, budget: _Budget) -> dict[str, _Entry]:
        records = _parse(raw)
        _inventory(fd, {_MANIFEST, *(_filename(info) for info, _ in records)})
        entries = {}
        identities = set()
        for info, digest in records:
            key = info.snapshot_id
            name = _filename(info)
            with ExitStack() as lifetime:
                stamp = _verify(fd, name, digest, budget, lifetime)
                entry = _Entry(info, digest, stamp)
                if (stamp.device, stamp.inode) in identities:
                    raise SnapshotError("snapshot_invalid")
                identities.add((stamp.device, stamp.inode))
                reused = info.generation <= self._generations.get(key, 0)
                if reused and entry != self._entries.get(key):
                    raise SnapshotError("snapshot_stale")
                lifetime.callback(
                    _connect(self._root, entry, inspect=True, budget=budget).close
                )
                if _verify(fd, name, digest, budget) != stamp:
                    raise SnapshotError("snapshot_stale")
            entries[key] = entry
        return entries

    def _check_inventory(
        self,
        directory: _Stamp,
        manifest: tuple[bytes, _Stamp],
        entries: dict[str, _Entry],
        budget: _Budget,
    ) -> None:
        # Reopen the configured root. A previously held directory descriptor
        # alone would keep validating the old tree after a rename.
        with _directory(self._root) as (fd, current):
            if current != directory or _manifest(fd, budget) != manifest:
                raise SnapshotError("snapshot_stale")
            _inventory(fd, {_MANIFEST, *(_filename(e.info) for e in entries.values())})
            for entry in entries.values():
                info = os.stat(_filename(entry.info), dir_fd=fd, follow_symlinks=False)
                if _Stamp.of(info) != entry.stamp:
                    raise SnapshotError("snapshot_stale")
        budget.remaining()

    def refresh(self) -> None:
        """Validate all entries before replacing any. Retired generations stay retired."""
        budget = _Budget(monotonic() + 30)
        with budget.acquire(self._lock):
            with _directory(self._root) as (fd, directory):
                previous = self._directory_stamp
                if previous and (previous.device, previous.inode, previous.owner) != (
                    directory.device,
                    directory.inode,
                    directory.owner,
                ):
                    raise SnapshotError("snapshot_stale")
                manifest = _manifest(fd, budget)
                entries = self._inspect(fd, manifest[0], budget)
            self._check_inventory(directory, manifest, entries, budget)
            self._directory_stamp = directory
            self._manifest = manifest
            self._entries = entries
            self._generations.update({k: e.info.generation for k, e in entries.items()})

    def list_snapshots(
        self,
        *,
        deadline: float | None = None,
        check: Callable[[], None] | None = None,
    ) -> tuple[SnapshotInfo, ...]:
        budget = _Budget.read(deadline, check)
        with budget.acquire(self._lock):
            if self._directory_stamp is None:
                raise SnapshotError("snapshot_unavailable")
            self._check_inventory(
                self._directory_stamp, self._manifest, self._entries, budget
            )
            return tuple(entry.info for entry in self._entries.values())

    def match(
        self, digest: str, exclude: tuple[int, int], budget: ReadBudget
    ) -> tuple[str, int]:
        """Private candidate only. Always reverify with open_readonly."""
        with _Budget.read(budget.deadline, budget.check).acquire(self._lock):
            for key, entry in sorted(self._entries.items()):
                identity = entry.stamp.device, entry.stamp.inode
                if entry.digest == digest and identity != exclude:
                    return key, entry.info.generation
        raise SnapshotError("snapshot_stale")

    def _checked(
        self,
        snapshot_id: str,
        generation: int,
        budget: _Budget,
        lifetime: ExitStack | None = None,
    ) -> _Entry:
        if not _reference(snapshot_id, generation):
            raise SnapshotError("snapshot_invalid")
        with budget.acquire(self._lock), _directory(self._root) as (fd, directory):
            entry = self._entries.get(snapshot_id)
            if (
                entry is None
                or entry.info.generation != generation
                or directory != self._directory_stamp
                or _manifest(fd, budget) != self._manifest
            ):
                raise SnapshotError("snapshot_stale")
            _inventory(
                fd, {_MANIFEST, *(_filename(e.info) for e in self._entries.values())}
            )
            if (
                _verify(fd, _filename(entry.info), entry.digest, budget, lifetime)
                != entry.stamp
            ):
                raise SnapshotError("snapshot_stale")
        budget.remaining()
        return entry

    def registration(
        self,
        snapshot_id: str,
        generation: int,
        *,
        deadline: float | None = None,
        check: Callable[[], None] | None = None,
    ) -> tuple[SnapshotInfo, str]:
        entry = self._checked(snapshot_id, generation, _Budget.read(deadline, check))
        return entry.info, entry.digest

    def fingerprint(
        self,
        snapshot_id: str,
        generation: int,
        *,
        deadline: float | None = None,
        check: Callable[[], None] | None = None,
    ) -> str:
        """Server-only evidence for durable bindings. Never serialize to clients."""
        return self._checked(
            snapshot_id, generation, _Budget.read(deadline, check)
        ).digest

    @contextmanager
    def open_readonly(
        self,
        snapshot_id: str,
        generation: int,
        *,
        expected_sha256: str,
        deadline: float | None = None,
        check: Callable[[], None] | None = None,
    ) -> Iterator[sqlite3.Connection]:
        """Internal worker scope. The connection and transaction never leave it."""
        budget = _Budget.read(deadline, check)
        with ExitStack() as lifetime:
            entry = self._checked(snapshot_id, generation, budget, lifetime)
            if type(expected_sha256) is not str or expected_sha256 != entry.digest:
                raise SnapshotError("snapshot_stale")
            connection = _connect(self._root, entry, inspect=False, budget=budget)
            lifetime.callback(connection.close)
            if self._checked(snapshot_id, generation, budget) != entry:
                raise SnapshotError("snapshot_stale")
            yield connection
            self._checked(snapshot_id, generation, budget)
        budget.remaining()
