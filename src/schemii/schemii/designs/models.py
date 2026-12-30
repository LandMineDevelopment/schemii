"""Source-of-truth contracts for database-independent Schemii designs."""

from __future__ import annotations

from typing import Annotated, Any, Literal

from pydantic import Field, model_validator

from schemii.common.api.models import ApiModel
from schemii.common.backends.analysis import QueryAnalysis
from schemii.common.backends.design import (
    DesignDomainCheck,
    DesignExpression,
    DesignIdentifier,
    DesignObjectId,
    SchemiiDesignContent,
)


DesignRevision = Annotated[int, Field(strict=True, ge=0)]

DesignObjectKind = Literal[
    "type",
    "table",
    "column",
    "key",
    "check",
    "index",
    "relationship",
    "routine",
    "view",
    "trigger",
]
DesignDeletionSeverity = Literal["behavior", "performance", "integrity", "data_loss"]
DesignHistoryGroupId = Annotated[str, Field(pattern=r"^dgrp_[0-9a-f]{32}$")]


class DesignTypeAnalysisRequest(ApiModel):
    definition: DesignExpression


class DesignTypeAnalysis(ApiModel):
    name: DesignIdentifier
    kind: Literal["enum", "domain"]
    enum_values: list[Annotated[str, Field(max_length=63)]]
    base_type: Annotated[str, Field(min_length=1, max_length=512)] | None = None
    default_expression: DesignExpression | None = None
    not_null: bool
    checks: list[DesignDomainCheck]
    collation: Annotated[str, Field(min_length=1, max_length=255)] | None = None


class DesignRoutineAnalysisRequest(ApiModel):
    definition: DesignExpression


class DesignRoutineAnalysis(ApiModel):
    name: DesignIdentifier
    kind: Literal["function", "procedure"]
    arguments: DesignExpression
    identity_arguments: DesignExpression
    return_type: DesignExpression | None = None
    language: DesignIdentifier


class DesignTriggerAnalysisRequest(ApiModel):
    definition: DesignExpression


class DesignTriggerAnalysis(ApiModel):
    name: DesignIdentifier
    relation_name: DesignIdentifier
    timing: Literal["before", "after", "instead_of"]
    events: list[Literal["insert", "update", "delete", "truncate"]]
    orientation: Literal["row", "statement"]
    function_name: Annotated[str, Field(min_length=1, max_length=255)]
    function_arguments: list[DesignExpression]
    update_columns: list[DesignIdentifier]
    referenced_columns: list[DesignIdentifier]
    when_expression: DesignExpression | None = None
    transition_relations: list[DesignExpression]
    constraint: bool
    deferrable: bool
    initially_deferred: bool


class ViewAnalysisConsumer(ApiModel):
    id: DesignObjectId
    name: DesignIdentifier
    kind: Literal["view", "materialized_view"]


class DesignViewAnalysisRequest(ApiModel):
    view_id: DesignObjectId | None = None
    name: DesignIdentifier
    definition: DesignExpression


class DesignViewAnalysis(QueryAnalysis):
    consumers: list[ViewAnalysisConsumer] = Field(default_factory=list)


class DesignDeletionImpactNode(ApiModel):
    """One source-derived object affected by deleting another design object."""

    object_id: DesignObjectId
    kind: DesignObjectKind
    name: Annotated[str, Field(min_length=1, max_length=512)]
    context: Annotated[str, Field(min_length=1, max_length=512)] | None = None
    consequence: Annotated[str, Field(min_length=1, max_length=1024)]
    severity: DesignDeletionSeverity
    table_id: DesignObjectId | None = None
    table_name: DesignIdentifier | None = None
    children: list[DesignDeletionImpactNode] = Field(default_factory=list, max_length=20_000)


class DesignDeletionImpact(ApiModel):
    """Current-revision preflight for one explicit desired-object deletion."""

    design_revision: DesignRevision
    target: DesignDeletionImpactNode
    blocked: bool
    dependents: list[DesignDeletionImpactNode] = Field(default_factory=list, max_length=20_000)


class SchemiiDesign(ApiModel):
    """Versioned desired state; live PostgreSQL state is never stored here."""

    workspace_id: str = Field(pattern=r"^ws_[0-9a-f]{32}$")
    revision: DesignRevision
    content: SchemiiDesignContent
    fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")


class ChangedDefinition(ApiModel):
    kind: Literal["table", "view", "index", "trigger"]
    name: str


class DefinitionReview(ApiModel):
    """Changed definitions in a saved working design. Never an executable plan."""

    workspace_id: str
    revision: int
    source_fingerprint: str
    design_fingerprint: str
    changes: list[ChangedDefinition]


class SchemiiDesignReplace(ApiModel):
    """Optimistic complete replacement of user-authored desired state."""

    expected_design_revision: DesignRevision
    content: SchemiiDesignContent
    history_group_id: DesignHistoryGroupId | None = None


class DesignChangeItem(ApiModel):
    """One source-derived semantic difference between complete designs."""

    operation: Literal["added", "removed", "changed", "renamed"]
    kind: DesignObjectKind
    name: Annotated[str, Field(min_length=1, max_length=512)]
    previous_name: Annotated[str, Field(min_length=1, max_length=512)] | None = None


class DesignChangeSummary(ApiModel):
    """Compact server-derived description of one semantic design action."""

    title: Annotated[str, Field(min_length=1, max_length=1024)]
    change_count: Annotated[int, Field(strict=True, ge=0)]
    changes: list[DesignChangeItem] = Field(default_factory=list, max_length=20_000)


