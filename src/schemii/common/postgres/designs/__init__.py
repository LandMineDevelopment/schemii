"""Offline authoring of structured schema designs."""

from __future__ import annotations

import json

from schemii.common.backends.budgets import ReadBudget
from schemii.common.backends.design import (
    DesignValidationError,
    SchemiiDesignContent,
    authored_content_document,
)

from ..models import _validate_identifier
from .export import creation_sql
from .handoff import creation_plan
from .importer import import_design
from .validation import validate_content


class Designs:
    """Version one uses full replacements of authored, source-derived content."""

    import_design = staticmethod(import_design)
    creation_plan = staticmethod(creation_plan)
    validate_identifier = staticmethod(_validate_identifier)

    @staticmethod
    def validate_design(
        document: SchemiiDesignContent, *, budget: ReadBudget | None = None
    ) -> None:
        if budget:
            budget.check()
        if type(document) is not SchemiiDesignContent:
            raise DesignValidationError("Expected structured design content")
        validate_content(document)

    @classmethod
    def edit_design(
        cls,
        document: SchemiiDesignContent,
        edits: SchemiiDesignContent,
        *,
        budget: ReadBudget | None = None,
    ) -> SchemiiDesignContent:
        if type(document) is not SchemiiDesignContent:
            raise DesignValidationError("Expected structured design content")
        cls.validate_design(edits, budget=budget)
        return edits

    @staticmethod
    def export_design(
        document: SchemiiDesignContent,
        format: str,
        *,
        include_drops: bool = False,
        namespace: str | None = None,
        budget: ReadBudget | None = None,
    ) -> str:
        if budget:
            budget.check()
        if type(document) is not SchemiiDesignContent:
            raise DesignValidationError("Expected structured design content")
        if format == "json":
            return (
                json.dumps(
                    authored_content_document(document, by_alias=True),
                    ensure_ascii=False,
                    indent=2,
                    sort_keys=True,
                )
                + "\n"
            )
        if format != "sql":
            raise DesignValidationError("Unknown design export format")
        try:
            dependencies = validate_content(document, namespace)
            return creation_sql(dependencies, include_drops)
        except DesignValidationError as error:
            error.details.setdefault("operation", "sql_export")
            raise
