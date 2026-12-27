"""Rehearse each reviewed rebuild against a verified, disposable restore."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import asdict
from hashlib import sha256
import json
import os
import re
from typing import TYPE_CHECKING

from schemii.common.backends import TargetOperation
from schemii.common.backends.budgets import ReadBudget
from schemii.common.backends.design import DefinitionDesign
from schemii.common.backends.files import (
    MAX_BYTES,
    MAX_COLUMNS,
    MAX_ROWS,
    MAX_STEPS,
    MAX_VALUE,
    QUERY_SECONDS,
    SnapshotError,
    WorkingError,
)
from schemii.common.backends.working import WorkingFile
from schemii.common.backends.working_plans import RebuildPlan
from schemii.common.connections.operations import file_permitted

from .. import writable
from ..policy import _MAX_SQL, _bounded_scratch
from ..reader import admit
from ..snapshots import SnapshotRegistry, _configure
from ..storage import WorkingFiles
from . import rebuild
from .document import SQLiteDesignDocument

if TYPE_CHECKING:
    import sqlite3

    from ..adapter import SQLiteAdapter, SQLiteSession


_MAX_IMAGE = 4 * MAX_BYTES
_MAX_RESULT = 8 * MAX_BYTES
_MAX_SECTOR = 65536


def image_size(db: sqlite3.Connection) -> int:
    """Reject oversized work before serialization or final import approval."""
    if not db.in_transaction:
        raise WorkingError("working_denied")
    (pages,) = db.execute("PRAGMA main.page_count").fetchone()
    (size,) = db.execute("PRAGMA main.page_size").fetchone()
    if not 0 < pages * size <= _MAX_IMAGE:
        raise WorkingError("working_limit")
    return pages * size


def _image(db: sqlite3.Connection, budget: ReadBudget) -> bytes:
    """Use the pinned transaction. Even closing an extra file can release locks."""
    budget.check()
    expected = image_size(db)
    image: bytes = getattr(db, "serialize")()
    budget.check()
    if len(image) != expected:
        raise WorkingError("working_stale")
    return image


def image_digest(db: sqlite3.Connection, budget: ReadBudget) -> str:
    digest = sha256(_image(db, budget)).hexdigest()
    budget.check()
    return digest


def _space(db: sqlite3.Connection, file: WorkingFile, native: rebuild.Rebuild) -> int:
    path = writable.MOUNT / file.resource / writable.DATABASE
    stamp = path.stat(follow_symlinks=False)
    if (stamp.st_dev, stamp.st_ino, stamp.st_size) != (
        file.device,
        file.inode,
        native.pages * native.page_size,
    ):
        raise WorkingError("working_stale")
    if not _bounded_scratch(db):
        raise WorkingError("working_unavailable")
    # Overestimate a DELETE journal with header and alignment per original
    # page. Also reserve the entire replacement independently of page reuse.
    journal = _MAX_SECTOR + native.pages * (native.page_size + 8 + 2 * _MAX_SECTOR)
    required = _MAX_RESULT + journal
    for directory, needed in ((path.parent, required), ("/tmp", _MAX_RESULT)):
        capacity = os.statvfs(directory)
        if (
            capacity.f_flag & os.ST_RDONLY
            or capacity.f_bavail * capacity.f_frsize < needed
            or (capacity.f_files and capacity.f_favail < 1)
        ):
            raise WorkingError("working_limit")
    return required


def _rehearse(
    backup: sqlite3.Connection,
    budget: ReadBudget,
    digest: str,
    native: rebuild.Rebuild,
    desired: SQLiteDesignDocument,
) -> str:
    import sqlite3

    # The outer transaction owns the cancellation lease. Native progress
    # handlers on this private restore check the same cancellation and deadline.
    with (
        admit(budget, "sqlite-design", ":memory:"),
        closing(
            sqlite3.connect(
                ":memory:", timeout=0, isolation_level=None, cached_statements=0
            )
        ) as copy,
    ):
        _configure(copy)
        getattr(copy, "deserialize")(_image(backup, budget))
        _configure(copy)
        copy.execute("PRAGMA foreign_keys=ON")
        copy.execute("PRAGMA busy_timeout=0")
        copy.execute("PRAGMA query_only=OFF")
        copy.execute("BEGIN IMMEDIATE")
        copy.execute("PRAGMA query_only=ON")
        if image_digest(copy, budget) != digest:
            raise WorkingError("working_stale")
        # apply recomputes the exact plan and verifies integrity and foreign
        # keys before and after the copy. Closing discards this transaction.
        result = rebuild.apply(copy, budget, desired=desired, plan=native)
        if result != native.after:
            raise WorkingError("working_stale")
        return result


def _authorize(
    active: SQLiteAdapter, operation: TargetOperation
) -> tuple[WorkingFiles, SnapshotRegistry]:
    active._require(operation)
    storage, scope = active._storage, active._scope
    if (
        not isinstance(storage, WorkingFiles)
        or active._target.mode != "read_write"
        or scope.binding.product != "schemii"
        or scope.permissions.revoked
        or not file_permitted(
            scope.binding.product,
            scope.binding.identity.profile_id,
            (operation,),
            scope.permissions,
            require_schema=True,
        )
    ):
        raise WorkingError("working_denied")
    if storage._backups is None:
        raise WorkingError("working_backup_required")
    return storage, storage._backups


@contextmanager
def _verified_backup(
    backups: SnapshotRegistry,
    actor: str,
    file: WorkingFile,
    digest: str,
    budget: ReadBudget,
) -> Iterator[tuple[sqlite3.Connection, str, int]]:
    try:
        key, generation = backups.match(digest, (file.device, file.inode), budget)
        with (
            admit(budget, actor, key),
            backups.open_readonly(
                key,
                generation,
                expected_sha256=digest,
                deadline=budget.deadline,
                check=budget.check,
            ) as backup,
        ):
            yield backup, key, generation
    except SnapshotError as error:
        if error.code in {"snapshot_stale", "snapshot_unavailable", "snapshot_invalid"}:
            raise WorkingError("working_backup_required") from None
        raise


@contextmanager
def _review(
    active: SQLiteAdapter,
    backups: SnapshotRegistry,
    file: WorkingFile,
    db: sqlite3.Connection,
    budget: ReadBudget,
    design: DefinitionDesign,
    desired: SQLiteDesignDocument,
    source_fingerprint: str,
) -> Iterator[tuple[RebuildPlan, rebuild.Rebuild]]:
    import sqlite3

    if type(source_fingerprint) is not str or not re.fullmatch(
        "[0-9a-f]{64}", source_fingerprint
    ):
        raise WorkingError("working_invalid")
    digest = image_digest(db, budget)
    native = rebuild.prepare(
        db, budget, source_fingerprint=source_fingerprint, desired=desired
    )
    required = _space(db, file, native)
    scope = active._scope
    # Keep the verified backup lease until live result verification. Its
    # closing checks run before the write owner is allowed to enter commit.
    with _verified_backup(backups, scope.binding.actor_id, file, digest, budget) as (
        backup,
        key,
        generation,
    ):
        result = _rehearse(backup, budget, digest, native, desired)
        evidence = {
            "version": 1,
            "operation": TargetOperation.MIGRATION_APPLY.value,
            "binding": asdict(scope.binding),
            "role": scope.permissions.role_id,
            "file": asdict(file),
            "adapter": [active.dialect.engine, active.dialect.version],
            "sqlite": sqlite3.sqlite_version,
            "sourceId": db.execute("SELECT sqlite_source_id()").fetchone()[0],
            "design": sha256(design.content.encode()).hexdigest(),
            "plan": asdict(native),
            "mapping": [(name, name) for name in native.columns],
            "backup": {
                "id": key,
                "generation": generation,
                "sha256": digest,
                "verified": result,
            },
            "limits": {
                "image": _MAX_IMAGE,
                "result": _MAX_RESULT,
                "scratch": _MAX_RESULT,
                "required": required,
                "rows": MAX_ROWS,
                "columns": MAX_COLUMNS - 1,
                "statement": _MAX_SQL,
                "row": MAX_VALUE,
                "bytes": MAX_BYTES,
                "steps": MAX_STEPS,
                "seconds": QUERY_SECONDS,
            },
        }
        plan = RebuildPlan(
            json.dumps(
                evidence, sort_keys=True, separators=(",", ":"), allow_nan=False
            ).encode(),
            file,
            native.source_fingerprint,
            native.desired_fingerprint,
            native.result_fingerprint,
            native.table,
            native.columns,
            native.additions,
            native.rows,
            required,
        )
        _authorize(active, scope.operation)
        budget.check()
        yield plan, native


def plan_rebuild(
    session: SQLiteSession, design: DefinitionDesign, *, source_fingerprint: str
) -> RebuildPlan:
    operation = TargetOperation.MIGRATION_REVIEW
    active = session._active
    storage, backups = _authorize(active, operation)
    desired = rebuild.validate(design, session._budget)
    with active._transaction(operation, session._budget) as (db, budget):
        file = storage._verify(active._target, budget)
        with _review(
            active, backups, file, db, budget, design, desired, source_fingerprint
        ) as (plan, _):
            return plan


def apply_rebuild(
    session: SQLiteSession, design: DefinitionDesign, *, plan: RebuildPlan
) -> str:
    operation = TargetOperation.MIGRATION_APPLY
    active = session._active
    _, backups = _authorize(active, operation)
    if type(plan) is not RebuildPlan:
        raise WorkingError("working_denied")
    desired = rebuild.validate(design, session._budget)
    with active._write_transaction(operation, session._budget) as tx:
        with _review(
            active,
            backups,
            tx.file,
            tx.db,
            tx.budget,
            design,
            desired,
            plan.source_fingerprint,
        ) as (current, native):
            if current != plan:
                raise WorkingError("working_stale")
            _space(tx.db, tx.file, native)
            tx.started(native.before)
            result = rebuild.apply(tx.db, tx.budget, desired=desired, plan=native)
            if result != native.after:
                raise WorkingError("working_stale")
        tx.committing(result)
    return native.result_fingerprint
