"""Author-only change review. Expose links and repairs, never query inputs."""

from typing import Literal

from pydantic import Field, model_validator

from schemii.schemoo.models import Contract, ModelDefinition
from schemii.schemoo.preview_impact import MAX_ISSUES, ImpactIssue, PreviewImpact

# Each saved report is already limited to 1 MiB. Bound bulk reads and planner
# work separately so even a library of small configurations has a fixed cost.
MAX_DASHBOARDS = 32
MAX_TILES = 256
MAX_PREVIEWS = 128
Coverage = Literal["complete", "partial", "unavailable"]


class ImpactRequest(Contract):
    expected_revision: int = Field(ge=1, strict=True)
    definition: ModelDefinition | None = Field(
        default=None,
        description="Full proposed replacement. Omit to review the current saved revision.",
    )
    dashboard_id: str | None = Field(
        default=None,
        pattern=r"^dashboard_[0-9a-f]{32}$",
        description="Review one owned dashboard against the saved model, without previews.",
    )

    @model_validator(mode="after")
    def saved_model_only(self):
        if self.dashboard_id is not None and self.definition is not None:
            raise ValueError("Omit definition when reviewing a single dashboard.")
        return self


class TileImpact(Contract):
    id: str
    title: str
    issues: list[ImpactIssue] = Field(max_length=MAX_ISSUES + 1)


class DashboardImpact(Contract):
    id: str
    name: str
    revision: int
    model_revision: int
    issues: list[ImpactIssue] = Field(max_length=MAX_ISSUES + 1)
    tiles: list[TileImpact] = Field(max_length=64)


class ModelImpact(Contract):
    model_id: str
    model_revision: int
    target_revision: int
    dashboard_coverage: Coverage
    preview_coverage: Coverage
    dashboards: list[DashboardImpact] = Field(max_length=MAX_DASHBOARDS)
    previews: list[PreviewImpact] = Field(max_length=MAX_PREVIEWS)
