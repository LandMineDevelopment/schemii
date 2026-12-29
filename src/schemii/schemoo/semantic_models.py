"""Consumer contracts. Only grouping fields and named filter choices are inputs."""

from typing import Literal

from pydantic import Field, model_validator

from .models import (
    Contract,
    FilterValue,
    Identifier,
    MeasureField,
    MeasureId,
    MeasureReference,
)


class FilterSelection(Contract):
    alternative_id: Identifier | None = None
    values: dict[Identifier, FilterValue] = Field(default_factory=dict, max_length=16)

    @model_validator(mode="after")
    def explicit_values(self):
        if any(value in (None, "", []) for value in self.values.values()):
            raise ValueError("Omit a parameter to use its saved default.")
        return self


class MeasureQuery(Contract):
    measure: MeasureReference
    dimensions: list[MeasureField] = Field(default_factory=list, max_length=63)
    selections: dict[Identifier, FilterSelection] = Field(default_factory=dict, max_length=20)
    limit: int = Field(default=100, ge=1, le=100, strict=True)

    @model_validator(mode="after")
    def distinct_dimensions(self):
        if len({(f.table, f.column) for f in self.dimensions}) != len(self.dimensions):
            raise ValueError("Choose each dimension only once.")
        return self


class FilterInput(Contract):
    id: Identifier
    type: Literal["source", "text", "uuid", "integer", "number", "boolean", "date"]
    multiple: bool
    required: bool


class FilterAlternative(Contract):
    id: Identifier
    inputs: list[FilterInput] = Field(max_length=16)


class FilterPolicy(Contract):
    id: Identifier
    kind: Literal["required", "conditional"]
    requirement: Literal["required", "optional"]
    row_behavior: Literal["require_matching", "keep_unmatched"]
    alternatives: list[FilterAlternative] = Field(min_length=1, max_length=12)


class Grain(Contract):
    table: Identifier
    key_count: int = Field(ge=1, le=32)


class MeasureInfo(Contract):
    id: MeasureId
    label: str = Field(min_length=1, max_length=100)
    units: str = Field(max_length=64)
    display_format: Literal["auto", "number", "percent"]
    grain: Grain
    dimensions: list[MeasureField] = Field(max_length=64)
    required_scope_ids: list[Identifier] = Field(max_length=20)


class AggregateInfo(MeasureInfo):
    aggregate: Literal["count", "count_distinct", "sum", "avg", "min", "max"]
    additivity: Literal["additive", "non_additive"]


class Calculation(Contract):
    operation: Literal["ratio", "percent_of_total"]
    numerator_id: MeasureId
    denominator_id: MeasureId
    denominator_grain: Literal["group", "total"]
    filter_scope: Literal["filtered"]


class CalculationInfo(MeasureInfo):
    calculation: Calculation
    component_ids: list[MeasureId] = Field(min_length=1, max_length=100)


class SemanticDefinitions(Contract):
    model_revision: int = Field(ge=1)
    measures: list[AggregateInfo | CalculationInfo] = Field(max_length=200)
    scopes: list[FilterPolicy] = Field(max_length=20)


class MeasureCatalog(SemanticDefinitions):
    model_id: Identifier


class SemanticManifest(SemanticDefinitions):
    version: Literal[1] = 1
    requires_rebinding: Literal[True] = True
    requires_revalidation: Literal[True] = True


class EffectiveScope(Contract):
    id: Identifier
    alternative_id: Identifier
    required_by_measure: bool


class MeasureExecution(Contract):
    model_id: Identifier
    measure: MeasureReference
    effective_scopes: list[EffectiveScope] = Field(max_length=20)
    output_index: int = Field(ge=0, le=63)
    row_limit: int = Field(ge=1, le=100)
    completeness: Literal["single_aggregate", "unknown_at_limit"]
    execution_url: str = Field(pattern=r"^/api/v1/common/query-executions/cex_[0-9a-f]{32}$")
