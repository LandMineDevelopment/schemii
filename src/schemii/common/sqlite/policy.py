"""Execution policy for one trusted, registry-pinned SQLite transaction."""

from __future__ import annotations

from contextlib import closing
from enum import Enum, auto
import os
import re
from typing import TYPE_CHECKING, cast

from schemii.common.backends.files import (
    MAX_COLUMNS,
    MAX_VALUE,
    Row,
    SnapshotReadError,
    size,
)

from .analytics import FUNCTIONS, install_functions

if TYPE_CHECKING:
    import sqlite3


class Scope(Enum):
    PROBE = auto()
    INSPECT = auto()
    READ = auto()
    GENERATED = auto()
    PREVIEW = auto()
    UPDATE = auto()
    INSERT = auto()


_MAX_SQL = 8192
_MAX_BINDS = 64
PLAN_PREFIX = "EXPLAIN QUERY PLAN "
_LIMITS = {
    "SQL_LENGTH": _MAX_SQL + len(PLAN_PREFIX),
    "LENGTH": MAX_VALUE,
    "COLUMN": MAX_COLUMNS,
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
    Scope.INSPECT: set(),
    Scope.PREVIEW: set(),
    Scope.UPDATE: set(),
    Scope.INSERT: set(),
    Scope.GENERATED: FUNCTIONS,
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


def validate_read(
    sql: str, parameters: tuple[object, ...], *, generated: bool = False
) -> Row:
    if type(sql) is not str or type(parameters) is not tuple:
        raise SnapshotReadError("snapshot_denied")
    if len(parameters) > _MAX_BINDS:
        raise SnapshotReadError("snapshot_limit")
    # Preserve booleans on the immutable Statement. Only the native bind
    # boundary maps them to SQLite's INTEGER storage class.
    if generated and any(type(value) is bool for value in parameters):
        parameters = tuple(
            int(value) if type(value) is bool else value for value in parameters
        )
    try:
        if len(sql) > _MAX_SQL or size(sql) > _MAX_SQL:
            raise SnapshotReadError("snapshot_limit")
        if sum(map(size, parameters)) > MAX_VALUE:
            raise SnapshotReadError("snapshot_limit")
    except UnicodeError:
        raise SnapshotReadError("snapshot_denied") from None
    # SQLite's single-statement execute rejects trailing statements. Restrict
    # the entry point too, including EXPLAIN and commands with no authorizer event.
    entry = r"\s*(?:select|with)\b" if generated else r"\s*select\b"
    if "\0" in sql or not re.match(entry, sql, re.ASCII | re.IGNORECASE):
        raise SnapshotReadError("snapshot_denied")
    if ";" in sql:
        import sqlite3

        # SQLite recognizes quoted semicolons and comments. A completed
        # statement may be followed only by whitespace or another comment.
        for end in (m.end() for m in re.finditer(";", sql)):
            if sqlite3.complete_statement(sql[:end]):
                tail = re.sub(r"--[^\n]*|/\*.*?(?:\*/|\Z)", "", sql[end:], flags=re.S)
                if tail.strip():
                    raise SnapshotReadError("snapshot_denied")
                break
    # size() admits only literal SQLite storage classes, never adaptation hooks.
    return cast(Row, parameters)


def _bounded_scratch(connection: sqlite3.Connection) -> bool:
    """Match the launcher preflight. A memory-only SQLite build ignores FILE."""
    if os.environ.get("SQLITE_TMPDIR") != "/tmp":
        return False
    try:
        scratch = os.statvfs("/tmp")
        if (
            (os.geteuid(), os.getegid()) != (10001, 10001)
            or not os.access("/tmp", os.W_OK | os.X_OK)
            or not 0 < scratch.f_blocks * scratch.f_frsize <= 16 * 1024**2
        ):
            return False
    except OSError:
        return False
    with closing(connection.execute("PRAGMA compile_options")) as options:
        return any(
            option in {"TEMP_STORE=0", "TEMP_STORE=1", "TEMP_STORE=2"}
            for (option,) in options
        )


def install(
    connection: sqlite3.Connection,
    scope: Scope,
    update: tuple[str, frozenset[str]] | None = None,
    *,
    allowed_columns: frozenset[tuple[str, str]] | None = None,
    insert: str | None = None,
) -> bool:
    """The opener has already disabled extensions and untrusted schema."""
    import sqlite3

    if not connection.in_transaction or connection.isolation_level is not None:
        raise SnapshotReadError("sqlite_unavailable")
    if scope is Scope.GENERATED:
        if allowed_columns is None:
            raise SnapshotReadError("snapshot_denied")
        # Missing quoted identifiers must never silently become string literals.
        # SQLite attributes CTE reads to a source, just like views and
        # triggers. Disable both schema programs before admitting CTEs.
        for flag in ("DQS_DML", "ENABLE_VIEW", "ENABLE_TRIGGER"):
            option = getattr(sqlite3, "SQLITE_DBCONFIG_" + flag, None)
            if option is None:
                raise SnapshotReadError("sqlite_unavailable")
            getattr(connection, "setconfig")(option, False)
            if getattr(connection, "getconfig")(option):
                raise SnapshotReadError("sqlite_unavailable")
        install_functions(connection)
    # Python 3.10 hosts can run PostgreSQL without these SQLite controls.
    set_limit = getattr(connection, "setlimit")
    get_limit = getattr(connection, "getlimit")
    for name, ceiling in _LIMITS.items():
        if name == "LENGTH" and scope is Scope.PREVIEW:
            # SQLite must decode a cell before we can truncate it for display.
            # Permit up to the working seed ceiling, never for edit or hashing.
            ceiling = 64 * 1024 * 1024
        if name == "LENGTH" and scope in (Scope.UPDATE, Scope.INSERT):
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
    scratch = scope is Scope.GENERATED and _bounded_scratch(connection)
    if scratch:
        connection.execute("PRAGMA temp.cache_size=-512")
        if connection.execute("PRAGMA temp.cache_size").fetchone() != (-512,):
            raise SnapshotReadError("sqlite_unavailable")
    for pragma, expected in (
        ("query_only", int(scope not in (Scope.UPDATE, Scope.INSERT))),
        ("trusted_schema", 0),
        ("busy_timeout", 0),
        ("main.cache_size", -512),
        ("temp_store", 1),
        ("automatic_index", 0),
    ):
        if connection.execute(f"PRAGMA {pragma}").fetchone() != (expected,):
            raise SnapshotReadError("sqlite_unavailable")

    tables = {name for name, _ in allowed_columns or ()}

    def authorize(
        action: int,
        name: str | None,
        detail: str | None,
        database: str | None,
        source: str | None,
    ) -> int:
        if source is not None and scope is not Scope.GENERATED:
            return sqlite3.SQLITE_DENY
        if scope is Scope.INSERT and database == "main":
            if action == sqlite3.SQLITE_INSERT and insert and name == insert:
                return sqlite3.SQLITE_OK
            if (
                action == sqlite3.SQLITE_PRAGMA
                and name == "foreign_key_check"
                and detail is None
            ):
                return sqlite3.SQLITE_OK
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
            # COUNT(*) may report no database and an empty column name.
            if allowed_columns is not None:
                if (database == "main" and (name, detail) in allowed_columns) or (
                    database in ("main", None) and detail == "" and name in tables
                ):
                    return sqlite3.SQLITE_OK
                return sqlite3.SQLITE_DENY
            if (
                scope in (Scope.READ, Scope.PREVIEW, Scope.UPDATE, Scope.INSERT)
                and (database == "main" or (database is None and detail == ""))
                and not name.lower().startswith(("sqlite_", "pragma_"))
            ):
                return sqlite3.SQLITE_OK
        return sqlite3.SQLITE_DENY

    connection.set_authorizer(authorize)
    return scratch


def check_plan(
    connection: sqlite3.Connection, sql: str, parameters: Row, *, scratch: bool = False
) -> None:
    # A sorter or transient index may be built before the first bounded fetch.
    # Only compiler-issued operations on the bounded mount may use them.
    # Virtual tables can access resources beyond ordinary pages.
    # Inspect under the same authorizer, bindings and pinned schema as execution.
    with closing(connection.execute("EXPLAIN " + sql, parameters)) as plan:
        for instruction in plan:
            opcode = instruction[1]
            if opcode in ("VOpen", "OpenAutoindex", "RowSetAdd", "RowSetTest") or (
                not scratch and opcode in ("OpenEphemeral", "SorterOpen")
            ):
                raise SnapshotReadError("snapshot_denied")
