"""Managed working-copy access. A registration never conveys file authority."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import TYPE_CHECKING

from schemii.common.backends import BackendUnavailableError, TargetOperation
from schemii.common.sqlite import reader, writable
from schemii.common.sqlite.errors import WorkingError

from .models import (
    ManagedWorkingMetadata,
    ManagedWorkingProfile,
    ResolvedWorkingCopy,
    is_working_id,
)
from .operations import (
    AuthorizedWorking,
    TargetBinding,
    TargetChangedError,
    require_operation,
)
from .snapshots import ManagedSQLiteService
from .store import ConnectionNotFoundError

if TYPE_CHECKING:
    from schemii.common.auth.sessions import WriteSession


@dataclass(frozen=True)
class WorkingGrant:
    id: str
    name: str
    revision: int
    allow_row_updates: bool


@dataclass(repr=False)
class ManagedWorkingService(ManagedSQLiteService):
    enabled: bool
    working = True

    def list_available(
        self,
        actor_id: str,
        *,
        deadline: float | None = None,
        cancel: reader.ReadCancellation | None = None,
    ) -> tuple[writable.WritableInfo, ...]:
        budget = reader.ReadBudget.start(deadline, cancel)
        self.require_admin(actor_id)
        if not self.enabled:
            raise BackendUnavailableError()
        try:
            available = writable.list_databases()
        except writable.InvalidStorage:
            raise WorkingError("working_unavailable") from None
        self.require_admin(actor_id)
        budget.check()
        return available

    def register(
        self,
        actor_id: str,
        writable_id: str,
        *,
        deadline: float | None = None,
        cancel: reader.ReadCancellation | None = None,
    ) -> ManagedWorkingProfile:
        budget = reader.ReadBudget.start(deadline, cancel)
        available = self.list_available(
            actor_id, deadline=budget.deadline, cancel=budget.cancel
        )
        info = next(
            (item for item in available if item.writable_id == writable_id), None
        )
        if info is None:
            raise WorkingError("working_unavailable")
        request = ManagedWorkingMetadata(
            backend="sqlite",
            profile_version=1,
            name=info.label,
            writable_id=info.writable_id,
        )
        with self._writer(actor_id, budget) as authorize:
            return self._store().create_sqlite(
                request, check=budget.check, authorize=authorize
            )

    def list_granted(
        self,
        actor_id: str,
        session: WriteSession,
        *,
        deadline: float | None = None,
        cancel: reader.ReadCancellation | None = None,
    ) -> list[WorkingGrant]:
        """Keep retired registrations visible for authorized outcome recovery."""
        budget = reader.ReadBudget.start(deadline, cancel)
        if not self.enabled:
            return []
        profiles = self._store().list_working()
        budget.check()
        grants = session.working_grants(self.authority(), actor_id)
        budget.check()
        return [
            WorkingGrant(profile.id, profile.name, profile.revision, grants[profile.id])
            for profile in profiles
            if profile.id in grants
        ]

    def _authorize(self, binding: TargetBinding, session: WriteSession | None) -> bool:
        if binding.product == "admin":
            self.require_admin(binding.actor_id)
            return False
        if session is not None and binding.product == "schemii":
            grants = session.working_grants(self.authority(), binding.actor_id)
            if binding.identity.profile_id in grants:
                return grants[binding.identity.profile_id]
        raise ConnectionNotFoundError("Working copy was not found")

    def _check(
        self,
        binding: TargetBinding,
        session: WriteSession | None,
        allow_row_updates: bool,
        budget: reader.ReadBudget,
    ) -> None:
        budget.check()
        current = self._store().resolve_working(binding.identity.profile_id)
        identity = self.backends.for_target(current).identity_for(current)
        if type(current) is not ResolvedWorkingCopy or identity != binding.identity:
            raise TargetChangedError()
        if self._authorize(binding, session) != allow_row_updates:
            raise ConnectionNotFoundError("Working copy access changed")
        budget.check()

    def confirm(
        self,
        binding: TargetBinding,
        session: WriteSession,
        *,
        allow_row_updates: bool,
        require_file: bool,
        deadline: float | None = None,
        cancel: reader.ReadCancellation | None = None,
    ) -> None:
        """Fence delivery after formatting or waiting, without reopening the database."""
        budget = reader.ReadBudget.start(deadline, cancel)
        if binding.product != "schemii" or not is_working_id(
            binding.identity.profile_id
        ):
            raise ConnectionNotFoundError("Working copy was not found")
        if require_file:
            resource = binding.identity.resource.parts[0]
            with budget.admit(binding.actor_id, resource):
                try:
                    writable.database_path(resource)
                except writable.InvalidStorage:
                    raise WorkingError("working_unavailable") from None
        self._check(binding, session, allow_row_updates, budget)

    @contextmanager
    def use_operation(
        self,
        actor_id: str,
        connection_id: str,
        operation: TargetOperation,
        session: WriteSession | None,
        *,
        expected_revision: int | None = None,
        deadline: float | None = None,
        cancel: reader.ReadCancellation | None = None,
    ) -> Iterator[AuthorizedWorking]:
        """No file probes here. Outcome lookup also needs authority after retirement."""
        if not is_working_id(connection_id):
            raise ConnectionNotFoundError("Working copy was not found")
        if not self.enabled:
            raise BackendUnavailableError()
        from schemii.common.sqlite.working import WorkingAdapter, WorkingRuntime

        budget = reader.ReadBudget.start(deadline, cancel)
        store = self._store()
        admin = operation in {
            TargetOperation.ASSIGN_ROLE,
            TargetOperation.TEST_CONNECTION,
        }
        product = "admin" if admin else "schemii"

        target = store.resolve_working(connection_id)
        if type(target) is not ResolvedWorkingCopy or target.id != connection_id:
            raise ConnectionNotFoundError("Working copy was not found")
        adapter = self.backends.for_target(target)
        require_operation(product, operation, adapter.operations, managed=True)
        binding = TargetBinding(actor_id, product, adapter.identity_for(target))
        can_edit = self._authorize(binding, session)
        if operation is TargetOperation.UPDATE_ROW and not can_edit:
            raise ConnectionNotFoundError("Working copy was not found")
        if expected_revision is not None and target.revision != expected_revision:
            raise TargetChangedError()
        active = True
        committing = False

        def check() -> TargetBinding:
            if not active:
                raise TargetChangedError()
            self._check(binding, session, can_edit, budget)
            return binding

        @contextmanager
        def commit_guard() -> Iterator[None]:
            nonlocal committing
            if (
                not active
                or committing
                or operation is not TargetOperation.UPDATE_ROW
                or session is None
            ):
                raise ConnectionNotFoundError("Working copy was not found")
            budget.check()
            with (
                store.pin_working(target) as cursor,
                session.pin_working(self.authority(), cursor, binding),
            ):
                budget.check()
                committing = True
                yield

        runtime = WorkingRuntime(operation, check, commit_guard, budget)
        backend = self.backends.resolve(target, runtime)
        if (
            not isinstance(backend, WorkingAdapter)
            or backend.identity != binding.identity
        ):
            raise TargetChangedError()
        try:
            budget.check()
            yield AuthorizedWorking(binding, operation, backend, can_edit)
        finally:
            active = False
