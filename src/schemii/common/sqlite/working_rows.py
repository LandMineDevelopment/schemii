"""Generated reads and single-record updates on a pinned main transaction."""

from __future__ import annotations

from contextlib import closing
from dataclasses import dataclass
import hashlib
import json
import re
from typing import TYPE_CHECKING

from .browse import _quote, _table, compile_browse, rowid_key
from .catalog import SQLiteCatalog, SQLiteObject, _fold
from .errors import WorkingError
from .policy import Row, Scalar, Scope, SnapshotReadError, _MAX_SQL, _MAX_VALUE, size
from .reader import ReadBudget, ReadResult, _execution, _MAX_BYTES

if TYPE_CHECKING:
    import sqlite3

_TOO_LARGE = "This record exceeds the 65,536-byte editing limit."
_NO_FIELDS = "This record has no editable text or integer fields."


@dataclass(frozen=True, repr=False)
class WorkingTable:
    name: str
    stable_key: bool
    key: str | None
    reason: str | None


@dataclass(frozen=True, repr=False)
class WorkingCatalog:
    fingerprint: str
    tables: tuple[WorkingTable, ...]
    namespace: str = "main"


@dataclass(frozen=True, repr=False)
class WorkingPage:
    table: WorkingTable
    result: ReadResult
    has_more: bool
    row_reasons: tuple[str | None, ...]
    truncated: tuple[tuple[int | None, ...], ...]


@dataclass(frozen=True, repr=False)
class WorkingField:
    name: str
    kind: str | None
    nullable: bool


@dataclass(frozen=True, repr=False)
class WorkingRow:
    result: ReadResult
    fields: tuple[WorkingField, ...]
    schema_fingerprint: str
    row_digest: str


def _describe(
    catalog: SQLiteCatalog, table: SQLiteObject, stable: bool
) -> WorkingTable:
    key = rowid_key(catalog, table)
    reason = None
    if not key:
        reason = "Editing requires a single INTEGER PRIMARY KEY that aliases the rowid."
    elif table.warnings:
        reason = "This table has an unresolved foreign key."
    else:
        for item in catalog.objects:
            if _fold(item.table_name) == _fold(table.name):
                if item.kind == "trigger":
                    reason = "Tables with triggers are read-only."
                if item.kind == "index" and item.warnings:
                    reason = "Tables with partial or expression indexes are read-only."
            for fk in item.foreign_keys or ():
                if (
                    _fold(fk.target_table) == _fold(table.name)
                    and fk.on_update not in ("RESTRICT", "NO ACTION")
                    and fk.target_columns
                    and any(_fold(name) != _fold(key) for name in fk.target_columns)
                ):
                    reason = "Updating this table could change other records."
    return WorkingTable(table.name, stable, key, reason)


def describe(catalog: SQLiteCatalog) -> WorkingCatalog:
    tables = []
    for item in catalog.objects:
        if item.kind != "table":
            continue
        try:
            plan = compile_browse(catalog, item.name)
        except SnapshotReadError:
            # Share the snapshot reader's proof of an ordinary, visible table.
            continue
        tables.append(_describe(catalog, item, plan.stable_key))
    return WorkingCatalog(catalog.fingerprint, tuple(tables))


def _fields(table: SQLiteObject, row: Row) -> tuple[WorkingField, ...]:
    fields = []
    for column, value in zip(table.columns or (), row, strict=True):
        kind = None
        if not column.primary_key_position and not column.hidden:
            if type(value) is str or (value is None and column.affinity == "TEXT"):
                kind = "text"
            elif type(value) is int or (value is None and column.affinity == "INTEGER"):
                kind = "integer"
        fields.append(
            WorkingField(
                column.name,
                kind,
                not column.not_null and not column.primary_key_position,
            )
        )
    return tuple(fields)


