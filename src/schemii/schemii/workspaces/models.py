"""Pydantic contracts for Schemii's saved workspace state."""

from __future__ import annotations

import json
from datetime import datetime
from typing import Annotated, TypeVar

from pydantic import AfterValidator, Field, field_validator, model_validator

from schemii.common.api.models import ApiModel
from schemii.common.backends.schema import ObjectIdentity, SchemaModel
from schemii.common.connections.models import ConnectionId, DatabaseName, is_file_id


# The workspace metadata columns cap each stored name at 63 UTF-8 bytes.
WorkspaceIdentifier = Annotated[DatabaseName, Field(max_length=63)]
WorkspaceName = Annotated[str, Field(min_length=1, max_length=128)]
Coordinate = Annotated[float, Field(strict=True, ge=-1_000_000, le=1_000_000)]
MAX_LAYOUT_TABLES = 10_000


def _bounded_warnings(values: list[str]) -> list[str]:
    if len(json.dumps(values, ensure_ascii=False).encode()) > 65_536:
        raise ValueError("Portable design warnings exceed 64 KiB")
    return values


PortableWarnings = Annotated[
    list[Annotated[str, Field(min_length=1, max_length=2048, pattern=r"^[^\x00]+$")]],
    Field(max_length=128),
    AfterValidator(_bounded_warnings),
]


def _structured_target(value: str) -> str:
    if is_file_id(value):
        raise ValueError("Open managed files as saved diagrams")
    return value


StructuredConnectionId = Annotated[ConnectionId, AfterValidator(_structured_target)]


class TablePosition(ApiModel):
    """Saved canvas coordinates for one live table."""

    name: WorkspaceIdentifier
    x: Coordinate
    y: Coordinate


class TableColumnDisplayOrder(ApiModel):
    """Presentation-only column order for one database-backed table."""

    name: WorkspaceIdentifier
    columns: list[WorkspaceIdentifier] = Field(min_length=1, max_length=1600)

    @field_validator("columns")
    @classmethod
    def validate_columns(cls, values: list[str]) -> list[str]:
        if len(values) != len(set(values)):
            raise ValueError("column display order must contain unique names")
        return values


class WorkspaceImportIssue(ApiModel):
    """One source-derived catalog feature that was not imported losslessly."""

    category: Annotated[str, Field(min_length=1, max_length=64)]
    object_name: Annotated[str, Field(min_length=1, max_length=255)]
    reason: Annotated[str, Field(min_length=1, max_length=1024)]
    feature_code: str = "legacy_unrepresented_object"
    identity: ObjectIdentity | None = None
    protected_scope: list[ObjectIdentity] = Field(default_factory=list)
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
    """Internal creation record with an optional fixed database identity."""

    connection_id: StructuredConnectionId | None = None
    connection_owner_id: str | None = Field(default=None, exclude=True)
    database: DatabaseName | None = None
    namespace: WorkspaceIdentifier | None = None
    # Only the server can supply a reviewed file destination.
    reviewed_id: str | None = Field(default=None, pattern=r"^ws_[0-9a-f]{32}$")
    portable_warnings: PortableWarnings = Field(default_factory=list)

    @model_validator(mode="after")
    def complete_optional_target(self) -> "WorkspaceCreateRecord":
        if self.reviewed_id and self.connection_id:
            raise ValueError("File imports must be detached")
        if self.portable_warnings and not self.reviewed_id:
            raise ValueError("File warnings require a reviewed import")
        if self.connection_owner_id is not None and self.connection_id is None:
            raise ValueError("connection owner requires a target")
        target = (self.connection_id, self.database, self.namespace)
        if any(value is not None for value in target) and not all(
            value is not None for value in target
        ):
            raise ValueError(
                "connectionId, database, and namespace must be supplied together"
            )
        return self


class SchemiiPostgresWorkspaceOpen(ApiModel):
    """Open one personal design bound to an exact saved account."""

    connection_id: StructuredConnectionId
    namespace: WorkspaceIdentifier


class SchemiiWorkspaceLayoutUpdate(ApiModel):
    """Optimistic revisions and live-catalog presentation state to persist."""

    expected_revision: Annotated[int, Field(strict=True, ge=1)]
    expected_connection_revision: Annotated[int, Field(strict=True, ge=1)]
    tables: list[TablePosition] = Field(max_length=MAX_LAYOUT_TABLES)
    column_orders: list[TableColumnDisplayOrder] | None = Field(
        default=None,
        max_length=MAX_LAYOUT_TABLES,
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
    connection_id: StructuredConnectionId | None = None
    connection_owner_id: str | None = Field(default=None, exclude=True)
    database: DatabaseName | None = None
    namespace: WorkspaceIdentifier | None = None
    tables: list[TablePosition]
    column_orders: list[TableColumnDisplayOrder] = Field(default_factory=list)
    import_summary: WorkspaceImportSummary | None = None
    portable_warnings: PortableWarnings = Field(default_factory=list)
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
        if self.connection_owner_id is not None and self.connection_id is None:
            raise ValueError("connection owner requires a target")
        target = (self.connection_id, self.database, self.namespace)
        if any(value is not None for value in target) and not all(
            value is not None for value in target
        ):
            raise ValueError("workspace PostgreSQL target must be complete or absent")
        if self.import_summary is not None and self.connection_id is None:
            raise ValueError("import provenance requires a targeted design workspace")
        return self

    def project_layout(
        self, catalog: SchemaModel, *, readable_only: bool,
    ) -> tuple[SchemiiWorkspace, list[TablePosition]]:
        """Pair the live diagram with saved positions for the authorized schema."""
        live_tables = {table.name for table in catalog.tables}
        positions = [item for item in self.tables if item.name in live_tables]
        updates: dict[str, object] = {"column_orders": reconcile_column_orders(self, catalog)}
        if readable_only:
            # Hidden names can also occur in saved layout and import history.
            updates.update(tables=positions, import_summary=None)
        return self.model_copy(update=updates, deep=True), positions


class WorkspaceCatalogResponse(ApiModel):
    """The authorized catalog and presentation state for the same workspace."""

    workspace: SchemiiWorkspace
    catalog: dict[str, object]
    positions: list[TablePosition]


_Entry = TypeVar("_Entry", TablePosition, TableColumnDisplayOrder)


def replace_visible(saved: list[_Entry], submitted: list[_Entry], editable: set[str]) -> list[_Entry]:
    """Replace editable slots in request order, retaining inaccessible preferences."""
    replacements = iter(item for item in submitted if item.name in editable)
    merged: list[_Entry] = []
    for item in saved:
        if item.name not in editable:
            merged.append(item)
        elif (replacement := next(replacements, None)) is not None:
            merged.append(replacement)
    merged.extend(replacements)
    return merged


def reconcile_column_orders(
    workspace: SchemiiWorkspace,
    catalog: SchemaModel,
) -> list[TableColumnDisplayOrder]:
    """Keep saved live names in preference order and append new columns by ordinal."""

    saved = {order.name: order.columns for order in workspace.column_orders}
    reconciled: list[TableColumnDisplayOrder] = []
    for table in catalog.tables:
        preferred = saved.get(table.name)
        if preferred is None:
            continue
        physical = [
            column.name
            for column in sorted(table.columns, key=lambda item: item.ordinal)
        ]
        live = set(physical)
        ordered = [column for column in preferred if column in live]
        included = set(ordered)
        ordered.extend(column for column in physical if column not in included)
        reconciled.append(TableColumnDisplayOrder(name=table.name, columns=ordered))
    return reconciled
