"""Optional, operation-bound rebuilds of a saved definition."""

from __future__ import annotations

from dataclasses import dataclass
from hashlib import sha256
from typing import Protocol, runtime_checkable

from .design import DefinitionDesign
from .working import WorkingIdentity


@dataclass(frozen=True, slots=True, repr=False)
class RebuildPlan:
    """Keep file identity and evidence private. Authorize the digest server-side."""

    evidence: bytes
    file: WorkingIdentity
    source_fingerprint: str
    desired_fingerprint: str
    result_fingerprint: str
    table: str
    columns: tuple[str, ...]
    additions: tuple[str, ...]
    rows: int
    required_bytes: int

    @property
    def digest(self) -> str:
        return sha256(self.evidence).hexdigest()


@runtime_checkable
class RebuildSession(Protocol):
    def plan_rebuild(
        self, design: DefinitionDesign, *, source_fingerprint: str
    ) -> RebuildPlan: ...

    def apply_rebuild(self, design: DefinitionDesign, *, plan: RebuildPlan) -> str: ...
