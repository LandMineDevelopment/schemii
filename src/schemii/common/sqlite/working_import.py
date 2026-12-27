"""Review and verify one bounded insert-only batch on the pinned working file."""

from __future__ import annotations

from contextlib import closing
from dataclasses import replace
from typing import TYPE_CHECKING

from schemii.common.backends import TargetOperation
from schemii.common.backends.budgets import ReadBudget
from schemii.common.backends.files import MAX_BYTES, MAX_ROWS, Row, WorkingError
from schemii.common.backends.working import WorkingFile
from schemii.common.backends.working_import import ImportBatch, ImportPlan

from .browse import _quote, _table
from .catalog import SQLiteCatalog, SQLiteObject
from .ddl.evidence import DataDigest, charge, rows
from .ddl.working import image_digest, image_size
from .policy import Scope, _MAX_SQL
from .reader import StepCounter, _execution
from .storage import WorkingFiles
from .working_rows import _digest

if TYPE_CHECKING:
    import sqlite3

    from .adapter import SQLiteAdapter, SQLiteSession
    from .transaction import WriteTransaction


def _mapping(table: SQLiteObject, batch: ImportBatch) -> tuple[str, tuple[Row, ...]]:
    """Only nullable fields without defaults can be omitted, always as NULL."""
    columns = table.columns or ()
    if not set(batch.columns) <= {column.name for column in columns}:
        raise WorkingError("working_invalid")
    expected = []
    for row in batch.rows:
        fields = dict(zip(batch.columns, row, strict=True))
        for column in columns:
            value = fields.get(column.name)
            if value is None:
                if (
                    column.not_null
                    or column.primary_key_position
                    or (column.name not in fields and column.default_sql is not None)
                ):
                    raise WorkingError("working_invalid")
                continue
            # No implicit casts. Even an integral REAL can turn into an
            # INTEGER on a NUMERIC column. Read-back proves the final type.
            if not (
                (column.affinity == "INTEGER" and type(value) is int)
                or (column.affinity == "REAL" and type(value) is float)
                or (column.affinity == "TEXT" and type(value) is str)
                or (column.affinity == "BLOB" and type(value) is bytes)
                or (
                    column.affinity == "NUMERIC"
                    and (
                        type(value) is int
                        or (type(value) is float and not value.is_integer())
                    )
                )
            ):
                raise WorkingError("working_invalid")
        expected.append(tuple(fields.get(c.name) for c in columns))
    names = ", ".join(map(_quote, batch.columns))
    placeholders = ", ".join("?" for _ in batch.columns)
    # Override even schema-level ON CONFLICT REPLACE or IGNORE policies.
    sql = f"INSERT OR ABORT INTO main.{_quote(table.name)} ({names}) VALUES ({placeholders})"
    if len(sql.encode()) > _MAX_SQL:
        raise WorkingError("working_limit")
    return sql, tuple(expected)


def _prepare(
    adapter: SQLiteAdapter,
    db: sqlite3.Connection,
    budget: ReadBudget,
    file: WorkingFile,
    batch: ImportBatch,
    steps: StepCounter,
) -> tuple[ImportPlan, SQLiteCatalog, str, tuple[Row, ...]]:
    from .adapter import _catalog

    if type(batch) is not ImportBatch:
        raise WorkingError("working_invalid")
    # Validate every bind again at the provider boundary.
    batch = replace(batch)
    scope = adapter._scope
    role = scope.permissions.role_id
    if not role or scope.permissions.revoked or file.resource != adapter.database:
        raise WorkingError("working_denied")
    physical = image_digest(db, budget)
    catalog = _catalog(adapter.identity, db, budget, steps)
    if any(
        obj.kind not in ("table", "index") or obj.warnings for obj in catalog.objects
    ):
        raise WorkingError("working_denied")
    table = _table(catalog, batch.table)
    sql, expected = _mapping(table, batch)
    evidence = DataDigest(catalog.fingerprint)
    # Reserve room for a full-width native rowid, including its Python size.
    remaining = MAX_BYTES - sum(charge((2**63 - 1, *row)) for row in expected)
    available = MAX_ROWS - len(expected)
    with _execution(db, Scope.READ, budget, counter=steps):
        for relation, row in rows(db, catalog, budget):
            available -= 1
            remaining -= charge(row)
            evidence.add(relation, row)
    if available < 0 or remaining < 0:
        raise WorkingError("working_limit")
    plan = ImportPlan(
        batch,
        file,
        scope.binding,
        role,
        adapter.dialect.version,
        catalog.fingerprint,
        evidence.hexdigest(),
        physical,
    )
    budget.check()
    return plan, catalog, sql, expected


