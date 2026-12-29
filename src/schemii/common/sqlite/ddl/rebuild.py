"""Reconstruct one proven independent rowid table within the caller's transaction."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from math import isfinite
from time import monotonic
from typing import TYPE_CHECKING

from schemii.common.backends.budgets import ReadBudget
from schemii.common.backends.design import DefinitionDesign, DefinitionError
from schemii.common.backends.files import (
    MAX_BYTES,
    MAX_STEPS,
    RebuildBlocker,
    Row,
    WorkingError,
)

from ..browse import _quote, rowid_key
from ..catalog import SQLiteCatalog, SQLiteObject, _fold, _inspect
from ..policy import Scope, _MAX_SQL
from ..reader import StepCounter, _execution
from ..tokens import definition_tokens, identifier
from . import Designs, _decode
from .document import (
    SQLiteDesignDocument,
    checked_sqlite_document,
    sqlite_document_from_catalog,
)
from .evidence import DataDigest, charge, projection, rows
from .export import export_sqlite_json
from .scratch import _IDENTITY

if TYPE_CHECKING:
    import sqlite3


_TYPES = {"INTEGER": int, "BLOB": bytes, "TEXT": str, "REAL": float}


@dataclass(frozen=True, slots=True, repr=False)
class Rebuild:
    table: str
    columns: tuple[str, ...]
    additions: tuple[str, ...]
    rows: int
    source_fingerprint: str
    desired_fingerprint: str
    result_fingerprint: str
    before: str
    after: str
    pages: int
    page_size: int


def validate(design: DefinitionDesign, budget: ReadBudget) -> SQLiteDesignDocument:
    """Run the established isolated recreation gate before attaching the live lease."""
    budget.check()
    if type(design) is not DefinitionDesign or type(design.content) is not str:
        raise DefinitionError("invalid_document")
    if len(design.content) > MAX_BYTES or len(design.content.encode()) > MAX_BYTES:
        raise DefinitionError("snapshot_limit")
    desired = _decode(design)
    if (
        design.content != export_sqlite_json(desired)
        or desired.eligibility != design.eligibility
    ):
        raise DefinitionError("invalid_document")
    Designs.validate_design(design, budget=budget)
    return desired


def _require(condition: object, reason: RebuildBlocker | None = None) -> None:
    if not condition:
        raise WorkingError("working_denied", rebuild=reason)


def _plain(table: SQLiteObject) -> None:
    """Match the entire CREATE against native column evidence.

    PRAGMA alone cannot see CHECK, ON CONFLICT, collations or AUTOINCREMENT.
    Accept no extra tokens, including table constraints or replacement clauses.
    """
    plain = RebuildBlocker.PLAIN
    _require(
        table.kind == "table" and table.sql and table.columns and not table.virtual,
        plain,
    )
    _require(table.foreign_keys == (), RebuildBlocker.REFERENCE)
    _require(table.indexes == (), RebuildBlocker.INDEX)
    _require(table.without_rowid is False, RebuildBlocker.KEY)
    _require(table.strict is not None and not table.warnings, plain)
    tokens = iter(definition_tokens(table.sql or "", 0))

    def word(expected: str) -> None:
        _require(_fold(next(tokens, "")) == expected, plain)

    def name(expected: str) -> None:
        token = next(tokens, "")
        _require(token and expected and identifier(token) == expected, plain)

    word("CREATE")
    word("TABLE")
    name(table.name)
    word("(")
    for index, column in enumerate(table.columns or ()):
        if index:
            word(",")
        name(column.name)
        kind = _fold(column.declared_type)
        _require(kind in _TYPES and column.affinity == kind, plain)
        _require(
            not column.hidden and column.default_sql is None and column.cid == index,
            plain,
        )
        word(kind)
        if column.primary_key_position:
            _require(
                kind == "INTEGER" and column.primary_key_position == 1,
                RebuildBlocker.KEY,
            )
            word("PRIMARY")
            word("KEY")
        if column.not_null:
            word("NOT")
            word("NULL")
    word(")")
    if table.strict:
        word("STRICT")
    _require(next(tokens, None) is None, plain)


def _mapping(
    source: SQLiteCatalog, desired: SQLiteDesignDocument
) -> tuple[SQLiteObject, SQLiteObject, SQLiteCatalog]:
    desired = checked_sqlite_document(desired)
    desired.definitions()
    original = sqlite_document_from_catalog(source)
    original.definitions()
    _require(
        original.warnings == desired.warnings
        and len(original.objects) == len(desired.objects),
        RebuildBlocker.OBJECTS,
    )
    changes = [
        (old, new)
        for old, new in zip(original.objects, desired.objects, strict=True)
        if old != new
    ]
    _require(len(changes) == 1, RebuildBlocker.OBJECTS)
    old, new = changes[0]
    _plain(old)
    _plain(new)
    projection(new, rebuild=RebuildBlocker.PROJECTION)
    _require(
        old.name == new.name == new.table_name == old.table_name
        and old.strict == new.strict,
        RebuildBlocker.PLAIN,
    )
    _require(
        rowid_key(source, old) and old.primary_key == new.primary_key,
        RebuildBlocker.KEY,
    )
    for obj in source.objects:
        if obj.kind == "index":
            _require(
                obj.index
                and not obj.index.partial
                and not obj.warnings
                and obj.table_name != old.name,
                RebuildBlocker.SCHEMA,
            )
            continue
        _require(
            obj.kind == "table" and not obj.warnings and obj.without_rowid is False,
            RebuildBlocker.SCHEMA,
        )
        # DROP TABLE can run implicit DELETE and cascade even if the final
        # database passes foreign_key_check. Reject every incoming reference.
        _require(
            all(
                _fold(key.target_table) != _fold(old.name)
                for key in obj.foreign_keys or ()
            ),
            RebuildBlocker.REFERENCE,
        )
    columns, projected = old.columns or (), new.columns or ()
    change = RebuildBlocker.COLUMNS
    _require(len(columns) <= len(projected) and columns != projected, change)
    for previous, current in zip(columns, projected):
        if previous != current:
            _require(
                not previous.not_null and not previous.primary_key_position, change
            )
            _require(current == previous.model_copy(update={"not_null": True}), change)
    _require(
        all(
            not c.not_null and not c.primary_key_position
            for c in projected[len(columns) :]
        ),
        change,
    )

    # sqlite_schema row order is part of the v1 fingerprint. A newly created
    # table is last. Predict that physical catalog without changing any object.
    result = SQLiteCatalog(
        version=1,
        identity=source.identity,
        warnings=desired.warnings,
        objects=tuple(obj for obj in desired.objects if obj != new) + (new,),
    )
    return old, new, result


def _catalog(
    db: sqlite3.Connection, budget: ReadBudget, steps: StepCounter
) -> SQLiteCatalog:
    # The same identity-free evidence is required on the rehearsal and live images.
    with _execution(db, Scope.INSPECT, budget, counter=steps) as query:
        catalog = _inspect(_IDENTITY, query)
        if len(catalog.model_dump_json().encode()) > MAX_BYTES:
            raise WorkingError("working_limit")
        return catalog


@contextmanager
def _guard(
    db: sqlite3.Connection,
    budget: ReadBudget,
    steps: StepCounter,
    *,
    write: Rebuild | None = None,
) -> Iterator[None]:
    """Keep inspection's native limits. Admit only known checks or the single target."""
    import sqlite3

    def progress() -> int:
        steps.used += 1
        return int(
            steps.used >= MAX_STEPS
            or budget.cancel.cancelled
            or monotonic() >= budget.deadline
        )

    def authorize(action, name, detail, schema, source):
        if source is not None:
            return sqlite3.SQLITE_DENY
        if write is None:
            if action == sqlite3.SQLITE_SELECT:
                return sqlite3.SQLITE_OK
            if schema == "main" and (
                action == sqlite3.SQLITE_READ
                or action == sqlite3.SQLITE_PRAGMA
                and name
                in ("page_count", "page_size", "foreign_key_check", "integrity_check")
            ):
                return sqlite3.SQLITE_OK
        elif schema == "main":
            if name == "sqlite_master" and action in (
                sqlite3.SQLITE_INSERT,
                sqlite3.SQLITE_READ,
                sqlite3.SQLITE_DELETE,
                sqlite3.SQLITE_UPDATE,
            ):
                return sqlite3.SQLITE_OK
            if name == write.table and action in (
                sqlite3.SQLITE_CREATE_TABLE,
                sqlite3.SQLITE_DROP_TABLE,
                sqlite3.SQLITE_INSERT,
                sqlite3.SQLITE_DELETE,
            ):
                return sqlite3.SQLITE_OK
        return sqlite3.SQLITE_DENY

    budget.check()
    _require(db.in_transaction and db.isolation_level is None)
    try:
        for flag, expected in (
            ("DQS_DML", False),
            ("DQS_DDL", False),
            ("DEFENSIVE", True),
        ):
            option = getattr(sqlite3, "SQLITE_DBCONFIG_" + flag)
            getattr(db, "setconfig")(option, expected)
            _require(getattr(db, "getconfig")(option) == expected)
        _require(db.execute("PRAGMA foreign_keys").fetchone() == (1,))
        _require(db.execute("PRAGMA ignore_check_constraints").fetchone() == (0,))
        if write:
            db.execute("PRAGMA query_only=OFF")
            (current,) = db.execute("PRAGMA main.max_page_count").fetchone()
            limit = min(current, 8 * MAX_BYTES // write.page_size)
            _require(
                db.execute(f"PRAGMA main.max_page_count={limit}").fetchone() == (limit,)
            )
        db.set_progress_handler(progress, 1)
        db.set_authorizer(authorize)
        yield
        budget.check()
        _require(db.in_transaction)
    except sqlite3.Error as error:
        budget.check()
        if steps.used >= MAX_STEPS or getattr(error, "sqlite_errorcode", 0) & 255 in (
            getattr(sqlite3, "SQLITE_TOOBIG"),
            getattr(sqlite3, "SQLITE_FULL"),
        ):
            raise WorkingError("working_limit") from None
        raise WorkingError("working_denied") from None
    finally:
        db.set_progress_handler(None, 0)
        db.set_authorizer(None)
        if write:
            db.execute("PRAGMA query_only=ON")
            _require(db.execute("PRAGMA query_only").fetchone() == (1,))


def _integrity(db: sqlite3.Connection) -> None:
    integrity = db.execute("PRAGMA main.integrity_check(1)")
    _require(integrity.fetchone() == ("ok",) and integrity.fetchone() is None)
    check = db.execute("PRAGMA main.foreign_key_check")
    _require(
        check.description
        and tuple(c[0] for c in check.description)
        == ("table", "rowid", "parent", "fkid")
    )
    _require(check.fetchone() is None)


def _prepare(
    db: sqlite3.Connection,
    budget: ReadBudget,
    source_fingerprint: str,
    desired: SQLiteDesignDocument,
    steps: StepCounter,
) -> tuple[Rebuild, SQLiteObject, SQLiteCatalog, list[Row]]:
    catalog = _catalog(db, budget, steps)
    if catalog.fingerprint != source_fingerprint:
        raise WorkingError("working_stale")
    old, new, result = _mapping(catalog, desired)
    columns = tuple(c.name for c in old.columns or ())
    projected = new.columns or ()
    additions = tuple(c.name for c in projected[len(columns) :])
    before, after = DataDigest(catalog.fingerprint), DataDigest(result.fingerprint)
    records = []
    remaining = MAX_BYTES
    with _guard(db, budget, steps):
        (pages,) = db.execute("PRAGMA main.page_count").fetchone()
        (page_size,) = db.execute("PRAGMA main.page_size").fetchone()
        if not 0 < pages * page_size <= 4 * MAX_BYTES:
            raise WorkingError("working_limit")
        _integrity(db)
        for table, row in rows(db, catalog, budget, rebuild=RebuildBlocker.PROJECTION):
            before.add(table, row)
            if table.name == old.name:
                for column, value in zip(projected, row[1:]):
                    if value is None:
                        _require(
                            not column.not_null and not column.primary_key_position,
                            RebuildBlocker.REQUIRED,
                        )
                    else:
                        _require(
                            type(value) is _TYPES.get(column.affinity or "")
                            and (type(value) is not float or isfinite(value)),
                            RebuildBlocker.STORAGE,
                        )
                        if column.primary_key_position:
                            _require(value == row[0], RebuildBlocker.KEY)
                records.append(row[1:])
                row += (None,) * len(additions)
            remaining -= charge(row)
            if remaining < 0:
                raise WorkingError("working_limit")
            after.add(table, row)
    plan = Rebuild(
        old.name,
        columns,
        additions,
        len(records),
        catalog.fingerprint,
        desired.fingerprint,
        result.fingerprint,
        before.hexdigest(),
        after.hexdigest(),
        pages,
        page_size,
    )
    return plan, new, result, records


def prepare(
    db: sqlite3.Connection,
    budget: ReadBudget,
    *,
    source_fingerprint: str,
    desired: SQLiteDesignDocument,
) -> Rebuild:
    """Bind all tables, copy mapping and intended result without mutating the file."""
    plan, _, _, _ = _prepare(db, budget, source_fingerprint, desired, StepCounter())
    return plan


def apply(
    db: sqlite3.Connection,
    budget: ReadBudget,
    *,
    desired: SQLiteDesignDocument,
    plan: Rebuild,
) -> str:
    """Use identically for rehearsal and live after durable start under BEGIN IMMEDIATE."""
    _require(type(plan) is Rebuild)
    steps = StepCounter()
    checked, new, expected, records = _prepare(
        db, budget, plan.source_fingerprint, desired, steps
    )
    if checked != plan:
        raise WorkingError("working_stale")
    target = "main." + _quote(plan.table)
    names = ", ".join(map(_quote, plan.columns))
    values = ", ".join("?" for _ in plan.columns)
    insert = f"INSERT OR ABORT INTO {target} ({names}) VALUES ({values})"
    if (
        len(insert.encode()) > _MAX_SQL
        or not new.sql
        or len(new.sql.encode()) > _MAX_SQL
    ):
        raise WorkingError("working_limit")

    # Bounded rows are staged in memory. The original DDL and pages remain
    # rollback-protected. Never rename a table (which can rewrite dependents).
    with _guard(db, budget, steps, write=plan):
        start = db.total_changes
        db.execute("DROP TABLE " + target)
        db.execute(new.sql)
        for record in records:
            budget.check()
            _require(db.execute(insert, record).rowcount == 1)
        _require(db.total_changes - start == plan.rows)
    records.clear()
    actual = _catalog(db, budget, steps)
    _require(actual == expected)
    after = DataDigest(actual.fingerprint)
    with _guard(db, budget, steps):
        _integrity(db)
        for table, row in rows(db, actual, budget, rebuild=RebuildBlocker.PROJECTION):
            after.add(table, row)
    _require(after.hexdigest() == plan.after)
    budget.check()
    return plan.after
