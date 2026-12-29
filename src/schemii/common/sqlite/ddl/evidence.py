"""Bounded, typed evidence for ordinary tables on a pinned SQLite transaction."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import closing
import hashlib
from sys import getsizeof
from typing import TYPE_CHECKING

from schemii.common.backends.budgets import ReadBudget
from schemii.common.backends.files import (
    MAX_BYTES,
    MAX_COLUMNS,
    MAX_ROWS,
    MAX_VALUE,
    RebuildBlocker,
    Row,
    WorkingError,
    size,
)

from ..browse import _quote
from ..catalog import SQLiteCatalog, SQLiteObject, _fold
from ..policy import _MAX_SQL, check_plan
from ..working_rows import _digest

if TYPE_CHECKING:
    import sqlite3


class DataDigest:
    """Start with the exact schema, including empty tables. Frame every row."""

    def __init__(self, fingerprint: str):
        self._hash = hashlib.sha256(b"sqlite-data-v1\0" + bytes.fromhex(fingerprint))

    def add(self, table: SQLiteObject, row: Row) -> None:
        name = table.name.encode()
        self._hash.update(len(name).to_bytes(4, "big"))
        self._hash.update(name)
        self._hash.update(bytes.fromhex(_digest(row)))

    def hexdigest(self) -> str:
        return self._hash.hexdigest()


def projection(table: SQLiteObject, *, rebuild: RebuildBlocker | None = None) -> str:
    """Prove that rowid and every declared column can be read back."""
    if (
        table.kind != "table"
        or table.virtual
        or table.without_rowid is not False
        or _fold(table.name).startswith(("SQLITE_", "PRAGMA_"))
        or not table.columns
        or len(table.columns) >= MAX_COLUMNS
        or any(c.hidden or _fold(c.name) == "_ROWID_" for c in table.columns)
    ):
        raise WorkingError("working_denied", rebuild=rebuild)
    columns = ", ".join(_quote(c.name) for c in table.columns)
    sql = f"SELECT _rowid_, {columns} FROM main.{_quote(table.name)} NOT INDEXED ORDER BY _rowid_"
    if len(sql.encode()) > _MAX_SQL:
        raise WorkingError("working_limit")
    return sql


def charge(row: Row) -> int:
    """Reserve enough room for either SQLite values or Python objects."""
    width = sum(map(size, row))
    if width > MAX_VALUE:
        raise WorkingError("working_limit")
    return max(width, getsizeof(row) + sum(map(getsizeof, row)) + 16)


def rows(
    db: sqlite3.Connection,
    catalog: SQLiteCatalog,
    budget: ReadBudget,
    *,
    rebuild: RebuildBlocker | None = None,
) -> Iterator[tuple[SQLiteObject, Row]]:
    """Yield (_rowid_, *declared_columns) under the caller's native guards.

    No sorting scratch, views, generated expressions or shadowed rowids.
    Callers must consume the complete stream before trusting the digest.
    """
    remaining, count = MAX_BYTES, MAX_ROWS
    for table in sorted(catalog.objects, key=lambda item: item.name):
        if table.kind == "index":
            continue
        budget.check()
        sql = projection(table, rebuild=rebuild)
        check_plan(db, sql, ())
        with closing(db.execute(sql)) as cursor:
            for row in cursor:
                budget.check()
                count -= 1
                remaining -= charge(row)
                if count < 0 or remaining < 0:
                    raise WorkingError("working_limit")
                if len(row) != 1 + len(table.columns or ()) or type(row[0]) is not int:
                    raise WorkingError("working_denied", rebuild=rebuild)
                yield table, row
    budget.check()