def plan_import(session: SQLiteSession, batch: ImportBatch) -> ImportPlan:
    adapter = session._active
    if not isinstance(adapter._storage, WorkingFiles):
        raise WorkingError("working_denied")
    with adapter._transaction(TargetOperation.BULK_IMPORT, session._budget) as (
        db,
        budget,
    ):
        file = adapter._storage._verify(adapter._target, budget)
        plan, _, _, _ = _prepare(
            adapter, db, budget, file, batch, StepCounter(precise=True)
        )
        return plan


def _insert(
    adapter: SQLiteAdapter,
    tx: WriteTransaction,
    batch: ImportBatch,
    sql: str,
    expected: tuple[Row, ...],
    steps: StepCounter,
) -> dict[int, str]:
    import sqlite3

    db = tx.db
    before = db.total_changes
    added: dict[int, str] = {}
    try:
        db.execute("PRAGMA query_only=OFF")
        with _execution(db, Scope.INSERT, tx.budget, insert=batch.table, counter=steps):
            for i, row in enumerate(batch.rows):
                tx.budget.check()
                if adapter._scope.permissions.revoked:
                    raise WorkingError("working_denied")
                try:
                    with closing(db.execute(sql, row)) as cursor:
                        key = cursor.lastrowid
                        if (
                            cursor.rowcount != 1
                            or db.total_changes != before + i + 1
                            or type(key) is not int
                            or key in added
                        ):
                            raise WorkingError("working_rolled_back")
                        added[key] = _digest((key, *expected[i]))
                except sqlite3.IntegrityError:
                    raise WorkingError("working_invalid") from None
            # Include deferred constraints before recording commit intent.
            with closing(db.execute("PRAGMA main.foreign_key_check")) as check:
                if check.fetchone() is not None:
                    raise WorkingError("working_invalid")
    finally:
        db.execute("PRAGMA query_only=ON")
    return added


def _verify(
    tx: WriteTransaction,
    plan: ImportPlan,
    catalog: SQLiteCatalog,
    added: dict[int, str],
    steps: StepCounter,
) -> str:
    # SQLite excludes REPLACE deletions from total_changes. Compare every
    # pre-existing row and all dependents separately from the exact additions.
    untouched = DataDigest(catalog.fingerprint)
    after = DataDigest(catalog.fingerprint)
    with _execution(tx.db, Scope.READ, tx.budget, counter=steps):
        for relation, row in rows(tx.db, catalog, tx.budget):
            after.add(relation, row)
            key = row[0]
            if relation.name == plan.batch.table and type(key) is int and key in added:
                if _digest(row) != added.pop(key):
                    raise WorkingError("working_invalid")
            else:
                untouched.add(relation, row)
    if added or untouched.hexdigest() != plan.data_digest:
        raise WorkingError("working_rolled_back")
    return after.hexdigest()


def import_batch(session: SQLiteSession, plan: ImportPlan) -> int:
    if type(plan) is not ImportPlan:
        raise WorkingError("working_invalid")
    adapter = session._active
    steps = StepCounter(precise=True)
    with adapter._write_transaction(TargetOperation.BULK_IMPORT, session._budget) as tx:
        current, catalog, sql, expected = _prepare(
            adapter, tx.db, tx.budget, tx.file, plan.batch, steps
        )
        if current.digest != plan.digest:
            raise WorkingError("working_stale")
        tx.started(current.data_digest)
        added = _insert(adapter, tx, current.batch, sql, expected, steps)
        # Index growth must not push the file past the next review's limit.
        tx.budget.check()
        image_size(tx.db)
        tx.committing(_verify(tx, current, catalog, added, steps))
    return len(current.batch.rows)