class DesignHistoryDeltaOperation(ApiModel):
    """One server-derived operation for an immediate optimistic history preview."""

    operation: Literal["add", "remove", "replace"]
    path: list[str | int] = Field(default_factory=list, max_length=128)
    value: Any = None


class DesignHistoryAction(ApiModel):
    """The exact next undo or redo action available at the current cursor."""

    title: Annotated[str, Field(min_length=1, max_length=1024)]
    change_count: Annotated[int, Field(strict=True, ge=1)]
    crosses_baseline: bool = False
    delta: list[DesignHistoryDeltaOperation] = Field(
        default_factory=list,
        max_length=50_000,
    )


class DesignHistoryBaseline(ApiModel):
    """The server-owned destination used by reset-to-baseline."""

    kind: Literal["workspace_start", "postgresql"]
    id: Annotated[str, Field(min_length=1, max_length=64)]
    revision: Annotated[int, Field(strict=True, ge=0)]
    design_revision: DesignRevision
    label: Annotated[str, Field(min_length=1, max_length=256)]
    fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    complete: bool = True


class DesignHistoryState(ApiModel):
    """Durable undo/redo cursor and current reset destination."""

    design_revision: DesignRevision
    can_undo: bool
    can_redo: bool
    undo: DesignHistoryAction | None = None
    redo: DesignHistoryAction | None = None
    baseline: DesignHistoryBaseline
    can_reset_to_baseline: bool
    reset_blocked_reason: Annotated[str, Field(min_length=1, max_length=2048)] | None = None
    retained_action_limit: Annotated[int, Field(strict=True, ge=1)] = 100


class DesignHistoryTransitionRequest(ApiModel):
    """Optimistic authorization for one server-selected history transition."""

    expected_design_revision: DesignRevision


class DesignBaselineResetPreview(ApiModel):
    """Immutable review of replacing desired state with its synchronization point."""

    design_revision: DesignRevision
    baseline: DesignHistoryBaseline
    summary: DesignChangeSummary
    review_digest: str = Field(pattern=r"^[0-9a-f]{64}$")


class DesignBaselineResetRequest(ApiModel):
    """Apply exactly one previously reviewed metadata-only baseline reset."""

    expected_design_revision: DesignRevision
    baseline_id: Annotated[str, Field(min_length=1, max_length=64)]
    baseline_revision: Annotated[int, Field(strict=True, ge=0)]
    review_digest: str = Field(pattern=r"^[0-9a-f]{64}$")


class DesignObjectPosition(ApiModel):
    """Canvas position keyed by a stable desired-design object ID."""

    object_id: DesignObjectId
    layer: Literal["tables", "views"]
    x: Annotated[float, Field(strict=True, ge=-1_000_000, le=1_000_000)]
    y: Annotated[float, Field(strict=True, ge=-1_000_000, le=1_000_000)]


class SchemiiDesignLayoutContent(ApiModel):
    """Target-independent placement; cameras remain browser-owned."""

    objects: list[DesignObjectPosition] = Field(default_factory=list, max_length=20_000)

    @model_validator(mode="after")
    def unique_objects(self) -> "SchemiiDesignLayoutContent":
        object_ids = [position.object_id for position in self.objects]
        if len(object_ids) != len(set(object_ids)):
            raise ValueError("design layout object IDs must be unique")
        return self


class SchemiiDesignLayout(ApiModel):
    """Versioned visual state validated against one desired-design revision."""

    workspace_id: str = Field(pattern=r"^ws_[0-9a-f]{32}$")
    revision: Annotated[int, Field(strict=True, ge=0)]
    design_revision: DesignRevision
    content: SchemiiDesignLayoutContent


class DesignWorkspaceSnapshot(ApiModel):
    """One revision-consistent design, layout, and server-owned history cursor."""

    design: SchemiiDesign
    layout: SchemiiDesignLayout
    history: DesignHistoryState

    @model_validator(mode="after")
    def one_design_revision(self) -> "DesignWorkspaceSnapshot":
        revisions = {
            self.design.revision,
            self.layout.design_revision,
            self.history.design_revision,
        }
        if len(revisions) != 1:
            raise ValueError(
                "design snapshots must use one semantic design revision"
            )
        return self


class DesignHistoryMutation(DesignWorkspaceSnapshot):
    """Atomic semantic transition with its refreshed canonical snapshot."""


class SchemiiDesignLayoutReplace(ApiModel):
    """Optimistic complete replacement of target-independent visual state."""

    expected_layout_revision: Annotated[int, Field(strict=True, ge=0)]
    expected_design_revision: DesignRevision
    content: SchemiiDesignLayoutContent


class SchemiiDesignExportRequest(ApiModel):
    """Render an editable design without requiring a PostgreSQL target."""

    expected_design_revision: DesignRevision
    format: Literal[
        "postgresql_sql", "schemii_json", "schemii_portable", "schemii_handoff"
    ] = "postgresql_sql"
    include_drop_statements: bool = False


class SchemiiDesignExport(ApiModel):
    """Deterministic downloadable representation of one design revision."""

    workspace_id: str = Field(pattern=r"^ws_[0-9a-f]{32}$")
    design_revision: DesignRevision
    file_name: Annotated[str, Field(min_length=1, max_length=255)]
    media_type: Literal["application/sql", "application/json"]
    content: Annotated[str, Field(max_length=16 * 1024 * 1024)]
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
