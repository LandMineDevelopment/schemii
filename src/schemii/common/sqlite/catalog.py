"""Private, read-only main schema evidence. Never execute the stored SQL.

A fingerprint describes schema content, not authorization or file identity.
Compare identity separately and recheck the approved digest and grant on use.
None means unavailable or inapplicable, an empty tuple means inspected and empty.
"""

from __future__ import annotations

import hashlib
from itertools import groupby
import json
from typing import TYPE_CHECKING, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from schemii.common.backends import TargetIdentity
from schemii.common.backends.files import SnapshotReadError

from .policy import _MAX_SQL

if TYPE_CHECKING:
    from .reader import _Query


class _Native(BaseModel):
    model_config = ConfigDict(
        extra="forbid", frozen=True, strict=True, hide_input_in_errors=True
    )

    def __repr_args__(self):
        # Identifiers, defaults and source can all contain sensitive data.
        return ()


class _Fingerprinted(_Native):
    fingerprint: str = Field(default="", pattern="^[a-f0-9]{64}$")
    warnings: tuple[str, ...]

    @model_validator(mode="after")
    def _verify_content(self):
        data = self.model_dump(mode="json", exclude={"fingerprint", "identity"})
        raw = json.dumps(
            data, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        )
        digest = hashlib.sha256(raw.encode()).hexdigest()
        if self.fingerprint and self.fingerprint != digest:
            raise ValueError("SQLite catalog fingerprint mismatch")
        object.__setattr__(self, "fingerprint", digest)
        return self


Affinity = Literal["INTEGER", "TEXT", "BLOB", "REAL", "NUMERIC"]


class SQLiteColumn(_Native):
    cid: int
    name: str
    declared_type: str
    affinity: Affinity | None
    # These are native flags. A PK position does not prove NOT NULL.
    not_null: bool
    default_sql: str | None
    primary_key_position: int
    hidden: Literal[0, 1, 2, 3]

    @property
    def generated(self) -> str | None:
        return {2: "virtual", 3: "stored"}.get(self.hidden)


class SQLiteForeignKey(_Native):
    id: int
    source_columns: tuple[str, ...]
    target_table: str
    # None preserves REFERENCES parent with no explicit column list.
    target_columns: tuple[str, ...] | None
    on_update: str
    on_delete: str
    match: str


class SQLiteIndexTerm(_Native):
    seqno: int
    cid: int  # -2 expression, -1 rowid
    name: str | None
    descending: bool
    collation: str | None
    key: bool  # False for auxiliary storage columns.


class SQLiteIndex(_Native):
    seq: int
    unique: bool
    origin: Literal["c", "u", "pk"]
    partial: bool
    terms: tuple[SQLiteIndexTerm, ...]


class SQLiteObject(_Fingerprinted):
    """Identify by (kind, name) in main. Trigger names can overlap table names."""

    kind: Literal["table", "view", "index", "trigger"]
    name: str
    table_name: str
    sql: str | None
    protected: Literal[True] = True
    virtual: bool = False
    strict: bool | None = None
    without_rowid: bool | None = None
    columns: tuple[SQLiteColumn, ...] | None = None
    foreign_keys: tuple[SQLiteForeignKey, ...] | None = None
    indexes: tuple[str, ...] | None = None
    index: SQLiteIndex | None = None

    @property
    def primary_key(self) -> tuple[str, ...] | None:
        if self.kind != "table" or self.columns is None:
            return None
        return _primary_key(self.columns)


class SQLiteCatalog(_Fingerprinted):
    version: int = Field(strict=True, ge=1, le=1)
    identity: TargetIdentity
    namespace: Literal["main"] = "main"
    objects: tuple[SQLiteObject, ...]

    def referenced_columns(self, key: SQLiteForeignKey) -> tuple[str, ...] | None:
        """Resolve names for diagrams only. This does not prove referential integrity."""
        for item in self.objects:
            if item.kind == "table" and _fold(item.name) == _fold(key.target_table):
                return _resolve(key, item.columns)
        return None


