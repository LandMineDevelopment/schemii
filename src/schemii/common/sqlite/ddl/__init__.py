"""Offline editing of versioned definition documents using isolated recreation."""

from __future__ import annotations

from functools import partial

from schemii.common.backends.budgets import ReadBudget
from schemii.common.backends.design import (
    DefinitionDesign,
    DefinitionEdit,
    DefinitionError,
    DesignImport,
)
from schemii.common.backends.schema import SchemaModel

from ..codec import native_catalog
from .document import (
    SQLiteDesignDocument,
    edit_sqlite_document,
    sqlite_document_from_catalog,
)
from .export import export_sqlite_json, export_sqlite_sql
from .validation import validate_sqlite_definitions


def _identities(document: SQLiteDesignDocument) -> list[tuple[str, str, str]]:
    # An edit can change generated indexes and sqlite_sequence. Only compare
    # explicit definitions. Protected schemas reject any change.
    return [(obj.kind, obj.name, obj.table_name) for obj in document.definitions()]


def _decode(document: DefinitionDesign) -> SQLiteDesignDocument:
    if type(document) is not DefinitionDesign:
        raise DefinitionError("invalid_document")
    try:
        return SQLiteDesignDocument.model_validate_json(document.content)
    except ValueError:
        raise DefinitionError("invalid_document") from None


class Designs:
    """Native offline operations. No saved profile, credentials or target lease."""

    @staticmethod
    def import_design(schema: SchemaModel, saved: str | None = None) -> DesignImport:
        source = sqlite_document_from_catalog(native_catalog(schema))
        desired = (
            source if saved is None else SQLiteDesignDocument.model_validate_json(saved)
        )
        encoded = export_sqlite_json(desired)
        if saved is not None and saved != encoded:
            raise DefinitionError("invalid_document")
        if source != desired and _identities(source) != _identities(desired):
            raise DefinitionError("identity_mismatch")
        return DesignImport(DefinitionDesign(encoded, desired.eligibility))

    @staticmethod
    def validate_design(
        document: DefinitionDesign, *, budget: ReadBudget | None = None
    ) -> None:
        export_sqlite_sql(
            _decode(document),
            validate=partial(validate_sqlite_definitions, budget=budget),
        )

    @staticmethod
    def edit_design(
        document: DefinitionDesign,
        edits: tuple[DefinitionEdit, ...],
        *,
        budget: ReadBudget | None = None,
    ) -> DefinitionDesign:
        if (
            not isinstance(edits, tuple)
            or not edits
            or any(type(e) is not DefinitionEdit for e in edits)
        ):
            raise DefinitionError("invalid_definition")
        validate = partial(validate_sqlite_definitions, budget=budget)
        current = _decode(document)
        # A direct save must pass the same recreation gate as a read or SQL export.
        export_sqlite_sql(current, validate=validate)
        desired = edit_sqlite_document(current, edits, validate=validate)
        export_sqlite_sql(desired, validate=validate)
        return DefinitionDesign(export_sqlite_json(desired), desired.eligibility)

    @staticmethod
    def export_design(
        document: DefinitionDesign,
        format: str,
        *,
        include_drops: bool = False,
        namespace: str | None = None,
        budget: ReadBudget | None = None,
    ) -> str:
        if include_drops or format not in {"sql", "json"}:
            raise DefinitionError("unsupported_definition")
        checked = _decode(document)
        if format == "json":
            return export_sqlite_json(checked)
        return export_sqlite_sql(
            checked, validate=partial(validate_sqlite_definitions, budget=budget)
        )
