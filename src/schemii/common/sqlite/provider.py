"""The only SQLite runtime and offline dialect registration entry points."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from functools import partial
import os
from pathlib import Path
from subprocess import SubprocessError
from typing import TYPE_CHECKING

from schemii.common.backends import BackendUnavailableError
from schemii.common.backends.files import SnapshotError, WorkingError
from schemii.common.backends.placement import Locality, PlacementPolicy, SessionTrait
from schemii.common.backends.registry import Registration
from schemii.common.connections.models import ResolvedManagedSnapshot

from . import writable
from .adapter import SQLiteAdapter
from .dialect import SQLiteDialect
from .snapshots import SnapshotRegistry
from .storage import SnapshotFiles, WorkingFiles

if TYPE_CHECKING:
    from pydantic import BaseModel

    from schemii.common.admin_config import AdminConfig
    from schemii.common.connections.operations import OperationScope


MANAGED_FILE_VERSIONS: tuple[int, ...] = ()
SNAPSHOT_MOUNT = Path("/run/schemii/snapshots")


def dialect(version: int) -> SQLiteDialect:
    if type(version) is not int or version != 1:
        raise BackendUnavailableError()
    return SQLiteDialect()


@contextmanager
def _open(
    files: SnapshotFiles | WorkingFiles, target: BaseModel, scope: OperationScope
) -> Iterator[SQLiteAdapter]:
    adapter = SQLiteAdapter(files._target(target), files, scope)
    adapter._confirm()
    try:
        yield adapter
        adapter._confirm()
    except Exception:
        if adapter._committed:
            # A guard, close or delivery failure cannot turn a commit into a rollback.
            raise WorkingError("working_uncertain") from None
        raise


def _proof(target: BaseModel) -> bytes:
    if type(target) is not ResolvedManagedSnapshot:
        raise BackendUnavailableError()
    return bytes.fromhex(target.sha256)


def _registration(
    policy: type[SnapshotFiles] | type[WorkingFiles],
    files: SnapshotFiles | WorkingFiles | None,
) -> Registration:
    reads = frozenset({SessionTrait.RETAINED, SessionTrait.PINNED_REPORT})
    return Registration(
        backend="sqlite",
        profile_type=policy.profile_type,
        resolved_type=policy.resolved_type,
        profile_version=1,
        namespace=SQLiteDialect.namespace,
        mode=policy.mode,
        placement=(
            PlacementPolicy(Locality.IMMUTABLE, policy.operations, reads)
            if policy is SnapshotFiles
            else PlacementPolicy(
                Locality.EXCLUSIVE,
                WorkingFiles.possible_operations,
                reads
                | {
                    SessionTrait.REBUILD,
                    SessionTrait.BACKUP,
                    SessionTrait.TYPED_IMPORT,
                },
                backup_for=WorkingFiles.backup_operations,
            )
        ),
        local_operations=files.operations if files is not None else policy.operations,
        identity_for=policy.identity_for,
        immutable_proof=_proof if policy is SnapshotFiles else None,
        open=partial(_open, files) if files is not None else None,
        files=files,
        close=files.close if isinstance(files, WorkingFiles) else None,
    )


def register(config: AdminConfig, *, serving: bool) -> tuple[Registration, ...]:
    # The launcher alone selects these fixed mounts. Saved identity and offline
    # design support survive when either live mode is disabled.
    root = os.getenv("SCHEMII_SQLITE_SNAPSHOT_ROOT")
    registry = None
    if root:
        if root != str(SNAPSHOT_MOUNT):
            raise SnapshotError("snapshot_unavailable")
        registry = SnapshotRegistry(SNAPSHOT_MOUNT)
    snapshots = SnapshotFiles(registry) if registry is not None else None
    # A metadata helper may inspect saved profiles. It must never take a
    # physical store away from a serving runtime, including before restart.
    try:
        working = WorkingFiles(registry) if serving and writable.enabled() else None
        registrations = (
            _registration(SnapshotFiles, snapshots),
            _registration(WorkingFiles, working),
        )
        if working is not None:
            working.start()
        return registrations
    except writable.StoreBusy:
        raise WorkingError("working_busy") from None
    except (OSError, ValueError, SubprocessError, RecursionError):
        raise WorkingError("working_unavailable") from None