# SQLite matches identifiers and affinity tokens case-insensitively in ASCII only.
_ASCII = str.maketrans("abcdefghijklmnopqrstuvwxyz", "ABCDEFGHIJKLMNOPQRSTUVWXYZ")


def _fold(value: str) -> str:
    return value.translate(_ASCII)


def _affinity(declared: str, strict: bool | None) -> Affinity | None:
    name = _fold(declared)
    if name == "ANY":
        if strict is None:
            return None
        if strict:
            return "BLOB"  # No coercion in a STRICT ANY column.
    if "INT" in name:
        return "INTEGER"
    if any(part in name for part in ("CHAR", "CLOB", "TEXT")):
        return "TEXT"
    if not name or "BLOB" in name:
        return "BLOB"
    if any(part in name for part in ("REAL", "FLOA", "DOUB")):
        return "REAL"
    return "NUMERIC"


def _primary_key(columns: tuple[SQLiteColumn, ...]) -> tuple[str, ...]:
    parts = sorted(
        (col.primary_key_position, col.name)
        for col in columns
        if col.primary_key_position
    )
    if any(position != i for i, (position, _) in enumerate(parts, 1)):
        raise SnapshotReadError("snapshot_invalid")
    return tuple(name for _, name in parts)


def _resolve(
    key: SQLiteForeignKey, columns: tuple[SQLiteColumn, ...] | None
) -> tuple[str, ...] | None:
    if not columns:
        return None
    if key.target_columns is None:
        primary = _primary_key(columns)
        return primary if len(primary) == len(key.source_columns) else None
    names = {_fold(col.name): col.name for col in columns}
    try:
        return tuple(names[_fold(name)] for name in key.target_columns)
    except KeyError:
        return None


_PRAGMAS = {
    "table_xinfo": ("cid", "name", "type", "notnull", "dflt_value", "pk", "hidden"),
    "foreign_key_list": (
        "id",
        "seq",
        "table",
        "from",
        "to",
        "on_update",
        "on_delete",
        "match",
    ),
    "index_list": ("seq", "name", "unique", "origin", "partial"),
    "index_xinfo": ("seqno", "cid", "name", "desc", "coll", "key"),
    "table_list": ("schema", "name", "type", "ncol", "wr", "strict"),
}


def _pragma(
    query: _Query, pragma: str, name: str | None = None
) -> tuple[tuple[Any, ...], ...]:
    expected = _PRAGMAS[pragma]
    sql = "PRAGMA main." + pragma
    if name is not None:
        # PRAGMA does not take bind parameters. A single quoted literal keeps
        # the entire exact name (including any dots) one argument.
        if "\0" in name:
            raise SnapshotReadError("snapshot_invalid")
        sql += "('" + name.replace("'", "''") + "')"
    if len(sql.encode()) > _MAX_SQL:
        raise SnapshotReadError("snapshot_limit")
    result = query(sql, ())
    # An unknown pragma can silently succeed with no result set.
    if result.columns != expected:
        raise SnapshotReadError("sqlite_unavailable")
    return result.rows


def _flag(value: int) -> bool:
    if type(value) is not int or value not in (0, 1):
        raise SnapshotReadError("snapshot_invalid")
    return bool(value)


def _columns(
    query: _Query, name: str, strict: bool | None, *, view: bool
) -> tuple[SQLiteColumn, ...] | None:
    import sqlite3

    try:
        rows = _pragma(query, "table_xinfo", name)
    except sqlite3.OperationalError as error:
        # SQLITE_ERROR also covers engine limits. Only known unresolved or
        # prohibited view dependencies can degrade to source-only coverage.
        message = str(error)
        if (
            view
            and getattr(error, "sqlite_errorcode", None)
            == getattr(sqlite3, "SQLITE_ERROR")
            and (
                message.startswith(
                    (
                        "ambiguous column name:",
                        "no such table:",
                        "no such column:",
                        "no such function:",
                        "unsafe use of ",
                    )
                )
                or (
                    message.startswith("cannot join using column ")
                    and message.endswith(" - column not present in both tables")
                )
                # SQLite names the cycle member even for a dependent view.
                or (
                    message.startswith("view ")
                    and message.endswith(" is circularly defined")
                )
            )
        ):
            return None
        raise
    if not rows or any(row[0] != i for i, row in enumerate(rows)):
        raise SnapshotReadError("snapshot_invalid")
    return tuple(
        SQLiteColumn(
            cid=cid,
            name=column,
            declared_type=declared,
            affinity=None if view else _affinity(declared, strict),
            not_null=_flag(required),
            default_sql=default,
            primary_key_position=pk,
            hidden=hidden,
        )
        for cid, column, declared, required, default, pk, hidden in rows
    )


