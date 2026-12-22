"""Execution policy for one trusted, registry-pinned SQLite transaction."""

from __future__ import annotations

from contextlib import closing
from enum import Enum, auto
import re
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import sqlite3


class SnapshotReadError(RuntimeError):
    """Only fixed diagnostics cross the worker boundary."""

    _MESSAGES = {
        "sqlite_unavailable": "SQLite read controls are unavailable.",
        "snapshot_unavailable": "The snapshot is unavailable.",
        "snapshot_invalid": "The snapshot could not be read.",
        "snapshot_stale": "The snapshot binding changed. Reload the connection.",
        "snapshot_denied": "This read is not allowed.",
        "snapshot_busy": "The snapshot is busy. Try again later.",
        "snapshot_limit": "The snapshot read exceeded a limit.",
        "snapshot_cancelled": "The snapshot read was cancelled.",
        "snapshot_timeout": "The snapshot read timed out.",
    }

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(self._MESSAGES[code])


class Scope(Enum):
    PROBE = auto()
    CATALOG = auto()
    INSPECT = auto()
    READ = auto()
    PREVIEW = auto()
    UPDATE = auto()


Scalar = str | bytes | float | int | None
Row = tuple[Scalar, ...]
_MAX_SQL = 8192
_MAX_VALUE = 64 * 1024
_MAX_BINDS = 64
_LIMITS = {
    "SQL_LENGTH": _MAX_SQL + len("EXPLAIN "),
    "LENGTH": _MAX_VALUE,
    "COLUMN": 64,
    "EXPR_DEPTH": 32,
    "COMPOUND_SELECT": 4,
    "VDBE_OP": 2048,
    "FUNCTION_ARG": 16,
    "VARIABLE_NUMBER": _MAX_BINDS,
    "LIKE_PATTERN_LENGTH": 256,
    "ATTACHED": 0,
    "TRIGGER_DEPTH": 0,
    "WORKER_THREADS": 0,
}
_FUNCTIONS = {
    Scope.PROBE: {"sqlite_version"},
    Scope.CATALOG: {"glob"},
    Scope.INSPECT: set(),
    Scope.PREVIEW: set(),
    Scope.UPDATE: set(),
    Scope.READ: {
        "abs",
        "avg",
        "coalesce",
        "count",
        "ifnull",
        "length",
        "like",
        "lower",
        "max",
        "min",
        "nullif",
        "round",
        "substr",
        "sum",
        "total",
        "typeof",
        "upper",
    },
}


def size(value: Scalar) -> int:
    if type(value) is str:
        if len(value) > _MAX_VALUE:
            raise SnapshotReadError("snapshot_limit")
        return len(value.encode("utf-8"))
    if type(value) is bytes:
        return len(value)
    if value is None or type(value) in (int, float):
        return 8
    # Never invoke adaptation hooks supplied by a caller.
    raise SnapshotReadError("snapshot_denied")


def validate_read(sql: str, parameters: Row) -> None:
    if type(sql) is not str or type(parameters) is not tuple:
        raise SnapshotReadError("snapshot_denied")
    if len(sql) > _MAX_SQL or len(sql.encode("utf-8")) > _MAX_SQL:
        raise SnapshotReadError("snapshot_limit")
    # SQLite's single-statement execute rejects trailing statements. Restrict
    # the entry point too, including EXPLAIN and commands with no authorizer event.
    if "\0" in sql or not re.match(r"\s*select\b", sql, re.ASCII | re.IGNORECASE):
        raise SnapshotReadError("snapshot_denied")
    if len(parameters) > _MAX_BINDS or sum(map(size, parameters)) > _MAX_VALUE:
        raise SnapshotReadError("snapshot_limit")


