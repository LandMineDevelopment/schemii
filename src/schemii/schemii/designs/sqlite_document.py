"""Immutable desired SQLite schemas. The original catalog and binding stay private.

Only accept edits against a server-owned document. A content fingerprint checks
replay fidelity, never provenance, access to a snapshot or permission to save.
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
import hashlib
from itertools import zip_longest
import json
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from schemii.common.sqlite.catalog import SQLiteCatalog, SQLiteObject, _fold, _resolve

from .sqlite_definitions import (
    SQLiteDefinition,
    SQLiteDesignError,
    SQLiteEdit,
    SQLiteValidator,
)
from .sqlite_tokens import definition_tokens, identifier


@dataclass(frozen=True)
class SQLiteEligibility:
    """The immutable catalog's protected flag is never an editing permission."""

    ordinal: int
    role: Literal["definition", "auxiliary", "protected"]
    reason: str | None

    @property
    def editable(self) -> bool:
        return self.role == "definition" and self.reason is None


# These describe details retained in CREATE source. Any new coverage gap must
# be reviewed before allowing a reconstruction.
_SOURCE_WARNINGS = {
    "table_constraints_in_sql",
    "generated_expression_in_sql",
    "index_expression_in_sql",
    "partial_predicate_in_sql",
    "trigger_dependencies_in_sql",
    "view_dependencies_in_sql",
}
_BLOCKERS = (
    "virtual_table_uninspected",
    "possible_shadow_table",
    "view_columns_unavailable",
    "table_flags_unavailable",
    "unresolved_foreign_key",
    "internal_table",
)


def _eligibility(ordinal: int, item: SQLiteObject) -> SQLiteEligibility:
    def protected(reason: str) -> SQLiteEligibility:
        return SQLiteEligibility(ordinal, "protected", reason)

    if item.virtual:
        return protected("virtual_table_uninspected")
    if (
        item.kind == "table"
        and item.name == item.table_name == "sqlite_sequence"
        and item.sql == "CREATE TABLE sqlite_sequence(name,seq)"
        and item.warnings == ("internal_table",)
    ):
        return SQLiteEligibility(ordinal, "auxiliary", "automatic_sequence")
    for warning in _BLOCKERS:
        if warning in item.warnings:
            return protected(warning)
    if set(item.warnings) - _SOURCE_WARNINGS:
        return protected("unknown_metadata")
    if item.kind == "index":
        if not item.index or not item.index.terms:
            return protected("index_metadata_unavailable")
        if item.index.origin in ("pk", "u"):
            if item.sql is not None:
                return protected("ambiguous_index")
            return SQLiteEligibility(ordinal, "auxiliary", "automatic_index")
    if _fold(item.name).startswith("SQLITE_"):
        return protected("internal_object")
    if not item.sql or not item.sql.strip() or "\0" in item.sql:
        return protected("definition_unavailable")
    if item.kind in ("table", "view") and not item.columns:
        return protected("columns_unavailable")
    if item.kind == "table" and (
        item.strict is None
        or item.without_rowid is None
        or item.foreign_keys is None
        or item.indexes is None
        or any(column.affinity is None for column in item.columns or ())
    ):
        return protected("table_metadata_unavailable")
    return SQLiteEligibility(ordinal, "definition", None)


class SQLiteDesignDocument(BaseModel):
    """Version 1 shares the native catalog's identity-free schema fingerprint."""

    model_config = ConfigDict(
        extra="forbid",
        frozen=True,
        strict=True,
        hide_input_in_errors=True,
        revalidate_instances="always",
    )

    engine: Literal["sqlite"]
    version: int = Field(ge=1, le=1)
    namespace: Literal["main"]
    objects: tuple[SQLiteObject, ...] = Field(repr=False)
    warnings: tuple[str, ...] = Field(repr=False)
    fingerprint: str = Field(pattern="^[a-f0-9]{64}$")

    @model_validator(mode="after")
    def _check_schema(self) -> SQLiteDesignDocument:
        seen = set()
        for item in self.objects:
            # Tables, views and indexes share a namespace. Triggers have their own.
            key = (item.kind == "trigger", _fold(item.name))
            if key in seen or "\0" in item.name or "\0" in item.table_name:
                raise ValueError("Ambiguous SQLite identity")
            seen.add(key)
        # Match SQLiteCatalog v1, including object order and opaque source.
        schema = self.model_dump(mode="json", exclude={"engine", "fingerprint"})
        raw = json.dumps(
            schema, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        )
        if hashlib.sha256(raw.encode()).hexdigest() != self.fingerprint:
            raise ValueError("SQLite design fingerprint mismatch")
        return self

    @property
    def eligibility(self) -> tuple[SQLiteEligibility, ...]:
        """Aligned with objects. A protected dependency blocks the whole batch."""
        entries = tuple(_eligibility(i, item) for i, item in enumerate(self.objects))
        if self._blocker(entries) is None:
            return entries
        return tuple(
            SQLiteEligibility(entry.ordinal, entry.role, "protected_schema")
            if entry.editable
            else entry
            for entry in entries
        )

    def _blocker(
        self, entries: tuple[SQLiteEligibility, ...]
    ) -> SQLiteDesignError | None:
        for entry in entries:
            if entry.role == "protected":
                return SQLiteDesignError(
                    entry.reason or "protected_schema", entry.ordinal
                )
        if set(self.warnings) - _SOURCE_WARNINGS - {"internal_table"}:
            return SQLiteDesignError("unknown_metadata")
        return None

    def definitions(self) -> tuple[SQLiteDefinition, ...]:
        """Return the complete ordered validation input, never a partial script."""
        entries = self.eligibility
        if blocker := self._blocker(entries):
            raise blocker
        return tuple(
            SQLiteDefinition(
                ordinal=entry.ordinal,
                kind=item.kind,
                name=item.name,
                table_name=item.table_name,
                sql=item.sql,
            )
            for entry, item in zip(entries, self.objects, strict=True)
            if entry.editable and item.sql is not None
        )