def _foreign_keys(query: _Query, name: str) -> tuple[SQLiteForeignKey, ...]:
    rows = _pragma(query, "foreign_key_list", name)
    keys: list[SQLiteForeignKey] = []
    for key_id, group in groupby(rows, key=lambda row: row[0]):
        parts = list(group)
        _, _, target, _, first, update, delete, match = parts[0]
        if key_id != len(keys) or any(
            row[1] != seq
            or row[2] != target
            or (row[4] is None) != (first is None)
            or row[5:] != (update, delete, match)
            for seq, row in enumerate(parts)
        ):
            raise SnapshotReadError("snapshot_invalid")
        keys.append(
            SQLiteForeignKey(
                id=key_id,
                source_columns=tuple(row[3] for row in parts),
                target_table=target,
                target_columns=None
                if first is None
                else tuple(row[4] for row in parts),
                on_update=update,
                on_delete=delete,
                match=match,
            )
        )
    return tuple(keys)


def _indexes(query: _Query, table: str) -> dict[str, SQLiteIndex]:
    indexes: dict[str, SQLiteIndex] = {}
    for seq, name, unique, origin, partial in _pragma(query, "index_list", table):
        rows = _pragma(query, "index_xinfo", name)
        if (
            seq != len(indexes)
            or not rows
            or any(row[0] != i for i, row in enumerate(rows))
        ):
            raise SnapshotReadError("snapshot_invalid")
        indexes[name] = SQLiteIndex(
            seq=seq,
            unique=_flag(unique),
            origin=origin,
            partial=_flag(partial),
            terms=tuple(
                SQLiteIndexTerm(
                    seqno=position,
                    cid=cid,
                    name=column,
                    descending=_flag(desc),
                    collation=collation,
                    key=_flag(key),
                )
                for position, cid, column, desc, collation, key in rows
            ),
        )
    return indexes


def _index_object(
    name: str, table: str, sql: str | None, index: SQLiteIndex
) -> SQLiteObject:
    warnings = []
    if index.partial:
        warnings.append("partial_predicate_in_sql")
    if any(term.cid == -2 for term in index.terms):
        warnings.append("index_expression_in_sql")
    return SQLiteObject(
        kind="index",
        name=name,
        table_name=table,
        sql=sql,
        index=index,
        warnings=tuple(warnings),
    )


def _schema(query: _Query) -> tuple[tuple[Any, ...], ...]:
    import sqlite3

    if sqlite3.sqlite_version_info < (3, 37, 0):  # table_list and STRICT
        raise SnapshotReadError("sqlite_unavailable")
    # Use rootpage only to recognize virtual tables. Page allocation and
    # rowids are physical details, not part of the schema fingerprint.
    schema = query(
        "SELECT type, name, tbl_name, sql, rootpage FROM main.sqlite_schema ORDER BY rowid",
        (),
    )
    if schema.columns != ("type", "name", "tbl_name", "sql", "rootpage"):
        raise SnapshotReadError("sqlite_unavailable")
    rows: tuple[tuple[Any, ...], ...] = schema.rows
    for kind, name, table, sql, page in rows:
        if (
            kind not in ("table", "view", "index", "trigger")
            or not all(
                isinstance(value, str) and "\0" not in value for value in (name, table)
            )
            or (page is not None and type(page) is not int)
        ):
            raise SnapshotReadError("snapshot_invalid")
        if sql is None and kind == "index":
            continue
        if not isinstance(sql, str) or not sql or "\0" in sql:
            raise SnapshotReadError("snapshot_invalid")
        if kind == "table" and page and not sql.startswith("CREATE TABLE "):
            raise SnapshotReadError("snapshot_invalid")
    return rows


