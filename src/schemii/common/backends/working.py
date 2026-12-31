"""Private identity and one-use writer checkpoints for managed working files."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from hashlib import sha256
import json
import re
from typing import TYPE_CHECKING, Any, Protocol, TypeGuard
from unicodedata import normalize
from uuid import UUID

from . import TargetOperation
from .files import WorkingError, WritableInfo

if TYPE_CHECKING:
    from schemii.common.connections.operations import TargetBinding
    from schemii.common.metadata.custody import CustodyPin


def _hex64(value: str) -> bool:
    return type(value) is str and re.fullmatch(r"[0-9a-f]{64}", value) is not None


def _check_binding(store: str, resource: str) -> None:
    if (
        not _hex64(store)
        or type(resource) is not str
        or not re.fullmatch(r"writable_[0-9a-f]{32}", resource)
    ):
        raise WorkingError("working_unavailable")


@dataclass(frozen=True, slots=True, repr=False)
class WorkingFile:
    """Linux v1. The untagged five fields are part of persisted review digests."""

    store: str
    resource: str
    device: int
    inode: int
    birth: str

    def __post_init__(self) -> None:
        _check_binding(self.store, self.resource)
        if (
            any(
                type(n) is not int or not 0 < n < 2**64
                for n in (self.device, self.inode)
            )
            or type(self.birth) is not str
            or not 0 < len(self.birth) < 64
            or self.birth == "-"
            or not self.birth.isprintable()
        ):
            raise WorkingError("working_unavailable")


@dataclass(frozen=True, slots=True, repr=False)
class AndroidObject:
    """Exact wire representation of one owner-marked directory or database."""

    device: str
    inode: str
    generation: str
    creationId: str

    def __post_init__(self) -> None:
        if (
            any(
                type(n) is not str
                or not re.fullmatch(r"[1-9][0-9]{0,19}", n)
                or int(n) >= 2**64
                for n in (self.device, self.inode)
            )
            or type(self.generation) is not str
            or not re.fullmatch(r"[0-9a-f]{8}", self.generation)
            or not _hex64(self.creationId)
        ):
            raise WorkingError("working_unavailable")


def require_distinct_objects(objects: Iterable[AndroidObject]) -> None:
    inodes: set[tuple[str, str]] = set()
    marks: set[str] = set()
    for obj in objects:
        if type(obj) is not AndroidObject:
            raise WorkingError("working_unavailable")
        key = obj.device, obj.inode
        if key in inodes or obj.creationId in marks:
            raise WorkingError("working_unavailable")
        inodes.add(key)
        marks.add(obj.creationId)


@dataclass(frozen=True, slots=True, repr=False)
class AndroidFile:
    """Android v2. Both objects are bound into approvals and checkpoints."""

    store: str
    resource: str
    directory: AndroidObject
    database: AndroidObject
    version: int = 2

    def __post_init__(self) -> None:
        _check_binding(self.store, self.resource)
        if type(self.version) is not int or self.version != 2:
            raise WorkingError("working_unavailable")
        require_distinct_objects((self.directory, self.database))
        if self.directory.device != self.database.device:
            raise WorkingError("working_unavailable")


WorkingIdentity = WorkingFile | AndroidFile


def is_working_file(value: object) -> TypeGuard[WorkingIdentity]:
    return type(value) is WorkingFile or type(value) is AndroidFile


def read_object(doc: object) -> AndroidObject:
    fields = {"device", "inode", "generation", "creationId"}
    if type(doc) is not dict or doc.keys() != fields:
        raise WorkingError("working_unavailable")
    return AndroidObject(**doc)


def read_file(doc: object) -> WorkingIdentity:
    """Accept only the two exact persisted shapes. Never infer a missing version."""
    if type(doc) is not dict:
        raise WorkingError("working_unavailable")
    if doc.keys() == {"store", "resource", "device", "inode", "birth"}:
        return WorkingFile(**doc)
    if doc.keys() != {"store", "resource", "directory", "database", "version"}:
        raise WorkingError("working_unavailable")
    return AndroidFile(
        doc["store"],
        doc["resource"],
        read_object(doc["directory"]),
        read_object(doc["database"]),
        doc["version"],
    )


def physical_key(file: WorkingIdentity) -> str:
    """Alias exclusion follows the database even under a different binding."""
    if type(file) is WorkingFile:
        return f"{file.device}:{file.inode}:{file.birth}"
    if type(file) is not AndroidFile:
        raise WorkingError("working_unavailable")
    db = file.database
    parts = [file.version, db.device, db.inode, db.generation, db.creationId]
    return sha256(json.dumps(parts, separators=(",", ":")).encode()).hexdigest()


@dataclass(frozen=True, slots=True, repr=False)
class StoreImage:
    """All files sharing a physical lock and rollback and backup domain."""

    entries: tuple[tuple[WritableInfo, WorkingIdentity], ...]
    backup: str | None

    def __post_init__(self) -> None:
        if not self.entries or type(self.entries) is not tuple:
            raise WorkingError("working_unavailable")
        linux_inodes = set()
        objects: list[AndroidObject] = []
        for entry in self.entries:
            if type(entry) is not tuple or len(entry) != 2:
                raise WorkingError("working_unavailable")
            info, file = entry
            if (
                type(info) is not WritableInfo
                or not is_working_file(file)
                or info.writable_id != file.resource
                or type(info.label) is not str
                or not 1 <= len(info.label) <= 128
                or info.label.strip() != info.label
                or not info.label.isprintable()
                or normalize("NFKC", info.label) in {".", ".."}
                or any(c in normalize("NFKC", info.label) for c in "/\\:")
            ):
                raise WorkingError("working_unavailable")
            if isinstance(file, WorkingFile):
                key = file.device, file.inode
                if key in linux_inodes:
                    raise WorkingError("working_unavailable")
                linux_inodes.add(key)
            else:
                objects.extend((file.directory, file.database))
        require_distinct_objects(objects)
        files = self.files
        if (
            (linux_inodes and objects)
            or len({f.store for f in files}) != 1
            or len({f.resource for f in files}) != len(files)
            or (self.backup is not None and not _hex64(self.backup))
        ):
            raise WorkingError("working_unavailable")
        ordered = tuple(sorted(self.entries, key=lambda pair: pair[1].resource))
        object.__setattr__(self, "entries", ordered)

    @property
    def files(self) -> tuple[WorkingIdentity, ...]:
        return tuple(file for _, file in self.entries)


class WorkingWrite(Protocol):
    """A single request and native transaction. Never retained for another batch."""

    def reserve(
        self,
        binding: TargetBinding,
        operation: TargetOperation,
        file: WorkingIdentity,
        *,
        custody: CustodyPin | None = None,
    ) -> UUID:
        """Commit the exclusive claim before opening the file for writing."""
        ...

    def started(self, file: WorkingIdentity, evidence: str) -> None:
        """Under the native writer lock, persist a pre-mutation digest."""
        ...

    def committing(self, file: WorkingIdentity, evidence: str) -> None:
        """Persist verified intent before entering the one-use commit guard."""
        ...

    def pin(self, cursor: Any) -> None:
        """Lock the claim and its approval with the final authority cursor."""
        ...

    def committed(self, file: WorkingIdentity, nonce: UUID) -> None:
        """Record an explicit native commit acknowledgement for this reservation."""
        ...

    def rolled_back(self) -> None:
        """Only after a definitive rollback or proof no mutation was dispatched."""
        ...
