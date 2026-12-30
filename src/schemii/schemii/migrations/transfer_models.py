"""A copy review is a precondition for one ordinary, undoable design edit."""

from dataclasses import dataclass
from typing import Annotated

from pydantic import AwareDatetime, Field

from schemii.common.api.models import ApiModel
from schemii.common.backends.ddl import MigrationStep, MigrationWarning
from schemii.schemii.designs.models import DesignRevision, SchemiiDesign
from schemii.schemii.workspaces.models import SchemiiWorkspace

from .models import AdoptionChange, MigrationConflict, MigrationDriftStatus, MigrationExternalChange
from .repository import BaselineRecord


WorkspaceId = Annotated[str, Field(pattern=r"^ws_[0-9a-f]{32}$")]
Digest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]


class TransferRequest(ApiModel):
    expected_design_revision: DesignRevision
    target_workspace_id: WorkspaceId
    expected_target_workspace_revision: int = Field(strict=True, ge=1)
    expected_target_design_revision: DesignRevision


class TransferConfirm(TransferRequest):
    review_digest: Digest
    expires_at: AwareDatetime
    confirm_copy: bool = Field(strict=True)


class TransferReview(ApiModel):
    source_workspace_id: WorkspaceId
    source_design_revision: DesignRevision
    source_warnings: list[str]
    target_workspace_id: WorkspaceId
    target_workspace_revision: int
    target_design_revision: DesignRevision
    connection_id: str
    database: str
    namespace: str
    permissions: list[str]
    existing_changes: list[AdoptionChange]
    copy_changes: list[AdoptionChange]
    drift_status: MigrationDriftStatus
    external_changes: list[MigrationExternalChange]
    conflicts: list[MigrationConflict]
    steps: list[MigrationStep]
    warnings: list[MigrationWarning]
    blocking_differences: list[MigrationWarning]
    can_confirm: bool
    expires_at: AwareDatetime


class TransferPreview(TransferReview):
    review_digest: Digest


class TransferResult(ApiModel):
    workspace_id: WorkspaceId
    design_revision: DesignRevision
    design_fingerprint: Digest


@dataclass(frozen=True)
class TransferInputs:
    source: SchemiiWorkspace
    original: SchemiiDesign
    target: SchemiiWorkspace
    current: SchemiiDesign
    baseline: BaselineRecord
