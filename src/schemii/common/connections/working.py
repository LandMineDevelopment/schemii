"""Working-copy picker. Live use and saved outcomes require product authority."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from schemii.common.backends.budgets import ReadBudget, ReadCancellation

from .snapshots import ManagedFileService

if TYPE_CHECKING:
    from schemii.common.auth.sessions import WriteSession


@dataclass(frozen=True)
class WorkingGrant:
    id: str
    name: str
    revision: int
    allow_row_updates: bool


class ManagedWorkingService(ManagedFileService):
    def list_granted(
        self, actor_id: str, session: WriteSession, *,
        deadline: float | None = None, cancel: ReadCancellation | None = None,
    ) -> list[WorkingGrant]:
        """Keep retired registrations visible for authorized outcome recovery."""
        budget = ReadBudget.start(deadline, cancel)
        if not self.backends.enabled(self.profile_type):
            return []
        profiles = self.repository.list_files(self.profile_type)
        budget.check()
        grants = session.working_grants(self.authority(), actor_id)
        budget.check()
        return [
            WorkingGrant(profile.id, profile.name, profile.revision, grants[profile.id])
            for profile in profiles
            if profile.id in grants
        ]
