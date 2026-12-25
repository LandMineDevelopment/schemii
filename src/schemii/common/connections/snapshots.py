"""Managed file registrations and saved snapshot workspace visibility."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from threading import RLock
from time import monotonic
from typing import TYPE_CHECKING, Any

from schemii.common.backends import BackendUnavailableError
from schemii.common.backends.budgets import ReadBudget, ReadCancellation
from schemii.common.backends.files import SnapshotError, SnapshotInfo, SnapshotReadError
from schemii.common.backends.registry import BackendRegistry

from .models import (
    SCHEMII_CONNECTION_OWNER_ID,
    ManagedMetadata,
    ManagedProfile,
    ManagedSnapshotProfile,
)
from .operations import TargetBinding, TargetChangedError
from .store import (
    ConnectionConflictError,
    ConnectionNotFoundError,
    ConnectionRepository,
    WriteCheck,
)

if TYPE_CHECKING:
    from schemii.common.auth.service import AuthService


def is_snapshot_id(connection_id: str) -> bool:
    return connection_id.startswith("sqlite_")


@contextmanager
def timed_lock(lock: RLock, budget: ReadBudget, wait: float) -> Iterator[None]:
    """Allow brief write handoffs. Reads never wait behind another target."""
    budget.check()
    remaining = max(0.0, budget.deadline - monotonic())
    if not lock.acquire(timeout=min(wait, remaining)):
        budget.check()
        raise SnapshotReadError("snapshot_busy")
    try:
        budget.check()
        yield
    finally:
        lock.release()


@dataclass(repr=False)
class ManagedFileService:
    """Registrations and grants outlive a provider's optional mount."""

    profile_type: type[ManagedProfile]
    repository: ConnectionRepository
    backends: BackendRegistry
    authority: Callable[[], AuthService | None]
    require_admin: Callable[..., None]
    lock_for: Callable[[str, str], RLock]
    require_unused: Callable[[str, str], None]
    grants: RLock
    backend: str | None = None

    @contextmanager
    def _writer(self, actor_id: str, budget: ReadBudget) -> Iterator[WriteCheck]:
        self.require_admin(actor_id)
        budget.check()
        with ExitStack() as locks:
            def authorize(cursor: Any | None) -> None:
                budget.check()
                # Repository -> account order. Keep provisioner authority through publication.
                auth = self.authority()
                if cursor is None and auth is not None:
                    locks.enter_context(timed_lock(auth.store.lock, budget, wait=0.25))
                self.require_admin(actor_id, cursor=cursor)

            yield authorize

    def list_registered(
        self, actor_id: str, *,
        deadline: float | None = None, cancel: ReadCancellation | None = None,
    ) -> list[ManagedProfile]:
        budget = ReadBudget.start(deadline, cancel)
        self.require_admin(actor_id)
        budget.check()
        profiles = self.repository.list_files(self.profile_type)
        budget.check()
        self.require_admin(actor_id)
        budget.check()
        return [item for item in profiles if self.backend is None or item.backend == self.backend]

    @contextmanager
    def grant_guard(
        self, *, deadline: float | None = None, cancel: ReadCancellation | None = None,
    ) -> Iterator[ReadBudget]:
        """Serialize assignment from validation through write with deletion."""
        budget = ReadBudget.start(deadline, cancel)
        with timed_lock(self.grants, budget, wait=0.5):
            yield budget

    def delete(
        self, actor_id: str, connection_id: str, expected_revision: int,
        *, deadline: float | None = None, cancel: ReadCancellation | None = None,
    ) -> None:
        """Delete metadata only. Never require access to a retired source file."""
        with (
            self.grant_guard(deadline=deadline, cancel=cancel) as budget,
            timed_lock(self.lock_for(SCHEMII_CONNECTION_OWNER_ID, connection_id), budget, wait=0.25),
        ):
            self.require_admin(actor_id)
            budget.check()
            profile = self.repository.resolve_file(connection_id)
            if not isinstance(profile, self.profile_type) or (
                self.backend is not None and profile.backend != self.backend
            ):
                raise ConnectionNotFoundError("Managed file was not found")
            budget.check()
            if profile.revision != expected_revision:
                raise ConnectionConflictError(profile.revision)
            self.require_unused(SCHEMII_CONNECTION_OWNER_ID, connection_id)
            budget.check()
            with self._writer(actor_id, budget) as authorize:
                self.repository.delete_file(
                    connection_id, expected_revision, check=budget.check, authorize=authorize,
                )

    def list_available(
        self, actor_id: str, *,
        deadline: float | None = None, cancel: ReadCancellation | None = None,
    ) -> tuple:
        budget = ReadBudget.start(deadline, cancel)
        self.require_admin(actor_id)
        files = self.backends.files(self.profile_type, backend=self.backend)
        available = files.list_available(budget)
        self.require_admin(actor_id)
        budget.check()
        return available

    def register(
        self, actor_id: str, resource: str, generation: int | None = None,
        *, deadline: float | None = None, cancel: ReadCancellation | None = None,
    ) -> ManagedProfile:
        budget = ReadBudget.start(deadline, cancel)
        self.require_admin(actor_id)
        files = self.backends.files(self.profile_type, backend=self.backend)
        result = files.register(actor_id, resource, budget, generation=generation)
        metadata = result.metadata
        if not isinstance(metadata, ManagedMetadata) or not issubclass(self.profile_type, type(metadata)):
            raise BackendUnavailableError()
        if not self.backends.registered(
            metadata.backend, self.profile_type, metadata.profile_version,
        ) or (
            self.backend is not None and metadata.backend != self.backend
        ):
            raise BackendUnavailableError()
        with self._writer(actor_id, budget) as authorize:
            return self.repository.create_file(
                metadata, sha256=result.sha256, check=budget.check, authorize=authorize,
            )


