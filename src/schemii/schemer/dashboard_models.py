"""Dashboard configuration only: no query results are retained."""
from datetime import datetime
from typing import Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from pydantic import Field, model_serializer, model_validator
from schemii.schemoo.models import Contract, MeasureReference, SelectedField, ScopeSelection, ReportFilter
from .pivot import PIVOT_MEASURE_GUIDANCE, PivotOptions

KPI_GUIDANCE = "For a KPI, aggregate one source field. To show each group, switch to an aggregation report."
DRILL_LIMIT = "Tile and drill columns together can use at most 64 distinct source fields."


class DashboardSummary(Contract):
    id: str
    name: str
    tile_count: int


class SharedTileSummary(Contract):
    id: str
    title: str
    kind: str


class SharedDashboardSummary(Contract):
    """The original library contract for a report shared with the caller."""

    id: str
    name: str
    revision: int
    tiles: list[SharedTileSummary]


class TimeAnalysis(Contract):
    table: str = Field(min_length=1, max_length=200)
    column: str = Field(min_length=1, max_length=200)
    granularity: Literal["day", "week", "month", "year"] = "month"
    timezone: str = Field(default="UTC", min_length=1, max_length=100)
    week_start: Literal["monday", "sunday"] = "monday"
    comparison: Literal["none", "previous_period", "prior_year"] = "none"
    running_total: bool = False

    @model_validator(mode="after")
    def valid_timezone(self):
        try:
            ZoneInfo(self.timezone)
        except (ZoneInfoNotFoundError, ValueError):
            raise ValueError("Choose a valid IANA timezone, such as UTC or America/New_York") from None
        return self


_InlineKind = Literal["detail", "aggregate", "bar", "line", "donut", "kpi"]


class _Tile(Contract):
    id: str = Field(min_length=1, max_length=100)
    title: str = Field(min_length=1, max_length=128)
    kind: str
    dimensions: list[SelectedField] = Field(default_factory=list, max_length=64)
    measures: list[SelectedField] = Field(default_factory=list, max_length=64)
    detail_fields: list[SelectedField] = Field(default_factory=list, max_length=64)
    selections: dict[str, ScopeSelection] = Field(default_factory=dict, max_length=20)
    report_filters: list[ReportFilter] = Field(default_factory=list, max_length=32)
    limit: int = Field(default=100, ge=1, le=100)
    time_analysis: TimeAnalysis | None = None

    @property
    def measure_count(self) -> int:
        return len(self.measures)

    def drill_sources(self, measures=None) -> list[SelectedField]:
        """One raw source per column, including measures used under several aggregates."""
        fields = [*self.dimensions, *(self.measures if measures is None else measures), *self.detail_fields]
        return list({(field.table, field.column): field for field in fields}.values())

    @model_validator(mode="after")
    def valid_view(self):
        if not self.title.strip():
            raise ValueError("Tile title cannot be blank")
        if any(f.aggregate != "none" for f in self.dimensions + self.detail_fields):
            raise ValueError("Dimensions and detail columns must be raw fields")
        if len(self.dimensions) + self.measure_count > 64:
            raise ValueError("A tile supports at most 64 output fields")
        for fields in (self.dimensions, self.measures, self.detail_fields):
            if len({(f.table, f.column, f.aggregate) for f in fields}) != len(fields):
                raise ValueError("Duplicate tile fields are not allowed")
        if self.kind == "detail":
            if not self.detail_fields or self.dimensions or self.measure_count:
                raise ValueError("Detail tiles require detail columns and no grouped fields")
        elif not self.measure_count:
            raise ValueError("Analytic tiles require at least one measure")
        if self.kind in {"bar", "line", "donut"} and not self.dimensions:
            raise ValueError("Charts require at least one dimension")
        if self.kind == "donut" and self.measure_count != 1:
            raise ValueError("Donut charts require exactly one measure")
        if self.kind == "kpi" and (self.dimensions or self.measure_count != 1):
            raise ValueError("KPI tiles require one measure and no dimensions")
        if self.time_analysis:
            if (self.time_analysis.table, self.time_analysis.column) not in {(f.table, f.column) for f in self.dimensions}:
                raise ValueError("The time field must be a selected dimension")
            if any(f.aggregate == "none" for f in self.measures):
                raise ValueError("Time analysis measures require an explicit aggregation")
        return self


class InlineDashboardTile(_Tile):
    kind: _InlineKind


class KpiComparison(Contract):
    kind: Literal["target", "baseline"]
    value: str = Field(
        max_length=128,
        pattern=r"^[+-]?(?:[0-9]+(?:\.[0-9]+)?|\.[0-9]+)$",
        description="Plain decimal text in the raw units of the KPI measure.",
    )
    favorable: Literal["higher", "lower"]