def checked_sqlite_document(document: SQLiteDesignDocument) -> SQLiteDesignDocument:
    """Reject misplaced private catalogs and unchecked Pydantic copies."""
    if type(document) is not SQLiteDesignDocument:
        raise SQLiteDesignError("invalid_document")
    try:
        return SQLiteDesignDocument.model_validate(document)
    except ValidationError:
        raise SQLiteDesignError("invalid_document") from None


def sqlite_document_from_catalog(catalog: SQLiteCatalog) -> SQLiteDesignDocument:
    """Project explicitly allowed fields from native evidence, never a target."""
    if (
        type(catalog) is not SQLiteCatalog
        or catalog.identity.resource.backend != "sqlite"
    ):
        raise SQLiteDesignError("invalid_catalog")
    try:
        return SQLiteDesignDocument(
            engine="sqlite",
            version=catalog.version,
            namespace=catalog.namespace,
            objects=catalog.objects,
            warnings=catalog.warnings,
            fingerprint=catalog.fingerprint,
        )
    except ValidationError:
        raise SQLiteDesignError("invalid_catalog") from None


def _resolved_references(
    child: SQLiteObject, tables: dict[str, SQLiteObject]
) -> dict[tuple[tuple[str, ...], str, tuple[str, ...] | None], tuple[str, ...] | None]:
    # SQLite numbers foreign keys in reverse declaration order. Match the
    # reference itself, independent of those numbers, actions and other edits.
    targets = {}
    for key in child.foreign_keys or ():
        name = _fold(key.target_table)
        parent = tables.get(name)
        declared = (
            tuple(map(_fold, key.source_columns)),
            name,
            tuple(map(_fold, key.target_columns)) if key.target_columns else None,
        )
        targets[declared] = _resolve(key, parent.columns if parent else None)
    return targets


def _index_evidence(
    item: SQLiteObject, tables: dict[str, SQLiteObject], ordinal: int
) -> dict:
    # Ignore a derived ordinal only when it still identifies the named column
    # on that side. Preserve rowid (-1), expression (-2) and all other evidence.
    owner = tables.get(_fold(item.table_name))
    if not owner or not owner.columns:
        raise SQLiteDesignError("unintended_change", ordinal)
    evidence = item.model_dump(exclude={"fingerprint"})
    for term in evidence["index"]["terms"]:
        cid = term["cid"]
        if cid < 0:
            continue
        if (
            cid >= len(owner.columns)
            or owner.columns[cid].cid != cid
            or owner.columns[cid].name != term["name"]
        ):
            raise SQLiteDesignError("unintended_change", ordinal)
        del term["cid"]
    return evidence


def _column_orders(
    document: SQLiteDesignDocument, *, writable: bool
) -> dict[str, tuple[str, ...]]:
    # A generated column participates in SELECT * but receives no INSERT value.
    return {
        _fold(item.name): tuple(
            _fold(c.name) for c in item.columns or () if not writable or c.hidden == 0
        )
        for item in document.objects
        if item.kind in ("table", "view")
    }


def _check_positions(
    sql: str, ordinal: int, inserts: set[str], projections: set[str]
) -> None:
    """Compilation alone cannot detect a same-arity change in column order."""
    tokens = definition_tokens(sql, ordinal)
    words = [_fold(token) for token in tokens]
    star = False
    from_list = [False]
    for i, word in enumerate(words):
        prior = words[i - 1] if i else ""
        if word == "INTO" and i + 1 < len(tokens):
            # INSERT, INSERT OR ... and REPLACE all use INTO. Trigger DML
            # requires an unqualified target. A column list pins the mapping.
            target = _fold(identifier(tokens[i + 1]))
            following = i + 2
            if following < len(words) and words[following] == "AS":
                following += 2
            if target in inserts and (
                following >= len(words) or words[following] != "("
            ):
                raise SQLiteDesignError("positional_dependency", ordinal)
        if word == ";":
            star = False
            from_list = [False]
        elif word == "*" and prior in ("SELECT", "DISTINCT", "ALL", ",", "."):
            star = True
        elif word == "(":
            from_list.append(from_list[-1] and prior in ("FROM", "JOIN", ",", "("))
        elif word == ")" and len(from_list) > 1:
            from_list.pop()
        elif word in ("WHERE", "GROUP", "ORDER", "LIMIT", "SELECT", "HAVING"):
            from_list[-1] = False
        elif word in ("FROM", "JOIN"):
            from_list[-1] = True
        elif star and from_list[-1] and prior in ("FROM", "JOIN", ",", "("):
            # A star may feed a named INSERT or a view with fixed output names.
            # Only consider relation slots, including main.name and join groups.
            source = i + 2 if i + 2 < len(words) and words[i + 1] == "." else i
            if _fold(identifier(tokens[source])) in projections:
                raise SQLiteDesignError("positional_dependency", ordinal)


