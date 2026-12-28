"""Mode-specific file identity, admission and native transaction lifetimes."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import ExitStack, closing, contextmanager
from dataclasses import dataclass, field
import hashlib
import json
import os
from subprocess import SubprocessError
from threading import Lock
from time import monotonic
from typing import TYPE_CHECKING, Literal

from pydantic import BaseModel, ValidationError

from schemii.common.backends import (
    BackendUnavailableError,
    TargetIdentity,
    TargetOperation,
    TargetResource,
)
from schemii.common.backends.budgets import ReadBudget
from schemii.common.backends.files import (
    FileRegistration,
    SnapshotError,
    SnapshotInfo,
    SnapshotReadError,
    WorkingError,
    WritableInfo,
)
from schemii.common.backends.working import StoreImage, WorkingFile
from schemii.common.connections.models import (
    ManagedSnapshotMetadata,
    ManagedSnapshotProfile,
    ManagedWorkingMetadata,
    ManagedWorkingProfile,
    ResolvedManagedSnapshot,
    ResolvedWorkingCopy,
)

from . import writable
from .codec import database_key
from .reader import admit
from .snapshots import SnapshotRegistry, _configure
from .transaction import WriteTransaction

if TYPE_CHECKING:
    import sqlite3


_SHARED = frozenset(
    {
        TargetOperation.ASSIGN_ROLE,
        TargetOperation.TEST_CONNECTION,
        TargetOperation.LIST_NAMESPACES,
        TargetOperation.INSPECT_CATALOG,
        TargetOperation.INSPECT_READABLE,
        TargetOperation.BROWSE_ROWS,
        TargetOperation.CONSOLE_READ,
        TargetOperation.MODEL_READ,
        TargetOperation.REPORT_READ,
        TargetOperation.REPORT_EXPORT,
        TargetOperation.AI_READ,
        TargetOperation.EXPLAIN,
        TargetOperation.CSV_EXPORT,
    }
)


@dataclass(frozen=True, slots=True)
class SQLiteTarget:
    identity: TargetIdentity
    mode: Literal["read_only", "read_write"]
    sha256: str | None = field(default=None, repr=False)

    @property
    def resource(self) -> str:
        return database_key(self.identity)

    @property
    def generation(self) -> int:
        generation = self.identity.resource.generation
        if self.mode != "read_only" or generation is None:
            raise BackendUnavailableError()
        return generation


class SnapshotFiles:
    profile_type = ManagedSnapshotProfile
    resolved_type = ResolvedManagedSnapshot
    mode: Literal["read_only"] = "read_only"
    operations = _SHARED

    def __init__(self, registry: SnapshotRegistry) -> None:
        self._registry = registry

    @staticmethod
    def identity_for(profile: BaseModel) -> TargetIdentity:
        if (
            type(profile) is not ManagedSnapshotProfile
            and type(profile) is not ResolvedManagedSnapshot
        ):
            raise BackendUnavailableError()
        return TargetIdentity(
            TargetResource("sqlite", (profile.database,), profile.generation),
            profile.owner_id,
            profile.id,
            profile.revision,
            profile.mode,
        )

    def _target(self, value: BaseModel) -> SQLiteTarget:
        if type(value) is not self.resolved_type:
            raise BackendUnavailableError()
        return SQLiteTarget(self.identity_for(value), self.mode, value.sha256)

    def list_available(self, budget: ReadBudget) -> tuple[SnapshotInfo, ...]:
        return self._registry.list_snapshots(
            deadline=budget.deadline, check=budget.check
        )

    def refresh(self) -> None:
        self._registry.refresh()

    def register(
        self,
        actor_id: str,
        resource: str,
        budget: ReadBudget,
        *,
        generation: int | None = None,
    ) -> FileRegistration:
        if generation is None:
            raise SnapshotError("snapshot_invalid")
        with admit(budget, actor_id, resource):
            info, digest = self._registry.registration(
                resource, generation, deadline=budget.deadline, check=budget.check
            )
        return FileRegistration(
            ManagedSnapshotMetadata(
                backend="sqlite",
                profile_version=1,
                name=info.label,
                snapshot_id=info.snapshot_id,
                generation=info.generation,
            ),
            digest,
        )

    def validate(self, target: BaseModel, actor_id: str, budget: ReadBudget) -> None:
        selected = self._target(target)
        with admit(budget, actor_id, selected.resource):
            self._verify(selected, budget)

    def _verify(self, target: SQLiteTarget, budget: ReadBudget) -> None:
        digest = self._registry.fingerprint(
            target.resource,
            target.generation,
            deadline=budget.deadline,
            check=budget.check,
        )
        if digest != target.sha256:
            raise SnapshotError("snapshot_stale")

    @contextmanager
    def _database(
        self, target: SQLiteTarget, budget: ReadBudget, write: bool
    ) -> Iterator[sqlite3.Connection]:
        if write or target.mode != "read_only" or not target.sha256:
            raise SnapshotReadError("snapshot_denied")
        try:
            with (
                self._registry.open_readonly(
                    target.resource,
                    target.generation,
                    expected_sha256=target.sha256,
                    deadline=budget.deadline,
                    check=budget.check,
                ) as db,
                budget.cancel.attach(db.interrupt),
            ):
                budget.check()
                yield db
        except SnapshotError as error:
            raise SnapshotReadError(error.code) from None
        except MemoryError:
            raise SnapshotReadError("snapshot_limit") from None
        except (OverflowError, UnicodeError):
            raise SnapshotReadError("snapshot_denied") from None
        except (ValidationError, AttributeError):
            raise SnapshotReadError("sqlite_unavailable") from None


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


def _rollback(db: sqlite3.Connection) -> None:
    import sqlite3

    try:
        db.rollback()
    except sqlite3.Error:
        raise WorkingError("working_uncertain") from None
    if db.in_transaction:
        raise WorkingError("working_uncertain")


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
        if code in (getattr(sqlite3, "SQLITE_BUSY"), getattr(sqlite3, "SQLITE_LOCKED")):
            raise WorkingError("working_busy") from None
        if isinstance(error, sqlite3.IntegrityError):
            raise WorkingError("working_invalid") from None
        raise WorkingError("working_unavailable") from None


class WorkingFiles:
    profile_type = ManagedWorkingProfile
    resolved_type = ResolvedWorkingCopy
    mode: Literal["read_write"] = "read_write"
    operations = _SHARED | {TargetOperation.UPDATE_ROW}
    backup_operations = frozenset({
        TargetOperation.MIGRATION_REVIEW, TargetOperation.MIGRATION_APPLY, TargetOperation.AI_WRITE,
    })
    possible_operations = operations | {TargetOperation.BULK_IMPORT} | backup_operations

    def __init__(self, backups: SnapshotRegistry | None = None) -> None:
        self._backups = backups
        self.operations = self.possible_operations
        if backups is None:
            self.operations -= self.backup_operations
        self._owner = os.getpid()
        self._lease = ExitStack()
        self._gate = Lock()
        self._connections = 0
        self._selection: str | None = None

    def start(self) -> None:
        _, self._selection = self._lease.enter_context(writable.mounted_image())

    def inspect_store(self, *, handoff: bool) -> StoreImage:
        """Attest to the entire locked inventory outside a metadata transaction."""
        with self._gate:
            if self._connections:
                raise WorkingError("working_busy")
            try:
                entries = writable.store_inventory(self._pin)
                backups = self._backups
                if backups is None:
                    if handoff:
                        raise WorkingError("working_backup_required")
                    return StoreImage(entries, None)
                backups.list_snapshots()
                root = writable.identity(backups._root)
                domain = hashlib.sha256(json.dumps(root, sort_keys=True).encode()).hexdigest()
                if handoff:
                    for _, file in entries:
                        budget = ReadBudget.start()
                        digest = writable.handoff_digest(file, budget.check)
                        key, version = backups.match(digest, (file.device, file.inode), budget)
                        verified = backups.fingerprint(
                            key, version, deadline=budget.deadline, check=budget.check
                        )
                        if verified != digest:
                            raise WorkingError("working_backup_required")
                    if entries != writable.store_inventory(self._pin):
                        raise WorkingError("working_stale")
                return StoreImage(entries, domain)
            except SnapshotError:
                raise WorkingError("working_backup_required") from None
            except (ValueError, OSError, SubprocessError):
                raise WorkingError("working_unavailable") from None

    def detach_store(self) -> None:
        """Only a successful, quiescent close is release evidence."""
        with self._gate:
            if self._connections or self._selection is None or self._owner != os.getpid():
                raise WorkingError("working_busy")
            self._selection = None
            self._lease.close()

    @property
    def _pin(self) -> str:
        if self._selection is None or self._owner != os.getpid():
            raise WorkingError("working_unavailable")
        return self._selection

    def close(self) -> None:
        with self._gate:
            self._selection = None
            if not self._connections:
                self._lease.close()

    @contextmanager
    def _borrow(self) -> Iterator[None]:
        # Reject new work immediately. Keep the store locked until the last
        # already-open native connection has finished its rollback and close.
        with self._gate:
            if self._selection is None:
                raise WorkingError("working_unavailable")
            self._connections += 1
        try:
            yield
        finally:
            with self._gate:
                self._connections -= 1
                if not self._connections and self._selection is None:
                    self._lease.close()

    @staticmethod
    def identity_for(profile: BaseModel) -> TargetIdentity:
        if (
            type(profile) is not ManagedWorkingProfile
            and type(profile) is not ResolvedWorkingCopy
        ):
            raise BackendUnavailableError()
        return TargetIdentity(
            TargetResource("sqlite", (profile.database,)),
            profile.owner_id,
            profile.id,
            profile.revision,
            "working",
        )

    def _target(self, value: BaseModel) -> SQLiteTarget:
        if type(value) is not self.resolved_type:
            raise BackendUnavailableError()
        return SQLiteTarget(self.identity_for(value), self.mode)

    def list_available(self, budget: ReadBudget) -> tuple[WritableInfo, ...]:
        with _diagnostics(budget):
            budget.check()
            available = writable.list_databases(self._pin)
            budget.check()
            return available

    def refresh(self) -> None:
        # Working inventories are launch-pinned. They cannot be republished live.
        raise WorkingError("working_denied")

    def register(
        self,
        actor_id: str,
        resource: str,
        budget: ReadBudget,
        *,
        generation: int | None = None,
    ) -> FileRegistration:
        if generation is not None or type(resource) is not str:
            raise WorkingError("working_invalid")
        with admit(budget, actor_id, resource):
            available = self.list_available(budget)
            for item in available:
                if item.writable_id == resource:
                    return FileRegistration(
                        ManagedWorkingMetadata(
                            backend="sqlite",
                            profile_version=1,
                            name=item.label,
                            writable_id=resource,
                        )
                    )
        raise WorkingError("working_unavailable")

    def validate(self, target: BaseModel, actor_id: str, budget: ReadBudget) -> None:
        selected = self._target(target)
        with admit(budget, actor_id, selected.resource):
            self._verify(selected, budget)

    def _verify(self, target: SQLiteTarget, budget: ReadBudget) -> WorkingFile:
        with _diagnostics(budget):
            budget.check()
            file = writable.working_file(target.resource, self._pin)
            budget.check()
            return file

    @contextmanager
    def _database(
        self,
        target: SQLiteTarget,
        budget: ReadBudget,
        write: Literal[False] | WriteTransaction,
    ) -> Iterator[sqlite3.Connection]:
        import sqlite3

        if target.mode != "read_write" or (
            write is not False and type(write) is not WriteTransaction
        ):
            raise WorkingError("working_denied")
        with self._borrow(), _diagnostics(budget):
            file = self._verify(target, budget)
            # query_only is too late to prevent SQLite's hot-journal
            # recovery. Only a durable claimant may even open mode=rw.
            mode = "ro"
            if write is not False:
                write._admit(file)
                mode = "rw"
            path = writable.MOUNT / file.resource / writable.DATABASE
            budget.check()
            connection = sqlite3.connect(
                path.as_uri() + f"?mode={mode}&cache=private",
                uri=True,
                timeout=min(0.5, budget.deadline - monotonic()),
                isolation_level=None,
                cached_statements=0,
            )
            with closing(connection), budget.cancel.attach(connection.interrupt):
                budget.check()
                try:
                    _begin(connection, write is not False)
                    if self._verify(target, budget) != file:
                        raise WorkingError("working_stale")
                    yield connection
                finally:
                    if connection.in_transaction:
                        _rollback(connection)
                        if write is not False:
                            write._reverted()
