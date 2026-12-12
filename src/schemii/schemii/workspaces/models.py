"""Pydantic contracts for Schemii's saved workspace state."""

from __future__ import annotations

from datetime import datetime
from typing import Annotated

from pydantic import Field, field_validator, model_validator

from schemii.common.api.models import ApiModel
from schemii.common.connections.models import DatabaseName
from schemii.common.postgres.models import PostgresObjectIdentity


NamespaceName = Annotated[str, Field(min_length=1, max_length=63)]
TableName = Annotated[str, Field(min_length=1, max_length=63)]
ColumnName = Annotated[str, Field(min_length=1, max_length=63)]
WorkspaceName = Annotated[str, Field(min_length=1, max_length=128)]
Coordinate = Annotated[float, Field(strict=True, ge=-1_000_000, le=1_000_000)]


def _identifier(value: str) -> str:
    if not value or "\x00" in value or len(value.encode("utf-8")) > 63:
        raise ValueError("value must be a valid PostgreSQL identifier")
    return value


class TablePosition(ApiModel):
    """Saved canvas coordinates for one live PostgreSQL table."""

    name: TableName
    x: Coordinate
    y: Coordinate

    @field_validator("name")
    @classmethod
    def validate_name(cls, value: str) -> str:
        return _identifier(value)


class TableColumnDisplayOrder(ApiModel):
    """Presentation-only column order for one database-backed table."""

    name: TableName
    columns: list[ColumnName] = Field(min_length=1, max_length=1600)

    @field_validator("name")
    @classmethod
    def validate_name(cls, value: str) -> str:
        return _identifier(value)

    @field_validator("columns")
    @classmethod
    def validate_columns(cls, values: list[str]) -> list[str]:
        validated = [_identifier(value) for value in values]
        if len(validated) != len(set(validated)):
            raise ValueError("column display order must contain unique names")
        return validated


class WorkspaceImportIssue(ApiModel):
    """One source-derived catalog feature that was not imported losslessly."""

    category: Annotated[str, Field(min_length=1, max_length=64)]
    object_name: Annotated[str, Field(min_length=1, max_length=255)]
    reason: Annotated[str, Field(min_length=1, max_length=1024)]
    feature_code: str = "legacy_unrepresented_object"
    identity: PostgresObjectIdentity | None = None
    protected_scope: list[PostgresObjectIdentity] = Field(default_factory=list)
    dependency_complete: bool = Field(default=False, strict=True)
    unknown_reasons: list[str] = Field(default_factory=list)


class WorkspaceImportSummary(ApiModel):
    """Durable provenance and coverage for a PostgreSQL-seeded design."""

    catalog_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    catalog_captured_at: datetime
    complete: bool
    imported_objects: dict[str, Annotated[int, Field(strict=True, ge=0)]]
    issues: list[WorkspaceImportIssue] = Field(default_factory=list, max_length=20_000)
    safety_evidence_version: Annotated[int, Field(strict=True, ge=1)] | None = None
    migration_guidance: str = (
        "Historical import coverage does not establish operation-specific preservation safety."
    )

    @field_validator("catalog_captured_at")
    @classmethod
    def require_catalog_timezone(cls, value: datetime) -> datetime:
        if value.utcoffset() is None:
            raise ValueError("catalog capture timestamp must include a timezone")
        return value


class SchemiiWorkspaceCreate(ApiModel):
    """Create a database-independent editable design."""

    name: WorkspaceName = "Untitled schema"

    @field_validator("name", mode="before")
    @classmethod
    def normalize_name(cls, value: object) -> object:
        return value.strip() if isinstance(value, str) else value


class WorkspaceMetadataUpdate(SchemiiWorkspaceCreate):
    """Rename only the workspace label, preserving its target and children."""

    expected_revision: Annotated[int, Field(strict=True, ge=1)]
    name: WorkspaceName


