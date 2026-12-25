"""Deterministic, schema-only exports from saved SQLite desired state."""

from __future__ import annotations

import json

from schemii.common.backends.design import DefinitionError

from .definitions import SQLiteValidator
from .document import (
    SQLiteDesignDocument,
    checked_sqlite_document,
    sqlite_document_from_catalog,
)


def export_sqlite_json(document: SQLiteDesignDocument) -> str:
    """Protected definitions are preserved here even when creation is blocked."""
    return json.dumps(
        checked_sqlite_document(document).model_dump(mode="json"),
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )


def export_sqlite_sql(
    document: SQLiteDesignDocument, *, validate: SQLiteValidator
) -> str:
    """Only emit a complete schema that recreates the exact saved evidence."""
    try:
        import sqlite3
    except ImportError:
        raise DefinitionError("sqlite_unavailable") from None

    definitions = checked_sqlite_document(document).definitions()
    statements = []
    for definition in definitions:
        # SQLite retains whitespace before the terminator on STRICT tables
        # and partial indexes. Add a newline only to end a line comment.
        statement = definition.sql + ";\n"
        if not sqlite3.complete_statement(statement):
            statement = definition.sql + "\n;\n"
            if not sqlite3.complete_statement(statement):
                raise DefinitionError("incomplete_definition", definition.ordinal)
        statements.append(definition.model_copy(update={"sql": statement}))
    # Inspect exactly the bytes we will emit, including any new terminators.
    if sqlite_document_from_catalog(validate(tuple(statements))) != document:
        raise DefinitionError("recreation_mismatch")
    return "".join(item.sql for item in statements)