def _inspect(identity: TargetIdentity, query: _Query) -> SQLiteCatalog:
    rows = _schema(query)
    virtual = {name for kind, name, _, _, page in rows if kind == "table" and not page}
    shadow_prefixes = tuple(_fold(name) + "_" for name in virtual)
    # Even *filtered* table_list can connect every virtual module. Expanding
    # views can do the same indirectly. Keep their definitions opaque instead.
    flags: dict[str, tuple[int, bool, bool]] = {}
    if not virtual:
        for namespace, name, kind, count, wr, strict in _pragma(query, "table_list"):
            if namespace != "main" or kind not in ("table", "view"):
                raise SnapshotReadError("snapshot_invalid")
            flags[name] = (count, _flag(wr), _flag(strict))

    tables: dict[str, tuple[SQLiteColumn, ...]] = {}
    indexes: dict[str, dict[str, SQLiteIndex]] = {}
    for kind, name, _, _, _ in rows:
        if kind != "table" or name in virtual:
            continue
        if not virtual and name not in flags:
            raise SnapshotReadError("sqlite_unavailable")
        count, _, strict = flags.get(name, (None, None, None))
        columns = _columns(query, name, strict, view=False)
        if not columns or (count is not None and count != len(columns)):
            raise SnapshotReadError("snapshot_invalid")
        _primary_key(columns)
        tables[_fold(name)] = columns
        indexes[name] = _indexes(query, name)

    objects = []
    declared_indexes = set()
    for kind, name, table, sql, _ in rows:
        if kind == "index":
            index = indexes.get(table, {}).get(name)
            if index is None or (sql is None) != (index.origin != "c"):
                raise SnapshotReadError("snapshot_invalid")
            objects.append(_index_object(name, table, sql, index))
            declared_indexes.add(name)
            continue

        warnings = []
        is_virtual = kind == "table" and name in virtual
        columns = keys = index_names = wr = strict = None
        if kind == "trigger":
            warnings.append("trigger_dependencies_in_sql")
        elif kind == "view":
            warnings.append("view_dependencies_in_sql")
            columns = None if virtual else _columns(query, name, None, view=True)
            if columns is None:
                warnings.append("view_columns_unavailable")
        elif is_virtual:
            warnings.append("virtual_table_uninspected")
        else:
            columns = tables[_fold(name)]
            keys = _foreign_keys(query, name)
            _, wr, strict = flags.get(name, (None, None, None))
            index_names = tuple(indexes[name])
            if virtual:
                warnings.append("table_flags_unavailable")
                if _fold(name).startswith(shadow_prefixes):
                    warnings.append("possible_shadow_table")
            if _fold(name).startswith("SQLITE_"):
                warnings.append("internal_table")
            if any(column.generated for column in columns):
                warnings.append("generated_expression_in_sql")
            if any(
                _resolve(key, tables.get(_fold(key.target_table))) is None
                for key in keys
            ):
                warnings.append("unresolved_foreign_key")
        objects.append(
            SQLiteObject(
                kind=kind,
                name=name,
                table_name=table,
                sql=sql,
                virtual=is_virtual,
                columns=columns,
                strict=strict,
                without_rowid=wr,
                foreign_keys=keys,
                indexes=index_names,
                warnings=tuple(warnings),
            )
        )

    # WITHOUT ROWID primary indexes appear in index_list but have no separate
    # sqlite_schema row. Append only these native entries after schema order.
    for table, by_name in indexes.items():
        for name, index in by_name.items():
            if name in declared_indexes:
                continue
            if index.origin != "pk" or flags.get(table, (None, None, None))[1] is False:
                raise SnapshotReadError("snapshot_invalid")
            objects.append(_index_object(name, table, None, index))
    coverage = {warning for item in objects for warning in item.warnings}
    if tables:
        coverage.add("table_constraints_in_sql")
    return SQLiteCatalog(
        version=1,
        identity=identity,
        objects=tuple(objects),
        warnings=tuple(sorted(coverage)),
    )
