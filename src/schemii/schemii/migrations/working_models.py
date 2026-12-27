"""Public working-copy reviews contain mappings and digests, never native evidence."""

from __future__ import annotations

import math
import re
from typing import Annotated, Literal

from pydantic import ConfigDict, Field, UUID4

from schemii.common.api.models import ApiModel
from schemii.common.backends.files import MAX_COLUMNS, MAX_VALUE, Scalar, WorkingError
from schemii.common.backends.working_import import ImportBatch
from schemii.schemii.working_claims import Outcome
from schemii.schemii.workspaces.snapshot_service import Revision

Digest = Annotated[str, Field(strict=True, pattern=r"^[0-9a-f]{64}$")]
Name = Annotated[str, Field(strict=True, min_length=1, max_length=200)]
Operation = Literal["migration_apply", "bulk_import"]


class _Input(ApiModel):
    model_config = ConfigDict(validate_by_name=False, populate_by_name=False)


class Cell(_Input):
    """Keep 64-bit integers and arbitrary bytes independent of JSON number parsing."""

    storage_class: Literal["integer", "real", "text", "blob", "null"]
    value: str | None = Field(max_length=2 * MAX_VALUE, repr=False)

    def decode(self) -> Scalar:
        value = self.value
        if value is None:
            if self.storage_class == "null":
                return None
        elif self.storage_class == "text":
            return value
        elif self.storage_class == "integer":
            if re.fullmatch(r"0|-?[1-9][0-9]{0,18}", value):
                return int(value)
        elif self.storage_class == "real":
            if len(value) <= 64 and re.fullmatch(
                r"-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?", value
            ):
                number = float(value)
                if math.isfinite(number) and (
                    number or not re.search("[1-9]", value.lower().split("e")[0])
                ):
                    return number
        elif self.storage_class == "blob":
            if len(value) % 2 == 0 and re.fullmatch("[0-9a-f]*", value):
                return bytes.fromhex(value)
        raise WorkingError("working_invalid")


class Batch(_Input):
    table: Name
    columns: list[Name] = Field(min_length=1, max_length=MAX_COLUMNS - 1)
    rows: list[
        Annotated[list[Cell], Field(min_length=1, max_length=MAX_COLUMNS - 1)]
    ] = Field(min_length=1, max_length=100, repr=False)

    def decode(self) -> ImportBatch:
        # The provider contract owns row shape, storage classes and byte limits.
        return ImportBatch(
            self.table,
            tuple(self.columns),
            tuple(tuple(cell.decode() for cell in row) for row in self.rows),
        )


class Actor(_Input):
    actor_id: str = Field(strict=True, min_length=1, max_length=128)


class ApprovalAttempt(_Input):
    chat_id: str = Field(pattern=r"^chat_[0-9a-f]{32}$")
    proposal_id: str = Field(pattern=r"^prop_[0-9a-f]{32}$")
    workspace_id: str = Field(pattern=r"^sw_[0-9a-f]{32}$")


class StatusRequest(Actor):
    approval: ApprovalAttempt | None = None


class ReviewRequest(Actor):
    expected_revision: Revision
    source_fingerprint: Digest
    operation: Operation
    batch: Batch | None = Field(default=None, repr=False)


class ApplyRequest(Actor):
    digest: Digest
    confirmed: bool = Field(strict=True)
    batch: Batch | None = Field(default=None, repr=False)


class DispositionRequest(Actor):
    replacement_review_id: UUID4
    evidence_digest: Digest
    batch: Batch | None = Field(default=None, repr=False)


class Preview(ApiModel):
    review_id: UUID4
    digest: Digest
    operation: Operation
    workspace_id: str
    revision: Revision
    destructive: bool
    table: str
    columns: tuple[str, ...]
    rows: int
    additions: tuple[str, ...]
    required_bytes: int | None


class Result(ApiModel):
    operation_id: UUID4
    outcome: Outcome
    refresh_baseline: bool


class StatusResult(Result):
    approval_status: Literal["pending", "not_applied"] | None = None


class Disposition(ApiModel):
    operation_id: UUID4
    recorded: Literal[True]
