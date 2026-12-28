"""Private identity and one-use writer checkpoints for managed working files."""

from __future__ import annotations

from dataclasses import dataclass
import re
from unicodedata import normalize
from typing import TYPE_CHECKING, Any, Protocol
from uuid import UUID

from . import TargetOperation
from .files import WorkingError, WritableInfo

if TYPE_CHECKING:
    from schemii.common.connections.operations import TargetBinding
    from schemii.common.metadata.custody import CustodyPin


@dataclass(frozen=True, slots=True, repr=False)
class WorkingFile:
    """Server-verified identity, independent of profile and inventory revisions."""

    store: str
    resource: str
    device: int
    inode: int
    birth: str

    def __post_init__(self) -> None:
        if (
            type(self.store) is not str
            or not re.fullmatch(r"[0-9a-f]{64}", self.store)
            or type(self.resource) is not str
            or not re.fullmatch(r"writable_[0-9a-f]{32}", self.resource)
            or any(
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
class StoreImage:
    """All files sharing a physical lock and rollback and backup domain."""

    entries: tuple[tuple[WritableInfo, WorkingFile], ...]
    backup: str | None

    def __post_init__(self) -> None:
        if not self.entries or type(self.entries) is not tuple:
            raise WorkingError("working_unavailable")
        for info, file in self.entries:
            if (
                type(info) is not WritableInfo
                or type(file) is not WorkingFile
                or info.writable_id != file.resource
                or type(info.label) is not str
                or not 1 <= len(info.label) <= 128
                or info.label.strip() != info.label
                or not info.label.isprintable()
                or normalize("NFKC", info.label) in {".", ".."}
                or any(c in normalize("NFKC", info.label) for c in "/\\:")
            ):
                raise WorkingError("working_unavailable")
        files = self.files
        if (
            len({f.store for f in files}) != 1
            or len({f.resource for f in files}) != len(files)
            or len({(f.device, f.inode, f.birth) for f in files}) != len(files)
            or (
                self.backup is not None
                and (
                    type(self.backup) is not str
                    or not re.fullmatch(r"[0-9a-f]{64}", self.backup)
                )
            )
        ):
            raise WorkingError("working_unavailable")
        ordered = tuple(sorted(self.entries, key=lambda pair: pair[1].resource))
        object.__setattr__(self, "entries", ordered)

    @property
    def files(self) -> tuple[WorkingFile, ...]:
        return tuple(file for _, file in self.entries)


class WorkingWrite(Protocol):
    """A single request and native transaction. Never retained for another batch."""

    def reserve(
        self,
        binding: TargetBinding,
        operation: TargetOperation,
        file: WorkingFile,
        *,
        custody: CustodyPin | None = None,
    ) -> UUID:
        """Commit the exclusive claim before opening the file for writing."""
        ...

    def started(self, file: WorkingFile, evidence: str) -> None:
        """Under the native writer lock, persist a pre-mutation digest."""
        ...

    def committing(self, file: WorkingFile, evidence: str) -> None:
        """Persist verified intent before entering the one-use commit guard."""
        ...

    def pin(self, cursor: Any) -> None:
        """Lock the claim and its approval with the final authority cursor."""
        ...

    def committed(self, file: WorkingFile, nonce: UUID) -> None:
        """Record an explicit native commit acknowledgement for this reservation."""
        ...

    def rolled_back(self) -> None:
        """Only after a definitive rollback or proof no mutation was dispatched."""
        ...