class WorkspaceCreateRecord(SchemiiWorkspaceCreate):
    """Internal creation record with an optional fixed PostgreSQL identity."""

    connection_id: str | None = Field(default=None, pattern=r"^pg_[0-9a-f]{32}$")
    connection_owner_id: str | None = Field(default=None, exclude=True)
    database: DatabaseName | None = None
    namespace: NamespaceName | None = None

    @field_validator("database", "namespace")
    @classmethod
    def normalize_target(cls, value: str | None) -> str | None:
        return _identifier(value) if value is not None else None

    @model_validator(mode="after")
    def complete_optional_target(self) -> "WorkspaceCreateRecord":
        target = (self.connection_id, self.database, self.namespace)
        if any(value is not None for value in target) and not all(
            value is not None for value in target
        ):
            raise ValueError(
                "connectionId, database, and namespace must be supplied together"
            )
        return self


class SchemiiPostgresWorkspaceOpen(ApiModel):
    """Open one personal design bound to an exact saved PostgreSQL account."""

    connection_id: str = Field(pattern=r"^pg_[0-9a-f]{32}$")
    namespace: NamespaceName

    @field_validator("namespace")
    @classmethod
    def normalize_target(cls, value: str) -> str:
        return _identifier(value)


class SchemiiWorkspaceLayoutUpdate(ApiModel):
    """Optimistic revisions and live-catalog presentation state to persist."""

    expected_revision: Annotated[int, Field(strict=True, ge=1)]
    expected_connection_revision: Annotated[int, Field(strict=True, ge=1)]
    tables: list[TablePosition] = Field(max_length=10_000)
    column_orders: list[TableColumnDisplayOrder] | None = Field(
        default=None,
        max_length=10_000,
    )

    @model_validator(mode="after")
    def unique_table_names(self) -> "SchemiiWorkspaceLayoutUpdate":
        names = [table.name for table in self.tables]
        if len(names) != len(set(names)):
            raise ValueError("table positions must have unique names")
        order_names = [order.name for order in self.column_orders or []]
        if len(order_names) != len(set(order_names)):
            raise ValueError("column display orders must have unique table names")
        return self


class SchemiiWorkspace(ApiModel):
    """Owner-scoped workspace with a fixed creation-time database identity, if any."""

    id: str = Field(pattern=r"^ws_[0-9a-f]{32}$")
    revision: Annotated[int, Field(strict=True, ge=1)]
    name: WorkspaceName
    connection_id: str | None = Field(default=None, pattern=r"^pg_[0-9a-f]{32}$")
    connection_owner_id: str | None = Field(default=None, exclude=True)
    database: DatabaseName | None = None
    namespace: NamespaceName | None = None
    tables: list[TablePosition]
    column_orders: list[TableColumnDisplayOrder] = Field(default_factory=list)
    import_summary: WorkspaceImportSummary | None = None
    created_at: datetime
    updated_at: datetime

    @field_validator("created_at", "updated_at")
    @classmethod
    def require_timezone(cls, value: datetime) -> datetime:
        if value.utcoffset() is None:
            raise ValueError("workspace timestamps must include a timezone")
        return value

    @model_validator(mode="after")
    def valid_workspace(self) -> "SchemiiWorkspace":
        if self.updated_at < self.created_at:
            raise ValueError("updated_at cannot be earlier than created_at")
        names = [table.name for table in self.tables]
        if len(names) != len(set(names)):
            raise ValueError("workspace table positions must have unique names")
        order_names = [order.name for order in self.column_orders]
        if len(order_names) != len(set(order_names)):
            raise ValueError("workspace column display orders must have unique table names")
        target = (self.connection_id, self.database, self.namespace)
        if any(value is not None for value in target) and not all(
            value is not None for value in target
        ):
            raise ValueError("workspace PostgreSQL target must be complete or absent")
        if self.import_summary is not None and self.connection_id is None:
            raise ValueError("import provenance requires a targeted design workspace")
        return self
