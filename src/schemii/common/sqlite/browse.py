"""Compile a single, bounded read from a trusted saved main catalog.

The caller binds the catalog to the grant and generation and passes the plan
to SnapshotReader.read. Page offsets apply only to the returned ReadResult.
A full BROWSE_LIMIT rows means more may exist, even for an ordered scan.
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from .catalog import SQLiteCatalog, SQLiteColumn, SQLiteIndex, SQLiteObject, _fold
from .policy import SnapshotReadError, _MAX_SQL, validate_read

if TYPE_CHECKING:
    from .reader import ReadResult

BROWSE_LIMIT = 1000


@dataclass(frozen=True, slots=True)
class BrowsePlan:
    sql: str = field(repr=False)
    stable_key: bool
    parameters: tuple[int, int] = field(
        default=(BROWSE_LIMIT, 0), init=False, repr=False
    )

    def possibly_incomplete(self, result: ReadResult) -> bool:
        """The reader cannot fetch a lookahead beyond its own hard ceiling."""
        return len(result.rows) >= self.parameters[0]


def _quote(name: str) -> str:
    if "\0" in name:
        raise SnapshotReadError("snapshot_denied")
    return '"' + name.replace('"', '""') + '"'


def _table(catalog: SQLiteCatalog, name: str) -> SQLiteObject:
    if (
        type(catalog) is not SQLiteCatalog
        or catalog.namespace != "main"
        or catalog.identity.resource.backend != "sqlite"
        or type(name) is not str
        or not name
        or name.lower().startswith(("sqlite_", "pragma_"))
    ):
        raise SnapshotReadError("snapshot_denied")
    matches = [
        obj
        for obj in catalog.objects
        if obj.kind in ("table", "view") and obj.name == name
    ]
    if len(matches) != 1:
        raise SnapshotReadError("snapshot_denied")
    table = matches[0]
    if (
        table.kind != "table"
        or table.table_name != name
        or table.virtual
        or table.without_rowid is None
        or table.strict is None
        or table.indexes is None
        or not table.columns
        or any(column.hidden != 0 for column in table.columns)
        or set(table.warnings) - {"unresolved_foreign_key"}
    ):
        raise SnapshotReadError("snapshot_denied")
    return table


def _index_order(index: SQLiteIndex, columns: tuple[SQLiteColumn, ...]) -> str:
    # SQLite permits repeated NULLs in unique indexes, including many PKs.
    # An expression, partial predicate or unknown collation is not key proof.
    if not index.unique or index.partial:
        return ""
    terms = []
    for term in index.terms:
        if not term.key:
            continue
        if (
            not 0 <= term.cid < len(columns)
            or columns[term.cid].name != term.name
            or not columns[term.cid].not_null
            or term.name is None
            or not term.collation
            or _fold(term.collation) not in ("BINARY", "NOCASE", "RTRIM")
        ):
            return ""
        direction = "DESC" if term.descending else "ASC"
        terms.append(
            f"{_quote(term.name)} COLLATE {_quote(term.collation)} {direction}"
        )
    return ", ".join(terms)


def _indexes(catalog: SQLiteCatalog, table: SQLiteObject) -> tuple[SQLiteIndex, ...]:
    by_name = {
        obj.name: obj.index
        for obj in catalog.objects
        if obj.kind == "index"
        and obj.table_name == table.name
        and obj.index is not None
    }
    names = table.indexes or ()
    if len(by_name) != len(names) or any(
        name not in by_name or by_name[name].seq != seq
        for seq, name in enumerate(names)
    ):
        raise SnapshotReadError("snapshot_denied")
    return tuple(by_name.values())


def rowid_key(catalog: SQLiteCatalog, table: SQLiteObject) -> str | None:
    indexes = _indexes(catalog, table)
    columns = table.columns or ()
    # An INTEGER PRIMARY KEY that aliases rowid has no PK index. In particular,
    # inline INTEGER PRIMARY KEY DESC *does* have one and can admit NULLs.
    if (
        not table.without_rowid
        and len(table.primary_key or ()) == 1
        and not any(index.origin == "pk" for index in indexes)
    ):
        for column in columns:
            if (
                column.primary_key_position == 1
                and _fold(column.declared_type) == "INTEGER"
            ):
                return column.name
    return None


def _orders(catalog: SQLiteCatalog, table: SQLiteObject) -> Iterator[str]:
    key = rowid_key(catalog, table)
    if key is not None:
        yield _quote(key) + " ASC"
    indexes = _indexes(catalog, table)
    columns = table.columns or ()
    for index in sorted(indexes, key=lambda item: (item.origin != "pk", item.seq)):
        order = _index_order(index, columns)
        if order:
            yield order


def compile_browse(catalog: SQLiteCatalog, table: str) -> BrowsePlan:
    """Never accept SQL fragments, sort expressions or client-supplied offsets."""
    target = _table(catalog, table)
    select = f'SELECT * FROM "main".{_quote(target.name)}'
    window = " LIMIT ? OFFSET ?"
    for order in _orders(catalog, target):
        ordered = f"{select} ORDER BY {order}{window}"
        if len(ordered.encode()) <= _MAX_SQL:
            plan = BrowsePlan(ordered, stable_key=True)
            break
    else:
        plan = BrowsePlan(select + window, stable_key=False)
    validate_read(plan.sql, plan.parameters)
    return plan
