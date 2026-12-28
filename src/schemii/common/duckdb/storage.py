"""One launcher-owned immutable DuckDB file, bound across opens and restarts."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import ExitStack, closing, contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from hashlib import sha256
import os
from pathlib import Path
import stat
from threading import Lock
from typing import TYPE_CHECKING, NamedTuple

from pydantic import BaseModel

from schemii.common.backends import (
    BackendUnavailableError,
    TargetIdentity,
    TargetResource,
)
from schemii.common.backends.budgets import ReadBudget
from schemii.common.backends.files import (
    FileRegistration,
    SnapshotInfo,
    SnapshotReadError,
)
from schemii.common.connections.models import (
    ManagedFileMetadata,
    ManagedFileProfile,
    ResolvedManagedFile,
)

from . import DATABASE, SETTINGS

if TYPE_CHECKING:
    import duckdb


def identity_for(profile: BaseModel) -> TargetIdentity:
    if (
        (
            type(profile) is not ManagedFileProfile
            and type(profile) is not ResolvedManagedFile
        )
        or profile.backend != "duckdb"
        or type(profile.profile_version) is not int
        or profile.profile_version != 1
        or profile.database != profile.resource_id
        or type(profile.generation) is not int
    ):
        raise BackendUnavailableError()
    return TargetIdentity(
        TargetResource("duckdb", (profile.database,), profile.generation),
        profile.owner_id,
        profile.id,
        profile.revision,
        "read_only",
    )


class _Stamp(NamedTuple):
    device: int
    directory: int
    directory_changed_ns: int
    inode: int
    owner: int
    size: int
    changed_ns: int
    modified_ns: int


@dataclass(frozen=True, slots=True)
class FileIdentity:
    stamp: _Stamp = field(repr=False)
    digest: bytes = field(repr=False)

    def _binding(self) -> bytes:
        stamp = ":".join(map(str, self.stamp))
        return sha256(f"duckdb:v1:{stamp}:".encode() + self.digest).digest()

    @property
    def resource_id(self) -> str:
        return "resource_" + self._binding()[:16].hex()

    @property
    def generation(self) -> int:
        # Profile JSON uses integers. Leave room for the next generation to
        # remain exact even in a browser that represents numbers as doubles.
        return 1 + int.from_bytes(self._binding()[16:], "big") % (2**53 - 2)


def _stamp(directory: os.stat_result, info: os.stat_result) -> _Stamp:
    if (
        stat.S_IMODE(directory.st_mode) not in (0o500, 0o550)
        or not stat.S_ISREG(info.st_mode)
        or stat.S_IMODE(info.st_mode) not in (0o400, 0o440)
        or info.st_nlink != 1
        or info.st_dev != directory.st_dev
        or info.st_uid != directory.st_uid
    ):
        raise SnapshotReadError("snapshot_unavailable")
    if not 0 < info.st_size <= 64 * 1024**2:
        raise SnapshotReadError("snapshot_limit")
    return _Stamp(
        directory.st_dev,
        directory.st_ino,
        directory.st_ctime_ns,
        info.st_ino,
        info.st_uid,
        info.st_size,
        info.st_ctime_ns,
        info.st_mtime_ns,
    )


@contextmanager
def _descriptor(path: Path) -> Iterator[tuple[int, _Stamp]]:
    """Open only regular, standalone offline files. Never follow a parent symlink."""
    if path.anchor != "/" or not path.name or ".." in path.parts:
        raise SnapshotReadError("snapshot_unavailable")
    flags = os.O_RDONLY | os.O_NOFOLLOW
    with ExitStack() as cleanup:
        try:
            directory = os.open("/", flags | os.O_DIRECTORY)
            cleanup.callback(os.close, directory)
            for part in path.parent.parts[1:]:
                directory = os.open(part, flags | os.O_DIRECTORY, dir_fd=directory)
                cleanup.callback(os.close, directory)
            for suffix in (".wal", ".tmp"):
                try:
                    os.stat(path.name + suffix, dir_fd=directory, follow_symlinks=False)
                except FileNotFoundError:
                    continue
                raise SnapshotReadError("snapshot_unavailable")
            info = os.stat(path.name, dir_fd=directory, follow_symlinks=False)
            stamp = _stamp(os.fstat(directory), info)
            fd = os.open(path.name, flags | os.O_NONBLOCK, dir_fd=directory)
            cleanup.callback(os.close, fd)
            if _stamp(os.fstat(directory), os.fstat(fd)) != stamp:
                raise SnapshotReadError("snapshot_stale")
        except OSError:
            raise SnapshotReadError("snapshot_unavailable") from None
        yield fd, stamp


def _current(path: Path, expected: FileIdentity, budget: ReadBudget) -> None:
    # Reopen the path. An old descriptor alone would survive retirement.
    budget.check()
    with _descriptor(path) as (_, stamp):
        if stamp != expected.stamp:
            raise SnapshotReadError("snapshot_stale")
    budget.check()


@contextmanager
def verified_file(
    path: Path,
    budget: ReadBudget,
    expected: FileIdentity | None = None,
) -> Iterator[tuple[int, FileIdentity]]:
    budget.check()
    with _descriptor(path) as (fd, stamp):
        if expected is not None and stamp != expected.stamp:
            raise SnapshotReadError("snapshot_stale")
        # Bind the public reference to both the physical publication and all
        # its bytes. An identical copy cannot resurrect a retired generation.
        digest = sha256()
        try:
            offset = 0
            while offset < stamp.size:
                budget.check()
                block = os.pread(fd, min(1024**2, stamp.size - offset), offset)
                if not block:
                    raise SnapshotReadError("snapshot_stale")
                digest.update(block)
                offset += len(block)
        except OSError:
            raise SnapshotReadError("snapshot_unavailable") from None
        identity = FileIdentity(stamp, digest.digest())
        if expected is not None and identity != expected:
            raise SnapshotReadError("snapshot_stale")
        _current(path, identity, budget)
        yield fd, identity
        _current(path, identity, budget)


@contextmanager
def _mounted(
    budget: ReadBudget,
    expected: FileIdentity | None = None,
) -> Iterator[tuple[int, FileIdentity]]:
    with verified_file(DATABASE, budget, expected) as (fd, source):
        try:
            if not os.fstatvfs(fd).f_flag & os.ST_RDONLY:
                raise SnapshotReadError("snapshot_unavailable")
        except OSError:
            raise SnapshotReadError("snapshot_unavailable") from None
        yield fd, source


# DuckDB shares an instance and its global settings across concurrent opens
# of the same canonical path, even via distinct descriptor names.
_opening = Lock()
_active: list[FileIdentity] = []


def _release(source: FileIdentity) -> None:
    with _opening:
        _active.remove(source)


def _configure(db: duckdb.DuckDBPyConnection) -> None:
    # A stored macro could change the meaning of an otherwise allowed call.
    if db.execute(
        "SELECT 1 FROM system.main.duckdb_functions() WHERE NOT internal LIMIT 1"
    ).fetchone():
        raise SnapshotReadError("snapshot_denied")
    if db.execute("SELECT current_setting('lock_configuration')").fetchone() == (
        False,
    ):
        db.execute("SET GLOBAL TimeZone = 'UTC'")
        db.execute("SET lock_configuration = true")
    if db.execute(
        "SELECT current_setting('access_mode'), current_setting('TimeZone'), "
        "current_setting('lock_configuration'), current_setting('enable_external_access'), "
        "current_setting('max_temp_directory_size'), current_setting('threads')"
    ).fetchone() != ("read_only", "UTC", True, False, "0 bytes", 1):
        raise SnapshotReadError("snapshot_unavailable")


@contextmanager
def _native(
    fd: int,
    source: FileIdentity,
    budget: ReadBudget,
) -> Iterator[duckdb.DuckDBPyConnection]:
    try:
        import duckdb
    except ImportError:
        raise SnapshotReadError("snapshot_unavailable") from None

    try:
        with ExitStack() as handles:
            while not _opening.acquire(timeout=0.025):
                budget.check()
            try:
                budget.check()
                if len(_active) >= 2:
                    raise SnapshotReadError("snapshot_busy")
                if _active and source != _active[0]:
                    raise SnapshotReadError("snapshot_stale")
                _active.append(source)
                handles.callback(_release, source)
                db = handles.enter_context(
                    closing(
                        duckdb.connect(
                            f"/proc/self/fd/{fd}",
                            read_only=True,
                            config=SETTINGS,
                        )
                    )
                )
                _configure(db)
                _current(DATABASE, source, budget)
            finally:
                _opening.release()
            yield db
    except (MemoryError, duckdb.OutOfMemoryException):
        raise SnapshotReadError("snapshot_limit") from None
    except duckdb.Error:
        budget.check()
        raise SnapshotReadError("snapshot_invalid") from None


class DuckFiles:
    """Launch-pinned publication. Revalidation never acquires another query slot."""

    def __init__(self) -> None:
        budget = ReadBudget.start()
        with _mounted(budget) as (fd, source), _native(fd, source, budget):
            self._source = source
            updated = datetime.fromtimestamp(
                source.stamp.modified_ns // 10**9, timezone.utc
            )
            self._info = SnapshotInfo(
                source.resource_id,
                source.generation,
                "DuckDB snapshot",
                updated.strftime("%Y-%m-%dT%H:%M:%SZ"),
            )

    @property
    def publication(self) -> str:
        return f"{self._info.snapshot_id}:{self._info.generation}"

    def list_available(self, budget: ReadBudget) -> tuple[SnapshotInfo, ...]:
        with _mounted(budget, self._source):
            return (self._info,)

    def refresh(self) -> None:
        self.list_available(ReadBudget.start())

    def register(
        self,
        actor_id: str,
        resource: str,
        budget: ReadBudget,
        *,
        generation: int | None = None,
    ) -> FileRegistration:
        budget.check()
        if not actor_id:
            raise SnapshotReadError("snapshot_denied")
        if (
            type(resource) is not str
            or resource != self._source.resource_id
            or type(generation) is not int
            or generation != self._source.generation
        ):
            raise SnapshotReadError("snapshot_stale")
        with _mounted(budget, self._source):
            return FileRegistration(
                ManagedFileMetadata(
                    backend="duckdb",
                    profile_version=1,
                    resource_id=resource,
                    generation=generation,
                    name=self._info.label,
                )
            )

    def _require(self, target: BaseModel, actor_id: str) -> None:
        if type(target) is not ResolvedManagedFile or not actor_id:
            raise SnapshotReadError("snapshot_denied")
        resource = identity_for(target).resource
        if resource != TargetResource(
            "duckdb", (self._source.resource_id,), self._source.generation
        ):
            raise SnapshotReadError("snapshot_stale")

    def validate(self, target: BaseModel, actor_id: str, budget: ReadBudget) -> None:
        self._require(target, actor_id)
        with _mounted(budget, self._source):
            pass

    @contextmanager
    def connect(
        self,
        target: ResolvedManagedFile,
        actor_id: str,
        budget: ReadBudget,
    ) -> Iterator[duckdb.DuckDBPyConnection]:
        self._require(target, actor_id)
        with (
            _mounted(budget, self._source) as (fd, source),
            _native(fd, source, budget) as db,
        ):
            yield db
