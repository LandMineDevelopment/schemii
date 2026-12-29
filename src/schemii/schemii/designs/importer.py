"""Create a canvas and provenance summary from a provider's design projection."""

from __future__ import annotations

import math
from dataclasses import dataclass

from schemii.common.backends.design import DesignValidationError, SchemiiDesignContent
from schemii.common.backends.registry import design_dialect
from schemii.common.backends.schema import SchemaModel
from schemii.schemii.migrations.errors import MigrationServiceError
from schemii.schemii.workspaces.models import WorkspaceImportIssue, WorkspaceImportSummary

from .models import DesignObjectPosition, SchemiiDesignLayoutContent


@dataclass(frozen=True, slots=True)
class ImportedDesign:
    """A validated desired design and its immutable import provenance."""

    content: SchemiiDesignContent
    layout: SchemiiDesignLayoutContent
    summary: WorkspaceImportSummary


def initial_layout(content: SchemiiDesignContent) -> SchemiiDesignLayoutContent:
    tables = content.tables
    table_width = max(1, math.ceil(math.sqrt(len(tables))))
    objects = [
        DesignObjectPosition(
            object_id=table.id,
            layer="tables",
            x=float(100 + (index % table_width) * 380),
            y=float(100 + (index // table_width) * 340),
        )
        for index, table in enumerate(tables)
    ]
    view_width = max(1, math.ceil(math.sqrt(len(content.views))))
    objects.extend(
        DesignObjectPosition(
            object_id=view.id,
            layer="views",
            x=float(100 + (index % view_width) * 420),
            y=float(100 + (index // view_width) * 360),
        )
        for index, view in enumerate(content.views)
    )
    return SchemiiDesignLayoutContent(objects=objects)


def object_counts(content: SchemiiDesignContent) -> dict[str, int]:
    return {
        "tables": len(content.tables),
        "columns": sum(len(table.columns) for table in content.tables),
        "keys": sum(len(table.keys) for table in content.tables),
        "checks": sum(len(table.checks) for table in content.tables),
        "indexes": sum(len(table.indexes) for table in content.tables),
        "relationships": len(content.relationships),
        "functions": len(content.functions),
        "views": len(content.views),
        "triggers": len(content.triggers),
        "types": len(content.types),
    }


def import_catalog(catalog: SchemaModel) -> ImportedDesign:
    """Only editable, structured designs can seed an authored workspace."""
    dialect = design_dialect({"engine": catalog.engine, "version": catalog.version})
    try:
        imported = dialect.import_design(catalog)
    except DesignValidationError as error:
        raise MigrationServiceError(
            422, "unsupported_design_import", str(error), details=error.details
        ) from error
    content = imported.document
    if not isinstance(content, SchemiiDesignContent) or catalog.captured_at is None:
        raise ValueError("Expected a structured design")
    issues = [
        WorkspaceImportIssue.model_validate(issue, from_attributes=True)
        for issue in imported.issues
    ]
    summary = WorkspaceImportSummary(
        catalog_fingerprint=catalog.fingerprint,
        catalog_captured_at=catalog.captured_at,
        complete=not issues,
        imported_objects=object_counts(content),
        issues=issues,
    )
    return ImportedDesign(
        content=content,
        layout=initial_layout(content),
        summary=summary,
    )
