"""Private, versioned inputs for one reviewed insert-only batch."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from hashlib import sha256
import json
import math
import re
from typing import Protocol, runtime_checkable
from uuid import UUID

from schemii.common.connections.operations import TargetBinding

from .files import MAX_BYTES, MAX_COLUMNS, MAX_VALUE, Row, WorkingError, size
from .working import WorkingIdentity, is_working_file


def _identifier(name: str) -> None:
    if type(name) is not str or not name or len(name) > 200 or "\0" in name:
        raise WorkingError("working_invalid")
    if len(name.encode()) > 200:
        raise WorkingError("working_limit")


def _encode(batch: ImportBatch, **evidence: object) -> bytes:
    """Preserve ordered storage classes. Only byte strings become objects."""
    return json.dumps(
        dict(evidence, table=batch.table, columns=batch.columns, rows=batch.rows),
        default=lambda blob: {"blob": blob.hex()},
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode()


@dataclass(frozen=True, slots=True, repr=False)
class ImportBatch:
    """Each cell maps to the destination column at the same position."""

    table: str
    columns: tuple[str, ...]
    rows: tuple[Row, ...]

    def __post_init__(self) -> None:
        if type(self.columns) is not tuple or type(self.rows) is not tuple:
            raise WorkingError("working_invalid")
        if not 1 <= len(self.columns) < MAX_COLUMNS or not 1 <= len(self.rows) <= 100:
            raise WorkingError("working_limit")
        try:
            _identifier(self.table)
            for name in self.columns:
                _identifier(name)
            if len(set(self.columns)) != len(self.columns):
                raise WorkingError("working_invalid")
            remaining = MAX_BYTES // 4
            for row in self.rows:
                if type(row) is not tuple or len(row) != len(self.columns):
                    raise WorkingError("working_invalid")
                width = 0
                for value in row:
                    if value is not None and type(value) not in (
                        str,
                        bytes,
                        int,
                        float,
                    ):
                        raise WorkingError("working_invalid")
                    if isinstance(value, (str, bytes)) and len(value) > MAX_VALUE:
                        raise WorkingError("working_limit")
                    if (
                        (type(value) is str and "\0" in value)
                        or (type(value) is int and not -(2**63) <= value < 2**63)
                        or (type(value) is float and not math.isfinite(value))
                    ):
                        raise WorkingError("working_invalid")
                    width += size(value)
                remaining -= width
                # Reserve the native row identity in each verification digest.
                if width > MAX_VALUE - 8 or remaining < 0:
                    raise WorkingError("working_limit")
        except UnicodeError:
            raise WorkingError("working_invalid") from None

    def fingerprint(self, operation_id: UUID) -> str:
        """Compare a resubmission without retaining cells or reopening the file."""
        return sha256(_encode(self, operation_id=str(operation_id))).hexdigest()


@dataclass(frozen=True, slots=True, repr=False)
class ImportPlan:
    """Recompute from resupplied typed input. Persist only review digests."""

    batch: ImportBatch
    file: WorkingIdentity
    binding: TargetBinding
    role_id: str
    adapter_version: int
    schema_digest: str
    data_digest: str
    image_digest: str
    version: int = 1
    digest: str = ""

    def __post_init__(self) -> None:
        if (
            type(self.version) is not int
            or self.version != 1
            or type(self.batch) is not ImportBatch
            or not is_working_file(self.file)
            or type(self.binding) is not TargetBinding
            or type(self.role_id) is not str
            or not self.role_id
            or type(self.adapter_version) is not int
            or self.adapter_version < 1
            or type(self.digest) is not str
            or any(
                type(value) is not str or not re.fullmatch("[0-9a-f]{64}", value)
                for value in (self.schema_digest, self.data_digest, self.image_digest)
            )
        ):
            raise WorkingError("working_invalid")
        digest = sha256(self.canonical()).hexdigest()
        if self.digest != "" and self.digest != digest:
            raise WorkingError("working_stale")
        object.__setattr__(self, "digest", digest)

    def canonical(self) -> bytes:
        return _encode(
            self.batch,
            operation="insert-exact-batch",
            version=self.version,
            binding=asdict(self.binding),
            role=self.role_id,
            adapter=self.adapter_version,
            file=asdict(self.file),
            schema=self.schema_digest,
            data=self.data_digest,
            image=self.image_digest,
        )


@runtime_checkable
class WorkingImportSession(Protocol):
    def plan_import(self, batch: ImportBatch) -> ImportPlan: ...
    def import_batch(self, plan: ImportPlan) -> int: ...