def _check_recreation(
    original: SQLiteDesignDocument,
    recreated: SQLiteDesignDocument,
    changes: dict[int, str],
) -> None:
    # A key edit can add or remove automatic indexes (including a WITHOUT
    # ROWID primary index) and SQLite's one shared AUTOINCREMENT table.
    changed_tables = {
        original.objects[i].name for i in changes if original.objects[i].kind == "table"
    }
    old_tables = {_fold(o.name): o for o in original.objects if o.kind == "table"}
    new_tables = {_fold(o.name): o for o in recreated.objects if o.kind == "table"}

    def reordered(*, writable: bool) -> set[str]:
        previous = _column_orders(original, writable=writable)
        current = _column_orders(recreated, writable=writable)
        return {name for name in previous if previous[name] != current.get(name)}

    inserts = reordered(writable=True)
    projections = reordered(writable=False)

    def retained(document: SQLiteDesignDocument) -> Iterator[tuple[int, SQLiteObject]]:
        for i, item in enumerate(document.objects):
            if (
                changed_tables
                and (
                    item.table_name in changed_tables or item.name == "sqlite_sequence"
                )
                and _eligibility(i, item).role == "auxiliary"
            ):
                continue
            yield i, item

    for before, after in zip_longest(retained(original), retained(recreated)):
        if before is None or after is None:
            raise SQLiteDesignError("object_set_changed")
        ordinal, old = before
        _, new = after
        if (old.kind, old.name, old.table_name) != (new.kind, new.name, new.table_name):
            raise SQLiteDesignError("identity_mismatch", ordinal)
        if old.foreign_keys:
            # An implicit REFERENCES stores no parent columns. Even identical
            # child SQL can now point at a different ordered primary key.
            previous = _resolved_references(old, old_tables)
            current = _resolved_references(new, new_tables)
            if any(
                previous[key] is None or previous[key] != current[key]
                for key in previous.keys() & current.keys()
            ):
                raise SQLiteDesignError("unintended_change", ordinal)
        retained_index = old.kind == "index" and old.sql == new.sql
        if retained_index and old.table_name in changed_tables:
            # Even identical index records can carry stale column positions.
            if _index_evidence(old, old_tables, ordinal) != _index_evidence(
                new, new_tables, ordinal
            ):
                raise SQLiteDesignError("unintended_change", ordinal)
        elif (ordinal not in changes or retained_index) and old != new:
            raise SQLiteDesignError("unintended_change", ordinal)
        if new.kind in ("trigger", "view") and new.sql and (inserts or projections):
            _check_positions(new.sql, ordinal, inserts, projections)
        if ordinal not in changes:
            continue
        # Native SQL can retain trailing spaces before a terminator. Compare
        # the entire retained source before tolerating an optional delimiter.
        sql = changes[ordinal].lstrip(" \t\r\n\f")
        if (
            new.sql is None
            or not sql.startswith(new.sql)
            or sql[len(new.sql) :].strip(" \t\r\n\f") not in ("", ";")
        ):
            raise SQLiteDesignError("definition_mismatch", ordinal)


def edit_sqlite_document(
    document: SQLiteDesignDocument,
    edits: tuple[SQLiteEdit, ...],
    *,
    validate: SQLiteValidator,
) -> SQLiteDesignDocument:
    """Replace explicit definitions atomically. Only fresh evidence supplies details."""
    document = checked_sqlite_document(document)
    definitions = document.definitions()
    positions = {(obj.kind, obj.name): i for i, obj in enumerate(document.objects)}
    eligible = document.eligibility
    changes: dict[int, str] = {}
    for edit in edits:
        ordinal = positions.get((edit.kind, edit.name))
        if ordinal is None:
            raise SQLiteDesignError("unknown_object")
        if ordinal in changes:
            raise SQLiteDesignError("duplicate_edit", ordinal)
        if not eligible[ordinal].editable:
            raise SQLiteDesignError(
                eligible[ordinal].reason or "protected_object", ordinal
            )
        if not edit.sql.strip() or "\0" in edit.sql:
            raise SQLiteDesignError("invalid_definition", ordinal)
        changes[ordinal] = edit.sql
    proposed = tuple(
        item.model_copy(update={"sql": changes[item.ordinal]})
        if item.ordinal in changes
        else item
        for item in definitions
    )
    recreated = sqlite_document_from_catalog(validate(proposed))
    recreated.definitions()
    _check_recreation(document, recreated, changes)
    return recreated