class ManagedSnapshotService(ManagedFileService):
    def list_granted(
        self, actor_id: str, *,
        deadline: float | None = None, cancel: ReadCancellation | None = None,
    ) -> list[ManagedSnapshotProfile]:
        """Granted metadata only. An inventory item never authorizes execution."""
        budget = ReadBudget.start(deadline, cancel)
        auth = self.authority()
        if auth is None or not auth.enabled or not self.backends.enabled(self.profile_type):
            return []
        profiles = self.repository.list_files(ManagedSnapshotProfile)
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
        enabled = self.backends.enabled(self.profile_type)
        profiles = self.list_granted(actor_id) if enabled else self.repository.list_files(ManagedSnapshotProfile)
        live = set()
        if enabled and profiles:
            try:
                files = self.backends.files(self.profile_type)
                for item in files.list_available(ReadBudget.start()):
                    if not isinstance(item, SnapshotInfo):
                        raise BackendUnavailableError()
                    live.add((item.snapshot_id, item.generation))
            except (SnapshotError, SnapshotReadError):
                # A stale mount cannot prevent reopening already saved work.
                pass
        visible = auth.authorized_connection_ids(actor_id, "schemii")
        granted = [profile for profile in profiles if profile.id in visible]
        return (
            enabled,
            [p for p in granted if (p.snapshot_id, p.generation) in live],
            {TargetBinding(actor_id, "schemii", self.backends.saved_identity(p)) for p in granted},
        )

    def workspace_profile(
        self, actor_id: str, connection_id: str, *, expected: TargetBinding | None = None,
    ) -> tuple[TargetBinding, str]:
        """Saved metadata is available after retirement. New selections require live support."""
        auth = self.authority()
        if not is_snapshot_id(connection_id) or auth is None or not auth.enabled:
            raise ConnectionNotFoundError("Managed snapshot was not found")
        profile = self.repository.resolve_file(connection_id).public_profile()
        grant = auth.connection_access(actor_id, connection_id, "schemii")
        if (
            not grant or grant["owner_id"] != SCHEMII_CONNECTION_OWNER_ID
            or grant["connection_id"] != connection_id
        ):
            raise ConnectionNotFoundError("Managed snapshot was not found")
        if expected is None and not self.backends.enabled(self.profile_type):
            raise BackendUnavailableError()
        if type(profile) is not ManagedSnapshotProfile or profile.id != connection_id:
            raise TargetChangedError()
        binding = TargetBinding(actor_id, "schemii", self.backends.saved_identity(profile))
        if expected is not None:
            expected.require_current(binding)
        return binding, profile.name