def install(
    connection: sqlite3.Connection,
    scope: Scope,
    update: tuple[str, frozenset[str]] | None = None,
) -> None:
    """The opener has already disabled extensions and untrusted schema."""
    import sqlite3

    if not connection.in_transaction or connection.isolation_level is not None:
        raise SnapshotReadError("sqlite_unavailable")
    # Python 3.10 hosts can run PostgreSQL without these SQLite controls.
    set_limit = getattr(connection, "setlimit")
    get_limit = getattr(connection, "getlimit")
    for name, ceiling in _LIMITS.items():
        if name == "LENGTH" and scope is Scope.PREVIEW:
            # SQLite must decode a cell before we can truncate it for display.
            # Permit up to the working seed ceiling, never for edit or hashing.
            ceiling = 64 * 1024 * 1024
        if name == "LENGTH" and scope is Scope.UPDATE:
            # A record also stores a header and one serial type per field.
            ceiling += 1024
        category = getattr(sqlite3, "SQLITE_LIMIT_" + name)
        set_limit(category, ceiling)
        actual = get_limit(category)
        if not 0 <= actual <= ceiling or (ceiling and not actual):
            raise SnapshotReadError("sqlite_unavailable")

    # No per-process heap or scratch settings. Keep page caches small and use
    # only the launcher's bounded scratch mount for any engine spill.
    connection.execute("PRAGMA main.cache_size=-512")
    connection.execute("PRAGMA temp_store=FILE")
    connection.execute("PRAGMA automatic_index=OFF")
    for pragma, expected in (
        ("query_only", int(scope is not Scope.UPDATE)),
        ("trusted_schema", 0),
        ("busy_timeout", 0),
        ("main.cache_size", -512),
        ("temp_store", 1),
        ("automatic_index", 0),
    ):
        if connection.execute(f"PRAGMA {pragma}").fetchone() != (expected,):
            raise SnapshotReadError("sqlite_unavailable")

    def authorize(
        action: int,
        name: str | None,
        detail: str | None,
        database: str | None,
        source: str | None,
    ) -> int:
        if source is not None:  # No execution through schema-defined programs.
            return sqlite3.SQLITE_DENY
        if scope is Scope.UPDATE and action == sqlite3.SQLITE_UPDATE:
            if (
                database == "main"
                and update is not None
                and name == update[0]
                and detail in update[1]
            ):
                return sqlite3.SQLITE_OK
            return sqlite3.SQLITE_DENY
        if action == sqlite3.SQLITE_SELECT:
            return sqlite3.SQLITE_OK
        if action == sqlite3.SQLITE_FUNCTION and detail in _FUNCTIONS[scope]:
            return sqlite3.SQLITE_OK
        if scope is Scope.INSPECT and database == "main":
            if (
                action == sqlite3.SQLITE_READ
                and name == "sqlite_master"
                and detail in ("type", "name", "tbl_name", "sql", "rootpage", "ROWID")
            ):
                return sqlite3.SQLITE_OK
            if action == sqlite3.SQLITE_PRAGMA and (
                (name == "table_list" and detail is None)
                or (
                    name
                    in ("table_xinfo", "foreign_key_list", "index_list", "index_xinfo")
                    and detail is not None
                )
            ):
                return sqlite3.SQLITE_OK
        if action == sqlite3.SQLITE_READ and name:
            if (
                scope is Scope.CATALOG
                and database == "main"
                and name == "sqlite_master"
                and detail in ("type", "name")
            ):
                return sqlite3.SQLITE_OK
            # COUNT(*) may report no database and an empty column name.
            if (
                scope in (Scope.READ, Scope.PREVIEW, Scope.UPDATE)
                and (database == "main" or (database is None and detail == ""))
                and not name.lower().startswith(("sqlite_", "pragma_"))
            ):
                return sqlite3.SQLITE_OK
        return sqlite3.SQLITE_DENY

    connection.set_authorizer(authorize)


def check_plan(connection: sqlite3.Connection, sql: str, parameters: Row) -> None:
    # Restrict this primitive to streaming scans. SQLite can otherwise build an
    # entire sorter, transient index or materialized subquery before the first
    # bounded fetch. Virtual tables can access resources beyond ordinary pages.
    # Inspect under the same authorizer, bindings and pinned schema as execution.
    with closing(connection.execute("EXPLAIN " + sql, parameters)) as plan:
        for instruction in plan:
            if instruction[1] in (
                "VOpen",
                "OpenEphemeral",
                "OpenAutoindex",
                "SorterOpen",
                "RowSetAdd",
                "RowSetTest",
            ):
                raise SnapshotReadError("snapshot_denied")
