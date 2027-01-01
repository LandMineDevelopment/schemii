"""One signed worker's read lease. No wire dispatch or provider selection here."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager, nullcontext
from functools import partial
from importlib import import_module
from importlib.machinery import BuiltinImporter
import sqlite3
from typing import Any
import weakref

from schemii.common.backends.budgets import ReadBudget
from schemii.common.backends.design import DefinitionDesign
from schemii.common.backends.files import SnapshotReadError

from ..ddl import _decode, export_sqlite_sql
from ..ddl.validation import _validate
from ..storage import _begin, _rollback
from .protocol import elapsed_ms

_MEMORY = "file:schemii?mode=memory&cache=private&vfs=schemii-owner-v1"
_READ = "file:/schemii-owner?mode=ro&cache=private&vfs=schemii-owner-v1"


class UnconfirmedClose(RuntimeError):
    """Let this escape Host.consume. The worker cannot acknowledge a drain."""


def _binding() -> Any:
    # Check the import table before executing any module initialization.
    if BuiltinImporter.find_spec("_schemii_vfs") is None:
        raise SnapshotReadError("sqlite_unavailable")
    binding = import_module("_schemii_vfs")
    if binding.__spec__ is None or binding.__spec__.loader is not BuiltinImporter:
        raise SnapshotReadError("sqlite_unavailable")
    return binding


def _controls(db: sqlite3.Connection) -> None:
    worker_limit = getattr(sqlite3, "SQLITE_LIMIT_WORKER_THREADS")
    getattr(db, "setlimit")(worker_limit, 0)
    if getattr(db, "getlimit")(worker_limit):
        raise SnapshotReadError("sqlite_unavailable")
    db.execute("PRAGMA temp_store=FILE")
    db.execute("PRAGMA mmap_size=0")
    if (
        db.execute("PRAGMA temp_store").fetchone() != (1,)
        or db.execute("PRAGMA threads").fetchone() != (0,)
        or db.execute("PRAGMA main.synchronous").fetchone() not in ((2,), (3,))
    ):
        raise SnapshotReadError("sqlite_unavailable")


@contextmanager
def _borrow(host: Any, lease: Any, ref: Any) -> Iterator[Any]:
    # The host treats an exception leaving consume() as lost ownership. Deliver
    # ordinary SQL errors only after a positively confirmed native close.
    with host.consume(lease, ref) as anchors:
        try:
            yield anchors
        except UnconfirmedClose:
            raise
        except BaseException as error:
            failure = error
        else:
            return
    raise failure


@contextmanager
def working_read(
    host: Any,
    lease: Any,
    handle: str,
    scope: Any,
    budget: ReadBudget,
    *,
    deadline_ms: int,
    reserve_bytes: int = 0,
) -> Iterator[sqlite3.Connection]:
    """Consume a retained READ scope on its worker, after authority redemption.

    The caller runs the existing bounded, authorized reader and buffers the
    result until this context exits and delivery authority has been rechecked.
    No path, descriptor, token or SQL comes from an IPC body here.
    """
    binding = _binding()
    purpose = import_module("sqlite_ipc.host").Purpose.READ
    if (
        scope.mode is not purpose
        or type(deadline_ms) is not int
        or type(reserve_bytes) is not int
        or reserve_bytes < 0
    ):
        raise SnapshotReadError("snapshot_denied")

    def check() -> None:
        budget.check()
        if elapsed_ms() >= min(scope.expires_ms, deadline_ms):
            raise SnapshotReadError("snapshot_timeout")

    check()
    entry = host.resolve(lease, handle, scope)
    reservation = (
        host.reserveScratch(lease, handle, reserve_bytes)
        if reserve_bytes
        else nullcontext()
    )
    with reservation as charge:
        ref = host.bindFile(lease, entry, purpose)
        with _borrow(host, lease, ref) as anchors:
            check()
            if anchors.purpose is not purpose or anchors.name != "database.sqlite3":
                raise SnapshotReadError("snapshot_stale")
            with _connection(binding, charge, anchors, budget) as db:
                _begin(db, False)
                host.resolve(lease, handle, scope)
                check()
                yield db
                check()
                host.resolve(lease, handle, scope)
    check()


@contextmanager
def _connection(
    binding: Any, charge: Any, anchors: Any, budget: ReadBudget
) -> Iterator[sqlite3.Connection]:
    try:
        token = binding.begin(charge.token if charge is not None else 0)
    except BlockingIOError:
        raise SnapshotReadError("snapshot_busy") from None
    db = None
    marker = None
    try:
        if anchors is not None and binding.bind_read(
            anchors.directory, anchors.database
        ):
            raise SnapshotReadError("snapshot_stale")
        db = sqlite3.connect(
            _MEMORY if anchors is None else _READ,
            uri=True,
            isolation_level=None,
            timeout=0,
            cached_statements=0,
        )
        if anchors is None:
            # SQLite owns the only strong reference until sqlite3_close_v2
            # actually finalizes the memory connection, even with a leaked
            # statement. Disk connections have a native xClose witness.
            def witness() -> None:
                pass

            db.create_function("_schemii_close_witness", 0, witness)
            marker = weakref.ref(witness)
            del witness

        def interrupt() -> None:
            binding.cancel(token)
            db.interrupt()

        with budget.cancel.attach(interrupt):
            budget.check()
            _controls(db)
            yield db
    finally:
        try:
            if db is not None:
                try:
                    # Confirm the close witness is armed before SQLite can
                    # release the GIL. Only finish() can reopen admission.
                    if binding.prepare_close() != sqlite3.SQLITE_OK:
                        raise UnconfirmedClose
                    if anchors is None and (marker is None or marker() is None):
                        raise UnconfirmedClose
                    if db.in_transaction:
                        _rollback(db)
                finally:
                    db.close()
            status = binding.status()
            if marker is not None and marker() is not None:
                raise UnconfirmedClose
            if binding.finish() != sqlite3.SQLITE_OK:
                raise UnconfirmedClose
        except BaseException:
            binding.fence()
            raise UnconfirmedClose from None
        budget.check()
        if status == getattr(sqlite3, "SQLITE_FULL"):
            raise SnapshotReadError("snapshot_limit")
        if status != sqlite3.SQLITE_OK:
            raise SnapshotReadError("sqlite_unavailable")


def validate_design(
    document: DefinitionDesign, budget: ReadBudget, *, deadline_ms: int
) -> None:
    """File-free owner validation. A design permit never selects a resource."""
    budget.check()
    if type(deadline_ms) is not int or elapsed_ms() >= deadline_ms:
        raise SnapshotReadError("snapshot_timeout")
    with _connection(_binding(), None, None, budget) as db:
        export_sqlite_sql(
            _decode(document),
            validate=partial(_validate, budget=budget, owner_memory=db),
        )
    if elapsed_ms() >= deadline_ms:
        raise SnapshotReadError("snapshot_timeout")
