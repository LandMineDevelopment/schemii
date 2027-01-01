"""Private, single-use SQLite engine for desired-schema validation."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import closing, contextmanager, nullcontext
from time import monotonic
from typing import TYPE_CHECKING

from schemii.common.backends import TargetIdentity, TargetResource
from schemii.common.backends.budgets import ReadBudget
from schemii.common.backends.design import DefinitionError
from schemii.common.backends.files import MAX_BYTES, MAX_ROWS, MAX_STEPS, Row, size

from .. import policy
from ..catalog import SQLiteCatalog, _inspect
from ..reader import ReadResult, admit

from .definitions import SQLiteDefinition

if TYPE_CHECKING:
    import sqlite3


# No saved profile, generation, or grant can be inferred from scratch evidence.
_IDENTITY = TargetIdentity(TargetResource("sqlite", (":memory:",)), None, "", 0, "")
_FUNCTIONS = policy._FUNCTIONS[policy.Scope.READ] | {
    "current_date",
    "current_time",
    "current_timestamp",
    "date",
    "datetime",
    "glob",
    "hex",
    "instr",
    "julianday",
    "ltrim",
    "replace",
    "rtrim",
    "strftime",
    "substring",
    "time",
    "trim",
    "unixepoch",
}
# The snapshot policy disables triggers. Here SQLite must compile (never run)
# their programs during EXPLAIN. No parameters or attached databases are needed.
_LIMITS = {**policy._LIMITS, "TRIGGER_DEPTH": 8, "VARIABLE_NUMBER": 0}


def _configure(db: sqlite3.Connection, *, file_temp: bool) -> frozenset[str]:
    import sqlite3

    for name, limit in _LIMITS.items():
        category = getattr(sqlite3, "SQLITE_LIMIT_" + name)
        getattr(db, "setlimit")(category, limit)
        if getattr(db, "getlimit")(category) != limit:
            raise DefinitionError("sqlite_unavailable")

    # Double-quoted missing columns must fail resolution, even inside views.
    for name, enabled in (
        ("DEFENSIVE", True),
        ("ENABLE_LOAD_EXTENSION", False),
        ("DQS_DDL", False),
        ("DQS_DML", False),
        ("ENABLE_TRIGGER", True),
        ("ENABLE_VIEW", True),
    ):
        setting = getattr(sqlite3, "SQLITE_DBCONFIG_" + name)
        getattr(db, "setconfig")(setting, enabled)
        if getattr(db, "getconfig")(setting) != enabled:
            raise DefinitionError("sqlite_unavailable")

    # TEMP_STORE=0 can force file-backed scratch despite the PRAGMA value.
    file_only = db.execute("SELECT sqlite_compileoption_used('TEMP_STORE=0')")
    if file_only.fetchone() != (0,):
        raise DefinitionError("sqlite_unavailable")
    for pragma, value in (
        ("trusted_schema", 0),
        ("foreign_keys", 1),
        ("temp_store", 1 if file_temp else 2),
        ("automatic_index", 0),
        ("main.page_size", 4096),
        ("main.max_page_count", 2048),
    ):
        db.execute(f"PRAGMA {pragma}={value}")
        if db.execute(f"PRAGMA {pragma}").fetchone() != (value,):
            raise DefinitionError("sqlite_unavailable")
    with closing(db.execute("PRAGMA module_list")) as modules:
        if not modules.description or modules.description[0][0] != "name":
            raise DefinitionError("sqlite_unavailable")
        # Some SQLite builds register the JSON table functions on demand.
        return frozenset(row[0].lower() for row in modules) | {
            "json_each",
            "json_tree",
            "jsonb_each",
            "jsonb_tree",
        }


class _Scratch:
    def __init__(self, db: sqlite3.Connection, budget: ReadBudget, *, file_temp: bool):
        self._db = db
        self._budget = budget
        self._steps = 0
        self._bytes = MAX_BYTES
        self._rows = MAX_ROWS
        self._creating: SQLiteDefinition | None = None
        self._explaining = False
        self._relations: set[str] = set()
        self.ordinal: int | None = None
        self._created = False
        self._reason = "sqlite_unavailable"
        self.modules = _configure(db, file_temp=file_temp)
        db.set_progress_handler(self._progress, 1)
        db.set_authorizer(self._authorize)

    def verify_controls(self) -> None:
        import sqlite3

        # Fail closed before submitting any supplied definition, including
        # when a runtime exposes the hooks but silently does nothing.
        try:
            self._db.execute("PRAGMA user_version")
        except sqlite3.Error as error:
            if getattr(error, "sqlite_errorcode", None) != getattr(
                sqlite3, "SQLITE_AUTH"
            ):
                raise DefinitionError("sqlite_unavailable") from None
        else:
            raise DefinitionError("sqlite_unavailable")
        self._db.execute("SELECT 1")
        if not self._steps:
            raise DefinitionError("sqlite_unavailable")

    def _progress(self) -> int:
        self._steps += 1
        return int(
            self._steps >= MAX_STEPS
            or self._budget.cancel.cancelled
            or monotonic() >= self._budget.deadline
        )

    def check(self) -> None:
        self._budget.check()
        if self._steps >= MAX_STEPS:
            raise DefinitionError("snapshot_limit", self.ordinal)

    def _authorize(
        self,
        action: int,
        name: str | None,
        detail: str | None,
        schema: str | None,
        source: str | None,
    ) -> int:
        import sqlite3

        if self._allowed(action, name, detail, schema, source):
            return sqlite3.SQLITE_OK
        if self._reason != "definition_identity":
            self._reason = "unsupported_definition"
        return sqlite3.SQLITE_DENY

    def _allowed(
        self,
        action: int,
        name: str | None,
        detail: str | None,
        schema: str | None,
        source: str | None,
    ) -> bool:
        import sqlite3

        item = self._creating
        if action == sqlite3.SQLITE_FUNCTION:
            return bool(detail and detail.isascii() and detail.lower() in _FUNCTIONS)
        if item is not None:
            # No SELECT (including CREATE TABLE AS), DML, TEMP or virtual
            # objects. Only SQLite itself can maintain these catalog entries.
            if schema != "main" or source is not None:
                return False
            if name == "sqlite_master":
                return action in (sqlite3.SQLITE_INSERT, sqlite3.SQLITE_UPDATE) or (
                    action == sqlite3.SQLITE_READ and detail == "ROWID"
                )
            if item.kind == "table" and self._created:
                if action == sqlite3.SQLITE_CREATE_TABLE and name == "sqlite_sequence":
                    return True
                if action == sqlite3.SQLITE_CREATE_INDEX and detail == item.name:
                    return bool(name and name.startswith("sqlite_autoindex_"))
            if action == sqlite3.SQLITE_READ:
                return name == item.table_name
            if action == sqlite3.SQLITE_REINDEX:
                return item.kind == "index" and name == item.name
            if action != getattr(sqlite3, "SQLITE_CREATE_" + item.kind.upper()):
                return False
            # An index or trigger may belong to a table named "". Only
            # tables and views have no separate owner in this callback.
            owner = name if detail is None else detail
            if self._created or name != item.name or owner != item.table_name:
                self._reason = "definition_identity"
                return False
            self._created = True
            return True

        if self._explaining:
            # Only compiler-generated EXPLAIN statements reach this branch.
            # query_only is already set. Programs may reference ordinary
            # declared relations, never internal or table-valued modules.
            if action == sqlite3.SQLITE_SELECT:
                return True
            if name not in self._relations:
                return False
            if action == sqlite3.SQLITE_READ:
                return schema == "main" or (schema is None and detail == "")
            return schema == "main" and action in (
                sqlite3.SQLITE_INSERT,
                sqlite3.SQLITE_UPDATE,
                sqlite3.SQLITE_DELETE,
            )

        if source is not None:
            return False
        if action == sqlite3.SQLITE_SELECT:
            return True
        if action == sqlite3.SQLITE_READ:
            return schema == "main" and name == "sqlite_master"
        if action != sqlite3.SQLITE_PRAGMA:
            return False
        if name == "query_only":
            return detail in ("ON", None)
        return schema == "main" and name in (
            "table_list",
            "table_xinfo",
            "index_list",
            "index_xinfo",
            "foreign_key_list",
            "foreign_key_check",
        )

    def create(self, item: SQLiteDefinition) -> None:
        self.check()
        self._reason = "invalid_definition"
        self._creating = item
        self.ordinal = item.ordinal
        self._created = False
        # execute() enforces a single native statement, including the entire
        # trigger body. Never split on semicolons or use executescript().
        with closing(self._db.execute(item.sql)) as cursor:
            if cursor.description or not self._created:
                raise DefinitionError("invalid_definition", item.ordinal)
        if item.kind in ("table", "view"):
            self._relations.add(item.name)
        self._creating = None
        self.check()

    def _query(self, sql: str, parameters: Row) -> ReadResult:
        self.check()
        with closing(self._db.execute(sql, parameters)) as cursor:
            if cursor.description is None:
                raise DefinitionError("sqlite_unavailable")
            columns = tuple(column[0] for column in cursor.description)
            self._bytes -= sum(map(size, columns))
            if self._bytes < 0:
                raise DefinitionError("snapshot_limit")
            rows = []
            for row in cursor:
                self.check()
                self._rows -= 1
                self._bytes -= sum(map(size, row))
                if self._rows < 0 or self._bytes < 0:
                    raise DefinitionError("snapshot_limit")
                rows.append(row)
            return ReadResult(columns, tuple(rows))

    def inspect(self) -> SQLiteCatalog:
        self.ordinal = None
        self._reason = "unresolved_dependency"
        self._db.execute("PRAGMA query_only=ON")
        if self._db.execute("PRAGMA query_only").fetchone() != (1,):
            raise DefinitionError("sqlite_unavailable")
        catalog = _inspect(_IDENTITY, self._query)
        if len(catalog.model_dump_json().encode()) > MAX_BYTES:
            raise DefinitionError("snapshot_limit")
        check = self._query("PRAGMA main.foreign_key_check", ())
        if check.columns != ("table", "rowid", "parent", "fkid") or check.rows:
            raise DefinitionError("unresolved_dependency")
        return catalog

    def explain(self, sql: str, ordinal: int | None) -> None:
        self.ordinal = ordinal
        self.check()
        self._explaining = True
        with closing(self._db.execute("EXPLAIN " + sql)) as plan:
            if plan.description is None or plan.fetchone() is None:
                raise DefinitionError("sqlite_unavailable")
        self._explaining = False
        self.check()


@contextmanager
def _scratch(
    budget: ReadBudget, owner_memory: sqlite3.Connection | None = None
) -> Iterator[_Scratch]:
    import sqlite3

    if sqlite3.sqlite_version_info < (3, 37, 0) or not sqlite3.threadsafety:
        raise DefinitionError("sqlite_unavailable")
    with (
        admit(budget, "sqlite-design", ":memory:"),
        nullcontext(owner_memory)
        if owner_memory is not None
        else closing(
            sqlite3.connect(
                ":memory:", isolation_level=None, timeout=0, cached_statements=0
            )
        ) as db,
        nullcontext()
        if owner_memory is not None
        else budget.cancel.attach(db.interrupt),
    ):
        budget.check()
        scratch = _Scratch(db, budget, file_temp=owner_memory is not None)
        try:
            scratch.verify_controls()
            yield scratch
            scratch.check()
        except sqlite3.Error as error:
            scratch.check()
            reason = scratch._reason
            if getattr(error, "sqlite_errorcode", 0) in (
                getattr(sqlite3, "SQLITE_TOOBIG"),
                getattr(sqlite3, "SQLITE_FULL"),
            ):
                reason = "snapshot_limit"
            raise DefinitionError(reason, scratch.ordinal) from None
