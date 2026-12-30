"""A review-only dictionary of the saved design, independent of any live plan."""

from __future__ import annotations

import hashlib
import json
import re

from schemii.common.backends.design import (
    CreationDialect,
    CreationPlan,
    DesignDialect,
    DesignTable,
    DesignValidationError,
    SchemiiDesignContent,
)
from schemii.schemii.workspaces.models import SchemiiWorkspace

from .models import SchemiiDesign


_BLOCKERS = {
    "dependency_cycle": "Break the dependency cycle before creating these objects.",
    "recursive_reference": "Resolve the self-referencing view.",
    "unsupported_dependency": "A dependency cannot be scheduled in creation order.",
    "ambiguous_binding": "Qualify ambiguous object references in the source design.",
    "invalid_view_definition": "Review the source view definitions.",
    "external_sequence": "A default needs a sequence outside this design.",
    "unverified_default": "Sequence prerequisites for a default could not be verified.",
    "creation_blocked": "The provider could not verify creation. Review the source design.",
}


class _Dictionary:
    """Only selected structure and local display names may reach the file."""

    def __init__(self, content: SchemiiDesignContent, plan: CreationPlan):
        self.aliases: dict[str, str] = {}
        self.labels: dict[str, dict[str, str]] = {}
        tables = {table.id: table.name for table in content.tables}
        self.columns = {
            col.id: self.name(col.name)
            for table in content.tables
            for col in table.columns
        }
        self.schema = {
            "types": [
                {
                    **self.label(t.id, t.kind, t.name),
                    "enumValueCount": len(t.enum_values),
                    "checkCount": len(t.checks),
                    "notNull": t.not_null,
                }
                for t in content.types
            ],
            "tables": [self.table(table, plan) for table in content.tables],
            "relationships": [
                {
                    **self.label(
                        fk.id, "relationship", fk.name, tables[fk.source_table_id]
                    ),
                    "sourceColumns": [self.columns[c] for c in fk.source_column_ids],
                    "targetTable": self.name(tables[fk.target_table_id]),
                    "targetColumns": [self.columns[c] for c in fk.target_column_ids],
                    "onUpdate": fk.on_update,
                    "onDelete": fk.on_delete,
                    "deferrable": fk.deferrable,
                    "initiallyDeferred": fk.initially_deferred,
                }
                for fk in content.relationships
            ],
            "routines": [self.label(f.id, f.kind, f.name) for f in content.functions],
            "views": [self.label(v.id, v.kind, v.name) for v in content.views],
            "triggers": [
                {
                    **self.label(t.id, "trigger", t.name, t.relation_name),
                    "timing": t.timing,
                    "events": t.events,
                    "orientation": t.orientation,
                }
                for t in content.triggers
            ],
        }

    def name(self, value: str) -> str:
        # Quoted identifiers can contain comments or entire statements.
        if value.isidentifier() and not re.search(r"[0-9a-fA-F]{32}", value):
            return value
        return self.aliases.setdefault(value, f"[name {len(self.aliases) + 1}]")

    def label(
        self, owner: str, kind: str, name: str, relation: str | None = None
    ) -> dict[str, str]:
        label = {"kind": kind, "name": self.name(name)}
        if relation is not None:
            key = "sourceTable" if kind == "relationship" else "relation"
            label[key] = self.name(relation)
        self.labels[owner] = label
        return label

    def table(self, table: DesignTable, plan: CreationPlan) -> dict[str, object]:
        return {
            **self.label(table.id, "table", table.name),
            "columns": [
                {
                    "name": self.columns[col.id],
                    "typeFamily": plan.column_families[col.id],
                    "nullable": col.nullable,
                    "identity": col.identity,
                    "hasDefault": col.default_expression is not None,
                    "generated": col.generated_expression is not None,
                }
                for col in table.columns
            ],
            "keys": [
                {
                    "name": self.name(key.name),
                    "kind": key.kind,
                    "columns": [self.columns[c] for c in key.column_ids],
                }
                for key in table.keys
            ],
            "checks": [self.name(check.name) for check in table.checks],
            "indexes": [
                {
                    **self.label(index.id, "index", index.name, table.name),
                    "columns": [self.columns[c] for c in index.column_ids],
                    "include": [self.columns[c] for c in index.include_column_ids],
                    "unique": index.unique,
                    "hasExpression": index.expression is not None,
                    "partial": index.predicate is not None,
                }
                for index in table.indexes
            ],
        }


