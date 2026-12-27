"""Private identity and one-use writer checkpoints for managed working files."""

from __future__ import annotations

from dataclasses import dataclass
import re
from typing import TYPE_CHECKING, Any, Protocol
from uuid import UUID

from . import TargetOperation
from .files import WorkingError

if TYPE_CHECKING:
    from schemii.common.connections.operations import TargetBinding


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


class WorkingWrite(Protocol):
    """A single request and native transaction. Never retained for another batch."""

    def reserve(
        self, binding: TargetBinding, operation: TargetOperation, file: WorkingFile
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
