"""Composition and lifetime of opt-in, managed SQLite targets."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
import os
from pathlib import Path
from threading import RLock
from time import monotonic
from typing import TYPE_CHECKING, Any, ClassVar

from schemii.common.backends import (
    BackendRegistry,
    BackendUnavailableError,
    TargetOperation,
)
from schemii.common.sqlite import reader
from schemii.common.sqlite.errors import SnapshotError
from schemii.common.sqlite.snapshots import SnapshotInfo, SnapshotRegistry

from .models import (
    SCHEMII_CONNECTION_OWNER_ID,
    ManagedSnapshotMetadata,
    ManagedSnapshotProfile,
    ManagedWorkingProfile,
    ResolvedManagedSnapshot,
    is_sqlite_id,
)
from .operations import AuthorizedSnapshot, TargetBinding, TargetChangedError, require_operation
from .store import ConnectionConflictError, ConnectionNotFoundError, ManagedSQLiteRepository, WriteCheck

if TYPE_CHECKING:
    from schemii.common.auth.service import AuthService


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
    if is_sqlite_id(connection_id):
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
    budget: reader.ReadBudget,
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
def _timed_lock(lock: RLock, budget: reader.ReadBudget, wait: float) -> Iterator[None]:
    """Allow brief write handoffs. Reads never wait behind another target."""
    budget.check()
    remaining = max(0.0, budget.deadline - monotonic())
    if not lock.acquire(timeout=min(wait, remaining)):
        budget.check()
        raise reader.SnapshotReadError("snapshot_busy")
    try:
        budget.check()
        yield
    finally:
        lock.release()


@dataclass(repr=False)
class ManagedSQLiteService:
    """Shared registrations and grants can outlive the optional SQLite mount."""

    repository: ManagedSQLiteRepository | None
    working: ClassVar[bool]
    backends: BackendRegistry
    authority: Callable[[], AuthService | None]
    require_admin: Callable[..., None]
    lock_for: Callable[[str, str], RLock]
    require_unused: Callable[[str, str], None]
    grants: RLock

    def _store(self) -> ManagedSQLiteRepository:
        if self.repository is None:
            raise BackendUnavailableError()
        return self.repository

    @contextmanager
    def _writer(self, actor_id: str, budget: reader.ReadBudget) -> Iterator[WriteCheck]:
        self.require_admin(actor_id)
        budget.check()
        with ExitStack() as locks:
            def authorize(cursor: Any | None) -> None:
                budget.check()
                # Acquire in repository -> account order. PostgreSQL holds the
                # membership through commit. In memory, hold it through publication.
                auth = self.authority()
                if cursor is None and auth is not None:
                    locks.enter_context(_timed_lock(auth.store.lock, budget, wait=0.25))
                self.require_admin(actor_id, cursor=cursor)

            yield authorize

    def list_registered(
        self, actor_id: str, *,
        deadline: float | None = None, cancel: reader.ReadCancellation | None = None,
    ) -> list[ManagedSnapshotProfile] | list[ManagedWorkingProfile]:
        """Retired registrations remain visible to the administrator for removal."""
        budget = reader.ReadBudget.start(deadline, cancel)
        self.require_admin(actor_id)
        budget.check()
        store = self._store()
        profiles = store.list_working() if self.working else store.list_snapshots()
        budget.check()
        self.require_admin(actor_id)
        budget.check()
        return profiles

    @contextmanager
    def grant_guard(
        self, *, deadline: float | None = None, cancel: reader.ReadCancellation | None = None,
    ) -> Iterator[reader.ReadBudget]:
        """Serialize SQLite assignment (validation through write) with deletion.

        Take this before any profile or account lock. Durable stores still use
        their own transaction guards and foreign keys across processes.
        """
        budget = reader.ReadBudget.start(deadline, cancel)
        with _timed_lock(self.grants, budget, wait=0.5):
            yield budget

    def delete(
        self, actor_id: str, connection_id: str, expected_revision: int,
        *, deadline: float | None = None, cancel: reader.ReadCancellation | None = None,
    ) -> None:
        """Delete metadata only. Never require access to a retired source file."""
        with (
            self.grant_guard(deadline=deadline, cancel=cancel) as budget,
            # Release the global guard before unrelated waiters exhaust their handoff.
            _timed_lock(
                self.lock_for(SCHEMII_CONNECTION_OWNER_ID, connection_id), budget, wait=0.25,
            ),
        ):
            self.require_admin(actor_id)
            budget.check()
            store = self._store()
            profile = store.resolve_working(connection_id) if self.working else store.get_snapshot(connection_id)
            budget.check()
            if profile.revision != expected_revision:
                raise ConnectionConflictError(profile.revision)
            self.require_unused(SCHEMII_CONNECTION_OWNER_ID, connection_id)
            budget.check()
            with self._writer(actor_id, budget) as authorize:
                store.delete_sqlite(
                    connection_id, expected_revision, check=budget.check, authorize=authorize,
                )


@dataclass(repr=False)
class ManagedSnapshotService(ManagedSQLiteService):
    registry: SnapshotRegistry | None
    working = False

    def _live_registry(self) -> SnapshotRegistry:
        if self.registry is None:
            raise BackendUnavailableError()
        return self.registry

    def list_available(
        self, actor_id: str, *,
        deadline: float | None = None, cancel: reader.ReadCancellation | None = None,
    ) -> tuple[SnapshotInfo, ...]:
        budget = reader.ReadBudget.start(deadline, cancel)
        self.require_admin(actor_id)
        available = self._live_registry().list_snapshots(deadline=budget.deadline, check=budget.check)
        self.require_admin(actor_id)
        budget.check()
        return available

    def refresh(self, actor_id: str) -> None:
        self.require_admin(actor_id)
        self._live_registry().refresh()

    def register(
        self, actor_id: str, snapshot_id: str, generation: int,
        *, deadline: float | None = None, cancel: reader.ReadCancellation | None = None,
    ) -> ManagedSnapshotProfile:
        budget = reader.ReadBudget.start(deadline, cancel)
        self.require_admin(actor_id)
        registry = self._live_registry()
        with budget.admit(actor_id, snapshot_id):
            info = registry.validate(
                snapshot_id, generation, deadline=budget.deadline, check=budget.check,
            )
            budget.check()
            digest = registry.fingerprint(
                snapshot_id, generation, deadline=budget.deadline, check=budget.check,
            )
        request = ManagedSnapshotMetadata(
            backend="sqlite", profile_version=1, name=info.label,
            snapshot_id=info.snapshot_id, generation=info.generation,
        )
        with self._writer(actor_id, budget) as authorize:
            return self._store().create_sqlite(
                request, sha256=digest, check=budget.check, authorize=authorize,
            )

    def _authorize(self, actor_id: str, product: str, connection_id: str) -> None:
        if product == "admin":
            self.require_admin(actor_id)
            return
        auth = self.authority()
        if product == "schemii" and auth is not None and auth.enabled:
            # This lookup requires an enabled account, product access and
            # allow_authoring on the same role. No personal-owner fallback.
            grant = auth.connection_access(actor_id, connection_id, product)
            if (
                grant is not None
                and grant["owner_id"] == SCHEMII_CONNECTION_OWNER_ID
                and grant["connection_id"] == connection_id
            ):
                return
        raise ConnectionNotFoundError("Managed snapshot was not found")

    def _select(
        self, actor_id: str, product: str, connection_id: str, operation: TargetOperation,
        expected: TargetBinding | None,
    ) -> tuple[TargetBinding, ResolvedManagedSnapshot]:
        # Snapshot resolution reads only immutable metadata. Do not query the
        # same row twice or route through a PostgreSQL credential lookup.
        resolved = self._store().resolve_snapshot(connection_id)
        adapter = self.backends.for_target(resolved)
        if type(resolved) is not ResolvedManagedSnapshot or resolved.id != connection_id:
            raise ConnectionNotFoundError("Managed snapshot was not found")
        require_operation(product, operation, adapter.operations, managed=True)
        binding = TargetBinding(actor_id, product, adapter.identity_for(resolved))
        if expected is not None:
            expected.require_current(binding)
        return binding, resolved

    def check_operation(
        self, actor_id: str, product: str, connection_id: str, operation: TargetOperation,
        expected: TargetBinding | None = None,
        *, deadline: float | None, cancel: reader.ReadCancellation | None,
    ) -> TargetBinding:
        if product == "admin" and operation is TargetOperation.ASSIGN_ROLE:
            with self.use_operation(
                actor_id, product, connection_id, operation, expected, deadline=deadline, cancel=cancel,
            ) as snapshot:
                snapshot.backend.validate_grant()
                return snapshot.binding
        budget = reader.ReadBudget.start(deadline, cancel)
        self._authorize(actor_id, product, connection_id)
        budget.check()
        binding, target = self._select(actor_id, product, connection_id, operation, expected)
        require_current_file(self._live_registry(), target, actor_id, budget)
        self._authorize(actor_id, product, connection_id)
        budget.check()
        return binding

    @contextmanager
    def use_operation(
        self, actor_id: str, product: str, connection_id: str, operation: TargetOperation,
        expected: TargetBinding | None = None,
        *, deadline: float | None, cancel: reader.ReadCancellation | None,
        check_access: Callable[[], None] | None = None,
    ) -> Iterator[AuthorizedSnapshot]:
        """Bind one operation. The reader checks grants again at admission."""
        from schemii.common.sqlite.adapter import SQLiteAdapter, SnapshotRuntime

        budget = reader.ReadBudget.start(deadline, cancel)

        def select() -> tuple[TargetBinding, ResolvedManagedSnapshot]:
            budget.check()
            result = self._select(actor_id, product, connection_id, operation, expected)
            if check_access is not None:
                budget.check()
                check_access()
            # The metadata read itself can outlive a grant. Check it last,
            # including on the reader's final call immediately before delivery.
            budget.check()
            self._authorize(actor_id, product, connection_id)
            budget.check()
            return result

        self._authorize(actor_id, product, connection_id)
        lock = self.lock_for(SCHEMII_CONNECTION_OWNER_ID, connection_id)
        with _timed_lock(lock, budget, wait=0):
            registry = self._live_registry()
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
            runtime = SnapshotRuntime(reader.SnapshotReader(registry), operation, check, budget)
            backend = self.backends.resolve(target, runtime)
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

    def list_granted(
        self, actor_id: str, *,
        deadline: float | None = None, cancel: reader.ReadCancellation | None = None,
    ) -> list[ManagedSnapshotProfile]:
        """Granted metadata only. An inventory item never authorizes execution."""
        budget = reader.ReadBudget.start(deadline, cancel)
        auth = self.authority()
        if auth is None or not auth.enabled or self.registry is None:
            return []
        profiles = self._store().list_snapshots()
        budget.check()
        visible = auth.authorized_connection_ids(actor_id, "schemii")
        budget.check()
        return [profile for profile in profiles if profile.id in visible]

    def workspace_inventory(
        self, actor_id: str,
    ) -> tuple[bool, list[ManagedSnapshotProfile], set[TargetBinding]]:
        """Separate live picker entries from grants that still cover saved work."""
        auth = self.authority()
        if auth is None or not auth.enabled:
            raise ConnectionNotFoundError("Managed snapshot was not found")
        registry = self.registry
        if registry is None:
            profiles = self._store().list_snapshots()
            live: set[tuple[str, int]] = set()
        else:
            # Do not touch the mount for accounts without a snapshot grant.
            profiles = self.list_granted(actor_id)
            if not profiles:
                return True, [], set()
            live = available_generations(registry)
        # Recheck the whole owner index after waiting for the registry.
        visible = auth.authorized_connection_ids(actor_id, "schemii")
        granted = [profile for profile in profiles if profile.id in visible]
        return (
            registry is not None,
            [p for p in granted if (p.snapshot_id, p.generation) in live],
            {snapshot_binding(actor_id, p) for p in granted},
        )

    def workspace_profile(
        self, actor_id: str, connection_id: str, *, expected: TargetBinding | None = None,
    ) -> tuple[TargetBinding, str]:
        """Authorize saved metadata only. New selections require live support.

        The caller supplies the signed-in actor separately from the saved
        binding. This cannot authorize a file read or return a credential.
        """
        if not is_snapshot_id(connection_id):
            raise ConnectionNotFoundError("Managed snapshot was not found")
        self._authorize(actor_id, "schemii", connection_id)
        if expected is None:
            self._live_registry()
        profile = self._store().get_snapshot(connection_id)
        self._authorize(actor_id, "schemii", connection_id)
        binding = snapshot_binding(actor_id, profile)
        if profile.id != connection_id:
            raise TargetChangedError()
        if expected is not None:
            expected.require_current(binding)
        return binding, profile.name