class DashboardTile(_Tile):
    kind: Literal[_InlineKind, "pivot"]
    pivot: PivotOptions | None = Field(
        default=None,
        description="Select one or two row dimensions, then one or two column dimensions. "
                    "Subtotals default on for two-level axes. " + PIVOT_MEASURE_GUIDANCE,
    )
    measure: MeasureReference | None = Field(
        default=None,
        description="One visible measure or calculation at the dashboard's model revision. Leave measures empty. "
                    "To switch back to inline fields, send measure: null on the same tile.",
    )
    comparison: KpiComparison | None = Field(
        default=None, description="Optional numeric KPI reference. Send null to clear it."
    )

    @property
    def measure_count(self) -> int:
        return len(self.measures) + int(self.measure is not None)

    @model_validator(mode="after")
    def valid_measure(self):
        if self.comparison and self.kind != "kpi":
            raise ValueError("Only KPI tiles support a target or baseline.")
        if self.measure and self.measures:
            raise ValueError("Choose either a saved measure or inline measures.")
        if self.measure and self.time_analysis:
            extra = (3 if self.time_analysis.comparison != "none" else 0) + int(self.time_analysis.running_total)
            if len(self.dimensions) + self.measure_count + extra > 64:
                raise ValueError("Choose fewer dimensions. Calendar results support at most 64 output fields.")
            if self.kind == "pivot":
                raise ValueError("Time analysis is unavailable for pivots.")
        if self.kind == "pivot":
            if self.pivot is None:
                self.pivot = PivotOptions()
            if not self.measure or len(self.dimensions) != self.pivot.row_levels + self.pivot.column_levels:
                raise ValueError("Choose a saved measure and one distinct dimension per pivot level, rows first.")
        elif self.pivot is not None:
            raise ValueError("Only pivot tiles support pivot totals.")
        return self

    @model_serializer(mode="wrap")
    def serialize_tile(self, handler):
        data = handler(self)
        if self.measure is None:
            data.pop("measure", None)
        if self.comparison is None:
            data.pop("comparison", None)
        if self.pivot is None:
            data.pop("pivot", None)
        return data


class _DashboardDefinition(Contract):
    name: str = Field(min_length=1, max_length=128)
    model_id: str = Field(pattern=r"^model_[0-9a-f]{32}$")
    model_revision: int = Field(ge=1)
    optional_filters: list[str] = Field(default_factory=list, max_length=20)
    selections: dict[str, ScopeSelection] = Field(default_factory=dict, max_length=20)
    tiles: list[DashboardTile] = Field(default_factory=list, max_length=64)

    @property
    def has_named_measures(self) -> bool:
        return any(tile.measure is not None for tile in self.tiles)

    @property
    def has_comparisons(self) -> bool:
        return any(tile.comparison is not None for tile in self.tiles)

    @model_validator(mode="after")
    def valid_dashboard(self):
        if not self.name.strip():
            raise ValueError("Dashboard name cannot be blank")
        if len({t.id for t in self.tiles}) != len(self.tiles):
            raise ValueError("Tile IDs must be unique within a dashboard")
        if len(set(self.optional_filters)) != len(self.optional_filters) or any(not item or len(item) > 200 for item in self.optional_filters):
            raise ValueError("Optional dashboard filters need unique model scope IDs")
        return self


class DashboardCreate(_DashboardDefinition):
    # Apply new authoring constraints on writes. Older stored definitions
    # must still open so the owner can repair a tile without losing it.
    @model_validator(mode="after")
    def valid_analytics(self):
        for tile in self.tiles:
            if tile.kind == "kpi" and tile.measures and tile.measures[0].aggregate == "none":
                raise ValueError(f"{tile.title}: {KPI_GUIDANCE}")
            if tile.detail_fields and len(tile.drill_sources()) > 64:
                raise ValueError(f"{tile.title}: {DRILL_LIMIT}")
        return self


class DashboardUpdate(DashboardCreate):
    expected_revision: int = Field(ge=1)
    removed_measure_tile_ids: list[str] = Field(
        default_factory=list, max_length=64,
        description="Exactly the previously saved measure tiles deleted by this edit. "
                    "For conversion to inline fields keep the tile and set measure to null.",
    )
    removed_comparison_tile_ids: list[str] = Field(
        default_factory=list, max_length=64,
        description="Exactly the tiles with KPI comparisons deleted by this edit.",
    )


class Dashboard(_DashboardDefinition):
    id: str
    owner_id: str
    revision: int = Field(ge=1)
    created_at: datetime
    updated_at: datetime
