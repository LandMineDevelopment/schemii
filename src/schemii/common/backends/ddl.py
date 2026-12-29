"""Optional, operation-scoped schema change capabilities and review values."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from contextlib import AbstractContextManager
from dataclasses import dataclass
from typing import Annotated, Any, Literal, Protocol, runtime_checkable

from pydantic import Field, model_validator

from schemii.common.api.models import ApiModel
from schemii.common.connections.operations import TargetBinding

from . import TargetIdentity
from .design import DesignIdentifier, DesignObjectId, SchemiiDesignContent
from .schema import SchemaModel


MigrationObjectKind = Literal[
    "schema",
    "type",
    "table",
    "column",
    "constraint",
    "index",
    "relationship",
    "function",
    "procedure",
    "view",
    "materialized_view",
    "trigger",
]


class ColumnTypeConversionChoice(ApiModel):
    column_id: DesignObjectId
    strategy: Literal["strict", "custom"]
    expression: Annotated[str, Field(min_length=1, max_length=8192)] | None = None

    @model_validator(mode="after")
    def explicit_expression(self) -> "ColumnTypeConversionChoice":
        if self.strategy == "custom" and not (self.expression or "").strip():
            raise ValueError("a custom conversion requires a USING expression")
        if self.strategy == "strict" and self.expression is not None:
            raise ValueError("the server supplies the strict conversion expression")
        return self


class ColumnTypeConversion(ApiModel):
    column_id: DesignObjectId
    table_id: DesignObjectId
    table_name: DesignIdentifier
    column_name: DesignIdentifier
    source_type: str
    target_type: str
    reason: str
    default_expression: str
    strategy: Literal["strict", "custom"] | None = None
    expression: str | None = None
    validation_error: str | None = None


class MigrationWarning(ApiModel):
    """One source-derived operational or drift warning."""

    code: Annotated[str, Field(min_length=1, max_length=128)]
    message: Annotated[str, Field(min_length=1, max_length=2048)]
    object_path: str | None = Field(default=None, max_length=1024)


class MigrationStep(ApiModel):
    """One exact ordered SQL statement compiled and validated by the server."""

    index: Annotated[int, Field(strict=True, ge=1)]
    object_kind: MigrationObjectKind
    object_path: Annotated[str, Field(min_length=1, max_length=1024)]
    operation: Annotated[str, Field(min_length=1, max_length=128)]
    sql: Annotated[str, Field(min_length=1, max_length=1024 * 1024)]
    destructive: bool
    requires_lock: bool
    data_movement: bool = False


class MigrationColumnOrderRebuild(ApiModel):
    """One explicit physical-order reconstruction choice derived by the server."""

    table_id: DesignObjectId
    table_name: DesignIdentifier
    current_order: list[DesignIdentifier] = Field(min_length=1, max_length=1600)
    desired_order: list[DesignIdentifier] = Field(min_length=1, max_length=1600)
    selected: bool
    eligible: bool
    contains_data: bool
    blocking_reasons: list[Annotated[str, Field(min_length=1, max_length=2048)]] = (
        Field(
            default_factory=list,
            max_length=100,
        )
    )


TypeChangeDisposition = Literal["equivalent", "safe", "blocked"]


@dataclass(frozen=True, slots=True)
class TypeChangeDecision:
    disposition: TypeChangeDisposition
    reason: str


@dataclass(frozen=True, slots=True)
class DDLRequest:
    """The inspected schema and aligned versions supplied by the review owner."""

    catalog: SchemaModel
    live: SchemiiDesignContent
    desired: SchemiiDesignContent
    conversions: tuple[ColumnTypeConversionChoice, ...] = ()
    rebuild_table_ids: tuple[str, ...] | None = None


@dataclass(frozen=True, slots=True)
class DDLPlan:
    """Exact provider statements and preconditions stored with the human review."""

    binding: TargetBinding
    target_identity: dict[str, Any]
    namespace: str
    catalog_fingerprint: str
    live: SchemiiDesignContent
    desired: SchemiiDesignContent
    steps: tuple[MigrationStep, ...]
    conversions: tuple[ColumnTypeConversion, ...]
    rebuilds: tuple[MigrationColumnOrderRebuild, ...]
    required_empty_tables: tuple[str, ...]
    rebuild_table_ids: tuple[str, ...]
    blockers: tuple[MigrationWarning, ...]


class DDLPlanningError(Exception):
    def __init__(self, code: str, message: str, *, retryable: bool = False):
        self.code = code
        self.retryable = retryable
        super().__init__(message)


@dataclass(frozen=True, slots=True)
class DDLComparison:
    remaining_step_count: int
    blockers: tuple[MigrationWarning, ...]
    physical_order_mismatches: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class DDLResult:
    transaction_id: str
    target_identity: dict[str, Any]
    completed_step_count: int


@dataclass(frozen=True, slots=True)
class TransactionEvidence:
    status: Literal["committed", "aborted", "in progress"]
    target_identity: dict[str, Any]


@runtime_checkable
class AdoptionSession(Protocol):
    """Hold the reviewed target stable through a metadata-only checkpoint.

    The caller invokes the read again after acquiring its own locks. No native
    handle or target mutation is part of this capability.
    """

    def lock_adoption(
        self, plan: DDLPlan
    ) -> AbstractContextManager[Callable[[], SchemaModel]]: ...


@runtime_checkable
class DDLSession(Protocol):
    def plan_ddl(self, request: DDLRequest) -> DDLPlan: ...

    def apply_ddl(
        self,
        plan: DDLPlan,
        on_started: Callable[[str, dict[str, Any]], None],
        on_intended: Callable[[SchemaModel], None],
    ) -> DDLResult: ...

    def transaction_status(self, transaction_id: str) -> TransactionEvidence: ...


@runtime_checkable
class DDLDialect(Protocol):
    def assess_type_change(
        self, source_type: str, target_type: str
    ) -> TypeChangeDecision: ...

    def equivalent_checks(
        self, left: str, right: str, column_types: Mapping[str, str]
    ) -> bool: ...

    def compare_ddl(
        self, plan: DDLPlan, inspected: SchemiiDesignContent
    ) -> DDLComparison: ...

    def matches_legacy_target(
        self, identity: TargetIdentity, database: str
    ) -> bool: ...