def export_handoff(
    dialect: DesignDialect,
    design: SchemiiDesign,
    namespace: str | None,
    workspace: SchemiiWorkspace | None,
) -> str:
    if not isinstance(dialect, CreationDialect):
        raise DesignValidationError("This provider does not support a schema handoff.")
    plan = dialect.creation_plan(design.content, namespace=namespace)
    try:
        dictionary = _Dictionary(design.content, plan)
    except KeyError:
        raise DesignValidationError(
            "Repair missing schema references before sharing."
        ) from None
    warnings = [
        "Schema names are visible. Review them before sharing. Definitions and values are omitted.",
    ]
    summary = workspace.import_summary if workspace else None
    if workspace and workspace.portable_warnings:
        warnings.append(
            "The imported design carries source warnings. Review them with the author before use."
        )
    if summary and (not summary.complete or summary.issues):
        warnings.append(
            "The original catalog import reported incomplete coverage or warnings."
        )
    if dictionary.aliases:
        warnings.append(
            "Bracketed aliases replace names with spaces, punctuation or long hexadecimal strings."
        )
    if not dictionary.labels:
        warnings.append("This revision contains no schema objects.")
    if any(step.external for step in plan.steps):
        warnings.append(
            "Verify external prerequisites at the destination. Their names are withheld."
        )
    if design.content.functions:
        warnings.append(
            "Check routine signatures, bodies and runtime dependencies separately."
        )
    blockers = []
    if plan.blocker:
        code = plan.blocker if plan.blocker in _BLOCKERS else "creation_blocked"
        blockers.append({"code": code, "message": _BLOCKERS[code]})

    document = {
        "format": "schemii_handoff",
        "formatVersion": 1,
        "designRevision": design.revision,
        "dictionary": dictionary.schema,
        "warnings": warnings,
        "blockers": blockers,
        "creationOrder": [
            {
                "step": i,
                **dictionary.labels[step.object_id],
                "requires": step.requires,
                "externalPrerequisites": step.external,
            }
            for i, step in enumerate(plan.steps, 1)
        ],
        "operatorSteps": [
            "Verify the revision and checksum. Resolve blockers and review warnings with the author.",
            "Obtain the complete design separately and bind it to the intended destination namespace.",
            "Run a fresh migration review against that destination. Check dependencies and data loss.",
            "Confirm a recovery plan and obtain separate approval at the destination before applying.",
            "Apply the reviewed changes once. Verify the catalog and review again for remaining changes.",
        ],
        "boundaries": [
            "Creation order describes an empty schema only. Existing targets need a reviewed migration.",
            "This dictionary cannot be imported or executed. It conveys no authority or approval.",
            "Committed drops and conversions may permanently lose data. Undoing design edits cannot restore it.",
        ],
        "checksumMethod": (
            "SHA-256 of this redacted document excluding the checksum field, encoded as compact "
            "UTF-8 JSON with recursively sorted keys and unescaped non-ASCII characters."
        ),
    }
    canonical = json.dumps(
        document, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )
    document["checksum"] = hashlib.sha256(canonical.encode()).hexdigest()
    text = json.dumps(document, ensure_ascii=False, sort_keys=True, indent=2) + "\n"
    if len(text.encode()) > 16 * 1024 * 1024:
        raise DesignValidationError(
            "The handoff exceeds 16 MiB. Export a smaller design."
        )
    return text
