"""One offline editor for authored designs and saved source definitions."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import TYPE_CHECKING, Generic, Literal, TypeVar, cast

from schemii.common.backends.budgets import ReadBudget
from schemii.common.backends.design import (
    DefinitionDesign,
    DefinitionError,
    DesignDialect,
    DesignEdits,
    DesignValidationError,
    SchemiiDesignContent,
    authored_content_document,
)
from schemii.common.backends.registry import design_dialect
from schemii.common.backends.schema import SchemaModel

from .deletion_impact import validate_design_transition
from .models import (
    ChangedDefinition,
    DefinitionReview,
    SchemiiDesign,
    SchemiiDesignExport,
    SchemiiDesignExportRequest,
)

if TYPE_CHECKING:
    from schemii.schemii.workspaces.models import SchemiiWorkspace
    from schemii.schemii.workspaces.snapshot_models import SnapshotWorkspace


Document = TypeVar("Document", SchemiiDesignContent, DefinitionDesign)


@dataclass(frozen=True, slots=True)
class DesignService(Generic[Document]):
    """Edit and export the exact document selected by the owner-scoped store."""

    dialect: DesignDialect
    document: Document
    budget: ReadBudget | None = None

    @staticmethod
    def authored(content: SchemiiDesignContent) -> DesignService[SchemiiDesignContent]:
        # Untagged authored content predates target selection and remains editable
        # even if a workspace's optional live connection no longer exists.
        return DesignService(design_dialect({}), content)

    @staticmethod
    def restore(
        catalog: SchemaModel,
        saved: str | None,
        budget: ReadBudget,
    ) -> DesignService[DefinitionDesign]:
        # The checked source supplies the engine, never the proposed edits.
        dialect = design_dialect({"engine": catalog.engine, "version": catalog.version})
        loaded = dialect.import_design(catalog, saved)
        if not isinstance(loaded.document, DefinitionDesign) or loaded.issues:
            raise ValueError("Expected an exact definition document")
        return DesignService(dialect, loaded.document, budget)

    def edit(self, edits: DesignEdits) -> Document:
        updated = self.dialect.edit_design(self.document, edits, budget=self.budget)
        if isinstance(self.document, SchemiiDesignContent):
            if not isinstance(updated, SchemiiDesignContent):
                raise DesignValidationError("Expected structured content")
            try:
                validate_design_transition(self.document, updated)
            except ValueError as error:
                raise DesignValidationError(
                    str(error), details={"reason": "dependent_object"}
                ) from error
        elif not isinstance(updated, DefinitionDesign):
            raise DefinitionError("invalid_document")
        elif len(updated.content.encode()) > 16 * 1024 * 1024:
            raise DefinitionError("snapshot_limit")
        return cast(Document, updated)

    def export(
        self,
        format: Literal["sql", "json"],
        *,
        include_drops: bool = False,
        namespace: str | None = None,
    ) -> str:
        if self.budget:
            self.budget.check()
        body = self.dialect.export_design(
            self.document,
            format,
            include_drops=include_drops,
            namespace=namespace,
            budget=self.budget,
        )
        if self.budget:
            self.budget.check()
        return body


def review_definitions(
    saved: SnapshotWorkspace, document: DefinitionDesign
) -> DefinitionReview:
    """Compare exact, editable definitions after the dialect has checked the identities."""
    original = {
        (item["kind"], item["name"]): item["sql"]
        for item in json.loads(saved.catalog_json)["objects"]
    }
    desired = json.loads(document.content)
    return DefinitionReview(
        workspace_id=saved.id,
        revision=saved.revision,
        source_fingerprint=saved.fingerprint,
        design_fingerprint=desired["fingerprint"],
        changes=[
            ChangedDefinition(kind=item["kind"], name=item["name"])
            for item, entry in zip(
                desired["objects"], document.eligibility, strict=True
            )
            if entry.editable and original[item["kind"], item["name"]] != item["sql"]
        ],
    )


def export_design(
    design: SchemiiDesign,
    request: SchemiiDesignExportRequest,
    *,
    namespace: str | None = None,
    workspace: SchemiiWorkspace | None = None,
) -> SchemiiDesignExport:
    """Render a saved authored design in its versioned download envelope."""
    media_type: Literal["application/json", "application/sql"]
    stem = f"schemii-{design.workspace_id}"
    if request.format == "schemii_handoff":
        from .handoff import export_handoff

        dialect = DesignService.authored(design.content).dialect
        content = export_handoff(dialect, design, namespace, workspace)
        stem = "schemii-handoff"
        extension = "json"
        media_type = "application/json"
    elif request.format == "schemii_json":
        document = {
            "formatVersion": 1,
            "workspaceId": design.workspace_id,
            "designRevision": design.revision,
            "fingerprint": design.fingerprint,
            "content": authored_content_document(design.content, by_alias=True),
        }
        content = (
            json.dumps(document, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
        )
        extension = "json"
        media_type = "application/json"
    elif request.format == "schemii_portable":
        from .portable import export_document

        if workspace is None or workspace.id != design.workspace_id:
            raise DesignValidationError("Portable export requires the saved workspace")
        content = export_document(workspace, design)
        extension = "schemii.json"
        media_type = "application/json"
    else:
        service = DesignService.authored(design.content)
        sql = service.export(
            "sql", include_drops=request.include_drop_statements, namespace=namespace
        )
        header = (
            "-- Generated by Schemii from saved desired state.\n"
            f"-- Workspace: {design.workspace_id}\n"
            f"-- Design revision: {design.revision}\n"
            f"-- Design fingerprint: {design.fingerprint}\n"
        )
        if namespace is not None:
            schema = service.dialect.quote_identifier(namespace)
            instructions = (
                f"Destination schema {schema} must exist and be writable.\n"
                "Run the complete script in a fresh session outside a transaction.\n"
                "Review explicit references to other schemas before running.\n"
                "Quoted routine bodies retain their own or the caller's search path at execution."
            )
            header += "".join(f"-- {line}\n" for line in instructions.splitlines())
        content = header + ("\n" + sql if sql.strip() else "")
        extension = "sql"
        media_type = "application/sql"
    return SchemiiDesignExport(
        workspace_id=design.workspace_id,
        design_revision=design.revision,
        file_name=f"{stem}-r{design.revision}.{extension}",
        media_type=media_type,
        content=content,
        sha256=hashlib.sha256(content.encode("utf-8")).hexdigest(),
    )