def browse(
    db: sqlite3.Connection,
    budget: ReadBudget,
    catalog: SQLiteCatalog,
    table: str,
    offset: int,
    limit: int,
) -> WorkingPage:
    if (
        type(limit) is not int
        or not 1 <= limit <= 100
        or type(offset) is not int
        or not 0 <= offset <= 2**31 - 1
    ):
        raise WorkingError("working_invalid")
    target = _table(catalog, table)
    plan = compile_browse(catalog, table)
    if offset and not plan.stable_key:
        raise WorkingError("working_invalid")
    info = _describe(catalog, target, plan.stable_key)
    reasons: list[str | None] = []
    truncated: list[tuple[int | None, ...]] = []
    # Bound the whole page, including a lookahead, even for wide rows.
    width = len(target.columns or ())
    chars = min(1024, (_MAX_BYTES - _MAX_VALUE) // (limit + 1) // width // 4)

    def preview(row: Row) -> Row:
        clipped: list[Scalar] = []
        lengths = []
        total = 0
        for value in row:
            length = len(value.encode()) if type(value) is str else size(value)
            total += length
            if type(value) is bytes:
                shown: Scalar = value[:32]
            elif type(value) is str:
                shown = value[:chars]
            else:
                shown = value
            clipped.append(shown)
            lengths.append(length if shown != value else None)
        reason = info.reason
        if total > _MAX_VALUE:
            reason = _TOO_LARGE
        elif not reason and not any(field.kind for field in _fields(target, row)):
            reason = _NO_FIELDS
        reasons.append(reason)
        truncated.append(tuple(lengths))
        return tuple(clipped)

    with _execution(
        db, Scope.PREVIEW, budget.cancel, budget.deadline, preview=preview
    ) as query:
        page = query(plan.sql, (limit + 1, offset))
    return WorkingPage(
        info,
        ReadResult(page.columns, page.rows[:limit]),
        len(page.rows) > limit,
        tuple(reasons[:limit]),
        tuple(truncated[:limit]),
    )


def _integer(value: str | None) -> int:
    if (
        type(value) is not str
        or not re.fullmatch(r"(?:0|-?[1-9][0-9]{0,18})", value)
        or not -(2**63) <= int(value) < 2**63
    ):
        raise WorkingError("working_invalid")
    return int(value)


def _digest(row: Row) -> str:
    if sum(map(size, row)) > _MAX_VALUE:
        raise WorkingError("working_limit")
    # JSON distinguishes integers, reals, text and null. Only a BLOB can be
    # represented by an object. Hash the complete bytes, never their preview.
    encoded = json.dumps(
        row, default=lambda blob: {"blob": blob.hex()}, ensure_ascii=False
    )
    return hashlib.sha256(encoded.encode()).hexdigest()


def read_row(
    db: sqlite3.Connection,
    budget: ReadBudget,
    catalog: SQLiteCatalog,
    table: str,
    key: str,
) -> WorkingRow:
    target = _table(catalog, table)
    info = _describe(catalog, target, True)
    if info.reason or not info.key:
        raise WorkingError("working_invalid")
    sql = f'SELECT * FROM "main".{_quote(table)} WHERE {_quote(info.key)} = ?'
    with _execution(db, Scope.READ, budget.cancel, budget.deadline) as query:
        result = query(sql, (_integer(key),))
    if len(result.rows) != 1:
        raise WorkingError("working_stale")
    row = result.rows[0]
    digest = _digest(row)
    return WorkingRow(result, _fields(target, row), catalog.fingerprint, digest)


def _patch_value(field: WorkingField, change: tuple[str, str | None]) -> Scalar:
    if not field.kind or type(change) is not tuple or len(change) != 2:
        raise WorkingError("working_invalid")
    kind, value = change
    if kind == "null" and value is None and field.nullable:
        return None
    if kind == field.kind and type(value) is str:
        return _integer(value) if kind == "integer" else value
    raise WorkingError("working_invalid")


def update_row(
    db: sqlite3.Connection,
    budget: ReadBudget,
    catalog: SQLiteCatalog,
    table: str,
    key: str,
    schema_fingerprint: str,
    row_digest: str,
    changes: dict[str, tuple[str, str | None]],
) -> WorkingRow:
    import sqlite3

    if schema_fingerprint != catalog.fingerprint:
        raise WorkingError("working_stale")
    current = read_row(db, budget, catalog, table, key)
    if current.row_digest != row_digest:
        raise WorkingError("working_stale")
    if (
        type(changes) is not dict
        or not changes
        or not changes.keys() <= set(current.result.columns)
    ):
        raise WorkingError("working_invalid")
    expected = list(current.result.rows[0])
    patch = {}
    for i, field in enumerate(current.fields):
        if field.name in changes:
            value = _patch_value(field, changes[field.name])
            if value == expected[i]:
                raise WorkingError("working_invalid")
            patch[field.name] = expected[i] = value
    expected_digest = _digest(tuple(expected))
    identity = rowid_key(catalog, _table(catalog, table))
    if not identity:
        raise WorkingError("working_invalid")
    assignments = ", ".join(f"{_quote(name)} = ?" for name in patch)
    sql = f'UPDATE OR ABORT "main".{_quote(table)} SET {assignments} WHERE {_quote(identity)} = ?'
    if len(sql.encode()) > _MAX_SQL:
        raise WorkingError("working_limit")
    db.execute("PRAGMA query_only=OFF")
    with _execution(
        db,
        Scope.UPDATE,
        budget.cancel,
        budget.deadline,
        update=(table, frozenset(patch)),
    ):
        before = db.total_changes
        try:
            with closing(db.execute(sql, (*patch.values(), _integer(key)))) as cursor:
                if cursor.rowcount != 1 or db.total_changes != before + 1:
                    raise WorkingError("working_rolled_back")
        except sqlite3.IntegrityError:
            raise WorkingError("working_invalid") from None
    db.execute("PRAGMA query_only=ON")
    saved = read_row(db, budget, catalog, table, key)
    if saved.row_digest != expected_digest:
        # SQLite affinity conversions must not silently change a submitted type.
        raise WorkingError("working_invalid")
    return saved
