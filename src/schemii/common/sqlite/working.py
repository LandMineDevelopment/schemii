"""Operation-scoped SQLite access to existing operator-approved working files."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, closing, contextmanager, nullcontext
from dataclasses import dataclass
from time import monotonic
from typing import TYPE_CHECKING, ClassVar, NoReturn

from pydantic import ValidationError

from schemii.common.backends import (
    BackendUnavailableError,
    TargetIdentity,
    TargetOperation,
    TargetResource,
)
from schemii.common.connections.models import ManagedWorkingProfile, ResolvedWorkingCopy
from schemii.common.connections.operations import TargetBinding, TargetChangedError

from . import working_rows, writable
from .adapter import SnapshotTestResult
from .catalog import SQLiteCatalog, _inspect
from .errors import SnapshotError, WorkingError
from .policy import Scope, SnapshotReadError
from .reader import ReadBudget, _admit, _execution, _MAX_BYTES, _QUERY_SECONDS
from .snapshots import _configure

if TYPE_CHECKING:
    import sqlite3


@dataclass(frozen=True)
class WorkingRuntime:
    operation: TargetOperation
    check: Callable[[], TargetBinding]
    commit_guard: Callable[[], AbstractContextManager[object]]
    budget: ReadBudget


def _begin(db: sqlite3.Connection, write: bool) -> None:
    _configure(db)
    db.execute("PRAGMA foreign_keys=ON")
    if db.execute("PRAGMA foreign_keys").fetchone() != (1,):
        raise WorkingError("working_unavailable")
    if db.execute("PRAGMA main.journal_mode").fetchone() != ("delete",):
        raise WorkingError("working_unavailable")
    if write:
        db.execute("PRAGMA query_only=OFF")
        db.execute("BEGIN IMMEDIATE")
        db.execute("PRAGMA query_only=ON")
    else:
        db.execute("BEGIN")
    # Pin a real read transaction now, before authorization is rechecked.
    if db.execute("PRAGMA main.page_count").fetchone()[0] <= 0:
        raise WorkingError("working_unavailable")
    db.execute("PRAGMA busy_timeout=0")


def _commit(db: sqlite3.Connection, resource: str, budget: ReadBudget) -> None:
    writable.database_path(resource)
    budget.check()
    try:
        db.commit()
    except Exception:
        # A failed COMMIT with the transaction still open (e.g. SQLITE_BUSY
        # or a deferred constraint) can be rolled back with certainty.
        if not db.in_transaction:
            raise WorkingError("working_uncertain") from None
        raise


def _rollback(db: sqlite3.Connection) -> None:
    import sqlite3

    if db.in_transaction:
        try:
            db.rollback()
        except sqlite3.Error:
            raise WorkingError("working_uncertain") from None


@contextmanager
def _diagnostics(budget: ReadBudget) -> Iterator[None]:
    import sqlite3

    try:
        yield
    except (SnapshotReadError, SnapshotError) as error:
        raise WorkingError("working_" + error.code.partition("_")[2]) from None
    except (writable.InvalidStorage, OSError, AttributeError, ValidationError):
        raise WorkingError("working_unavailable") from None
    except (OverflowError, UnicodeError):
        raise WorkingError("working_invalid") from None
    except MemoryError:
        raise WorkingError("working_limit") from None
    except sqlite3.Error as error:
        try:
            budget.check()
        except SnapshotReadError as stop:
            raise WorkingError(stop.code.replace("snapshot_", "working_")) from None
        code = getattr(error, "sqlite_errorcode", 0) & 0xFF
        if code in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
            raise WorkingError("working_busy") from None
        if isinstance(error, sqlite3.IntegrityError):
            raise WorkingError("working_invalid") from None
        raise WorkingError("working_unavailable") from None


class WorkingAdapter:
    profile_type: ClassVar[type] = ManagedWorkingProfile
    resolved_type: ClassVar[type] = ResolvedWorkingCopy
    profile_version: ClassVar[int] = 1
    operations: ClassVar[frozenset[TargetOperation]] = frozenset(
        {
            TargetOperation.TEST_CONNECTION,
            TargetOperation.ASSIGN_ROLE,
            TargetOperation.INSPECT_CATALOG,
            TargetOperation.BROWSE_ROWS,
            TargetOperation.UPDATE_ROW,
        }
    )

    def __init__(self, target: ResolvedWorkingCopy, runtime: WorkingRuntime) -> None:
        if (
            type(target) is not ResolvedWorkingCopy
            or type(runtime) is not WorkingRuntime
        ):
            raise BackendUnavailableError()
        self._target = target
        self._runtime = runtime

    @staticmethod
    def identity_for(
        profile: ManagedWorkingProfile | ResolvedWorkingCopy,
    ) -> TargetIdentity:
        if type(profile) not in (ManagedWorkingProfile, ResolvedWorkingCopy):
            raise BackendUnavailableError()
        try:
            profile = type(profile).model_validate(profile)
        except ValidationError:
            raise BackendUnavailableError() from None
        return TargetIdentity(
            TargetResource("sqlite", (profile.writable_id,)),
            profile.owner_id,
            profile.id,
            profile.revision,
            "working",
        )

    @property
    def identity(self) -> TargetIdentity:
        return self.identity_for(self._target)

    def _binding(self) -> TargetBinding:
        self._runtime.budget.check()
        binding = self._runtime.check()
        if not binding.actor_id or binding.identity != self.identity:
            raise TargetChangedError()
        if binding.product != "schemii" and not (
            binding.product == "admin"
            and self._runtime.operation
            in (TargetOperation.TEST_CONNECTION, TargetOperation.ASSIGN_ROLE)
        ):
            raise WorkingError("working_denied")
        return binding

    @contextmanager
    def _transaction(
        self, operation: TargetOperation, *, write: bool = False
    ) -> Iterator[tuple[sqlite3.Connection, ReadBudget]]:
        import sqlite3

        runtime = self._runtime
        if runtime.operation is not operation or operation not in self.operations:
            raise WorkingError("working_denied")
        budget = runtime.budget
        resource = self._target.writable_id
        with _diagnostics(budget):
            selected = self._binding()
            with _admit(selected.actor_id, resource):
                path = writable.database_path(resource)
                budget.check()
                connection = sqlite3.connect(
                    path.as_uri() + "?mode=rw&cache=private",
                    uri=True,
                    timeout=min(0.5, budget.deadline - monotonic()),
                    isolation_level=None,
                    cached_statements=0,
                )
                committed = False
                try:
                    with closing(connection), budget.cancel._attach(connection):
                        _begin(connection, write)
                        writable.database_path(resource)
                        selected.require_current(self._binding())
                        # Never pin a metadata transaction while waiting for SQLite.
                        with runtime.commit_guard() if write else nullcontext():
                            query_budget = ReadBudget.start(
                                min(budget.deadline, monotonic() + _QUERY_SECONDS),
                                budget.cancel,
                            )
                            try:
                                yield connection, query_budget
                                if write:
                                    _commit(connection, resource, query_budget)
                                    committed = True
                            finally:
                                _rollback(connection)
                except Exception:
                    if committed:
                        # A guard or close failure cannot turn a commit into a rollback.
                        raise WorkingError("working_uncertain") from None
                    raise
                if not write:
                    writable.database_path(resource)
                    selected.require_current(self._binding())
                    budget.check()

    def _catalog(self, db: sqlite3.Connection, budget: ReadBudget) -> SQLiteCatalog:
        with _execution(db, Scope.INSPECT, budget.cancel, budget.deadline) as query:
            catalog = _inspect(self.identity, query)
            if len(catalog.model_dump_json().encode()) > _MAX_BYTES:
                raise WorkingError("working_limit")
            return catalog

    def _probe(self, operation: TargetOperation) -> str:
        with self._transaction(operation) as (db, budget):
            with _execution(db, Scope.PROBE, budget.cancel, budget.deadline) as query:
                return str(query("SELECT sqlite_version()", ()).rows[0][0])

    def test_connection(self) -> SnapshotTestResult:
        version = self._probe(TargetOperation.TEST_CONNECTION)
        return SnapshotTestResult(self._target.name, version)

    def validate_grant(self) -> None:
        self._probe(TargetOperation.ASSIGN_ROLE)

    def list_namespaces(self) -> NoReturn:
        raise WorkingError("working_denied")

    def inspect_catalog(self, namespace: str = "main") -> working_rows.WorkingCatalog:
        if namespace != "main":
            raise WorkingError("working_denied")
        with self._transaction(TargetOperation.INSPECT_CATALOG) as (db, budget):
            return working_rows.describe(self._catalog(db, budget))

    def browse(
        self, table: str, offset: int = 0, limit: int = 50
    ) -> working_rows.WorkingPage:
        with self._transaction(TargetOperation.BROWSE_ROWS) as (db, budget):
            return working_rows.browse(
                db, budget, self._catalog(db, budget), table, offset, limit
            )

    def row(self, table: str, key: str) -> working_rows.WorkingRow:
        with self._transaction(TargetOperation.UPDATE_ROW) as (db, budget):
            return working_rows.read_row(
                db, budget, self._catalog(db, budget), table, key
            )

    def update_row(
        self,
        table: str,
        key: str,
        schema_fingerprint: str,
        row_digest: str,
        changes: dict[str, tuple[str, str | None]],
    ) -> working_rows.WorkingRow:
        with self._transaction(TargetOperation.UPDATE_ROW, write=True) as (db, budget):
            return working_rows.update_row(
                db,
                budget,
                self._catalog(db, budget),
                table,
                key,
                schema_fingerprint,
                row_digest,
                changes,
            )
