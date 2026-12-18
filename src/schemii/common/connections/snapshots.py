"""Composition and lifetime of opt-in, managed SQLite targets."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
import os
from pathlib import Path
from typing import TYPE_CHECKING

from schemii.common.backends import (
    BackendRegistry,
    BackendUnavailableError,
    TargetOperation,
)
from schemii.common.sqlite.errors import SnapshotError
from schemii.common.sqlite.snapshots import SnapshotRegistry

from .models import ManagedSnapshotProfile, ResolvedManagedSnapshot
from .operations import AuthorizedSnapshot, TargetBinding, TargetChangedError
from .store import ConnectionNotFoundError

if TYPE_CHECKING:
    from schemii.common.sqlite.reader import ReadBudget, SnapshotReader


def snapshot_registry_from_environment() -> SnapshotRegistry | None:
    """Only the launcher's fixed, instance-local application mount is accepted."""
    root = os.getenv("SCHEMII_SQLITE_SNAPSHOT_ROOT")
    if not root:
        return None
    if root != "/run/schemii/snapshots":
        raise SnapshotError("snapshot_unavailable")
    return SnapshotRegistry(Path(root))


def is_snapshot_id(connection_id: str) -> bool:
    # The storage contract reserves this prefix exclusively for managed profiles.
    return connection_id.startswith("sqlite_")


def require_postgres_id(connection_id: str) -> None:
    if is_snapshot_id(connection_id):
        raise ConnectionNotFoundError("PostgreSQL connection was not found")


def snapshot_binding(actor_id: str, profile: ManagedSnapshotProfile) -> TargetBinding:
    """Compare saved evidence without installing the live adapter or opening a file."""
    from schemii.common.sqlite.adapter import SQLiteAdapter

    return TargetBinding(actor_id, "schemii", SQLiteAdapter.identity_for(profile))


def available_generations(registry: SnapshotRegistry) -> set[tuple[str, int]]:
    """Picker hints only. A stale mount must not prevent reopening saved work."""
    try:
        return {
            (item.snapshot_id, item.generation) for item in registry.list_snapshots()
        }
    except SnapshotError:
        return set()


def require_current_file(
    registry: SnapshotRegistry,
    target: ResolvedManagedSnapshot,
    actor_id: str,
    budget: ReadBudget,
) -> None:
    """Check persisted evidence even on the first lookup after a restart."""
    with budget.admit(actor_id, target.snapshot_id):
        digest = registry.fingerprint(
            target.snapshot_id,
            target.generation,
            deadline=budget.deadline,
            check=budget.check,
        )
        if digest != target.sha256:
            raise SnapshotError("snapshot_stale")


@contextmanager
def authorized_snapshot(
    backends: BackendRegistry,
    registry: SnapshotRegistry,
    reader: SnapshotReader,
    operation: TargetOperation,
    select: Callable[[], tuple[TargetBinding, ResolvedManagedSnapshot]],
    budget: ReadBudget,
) -> Iterator[AuthorizedSnapshot]:
    """Bind only a discovery operation. The reader checks grants again at admission."""
    from schemii.common.sqlite.adapter import SQLiteAdapter, SnapshotRuntime

    selected, target = select()
    require_current_file(registry, target, selected.actor_id, budget)
    active = True

    def check() -> TargetBinding:
        if not active:
            raise TargetChangedError()
        current, resolved = select()
        selected.require_current(current)
        if resolved != target:
            raise TargetChangedError()
        return current

    check()
    backend = backends.resolve(
        target, SnapshotRuntime(reader, operation, check, budget)
    )
    if not isinstance(backend, SQLiteAdapter):
        raise BackendUnavailableError()
    if backend.identity != selected.identity:
        raise TargetChangedError()
    try:
        budget.check()
        yield AuthorizedSnapshot(selected, operation, backend)
        # Hold delivery until both the file and the final grant still match.
        require_current_file(registry, target, selected.actor_id, budget)
        check()
        budget.check()
    finally:
        active = False
