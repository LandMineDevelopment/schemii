"""The only lifecycle for a native mutation of a managed SQLite file."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from time import monotonic
from typing import TYPE_CHECKING
from uuid import UUID

from schemii.common.backends.budgets import ReadBudget
from schemii.common.backends.files import QUERY_SECONDS, WorkingError
from schemii.common.backends.working import WorkingFile, WorkingWrite
from schemii.common.connections.operations import OperationScope

if TYPE_CHECKING:
    import sqlite3

    from .storage import SQLiteTarget, WorkingFiles


class WriteTransaction:
    """A single native transaction bracketed by durable, nonce-bound evidence."""

    db: sqlite3.Connection
    budget: ReadBudget
    file: WorkingFile

    def __init__(
        self,
        storage: WorkingFiles,
        target: SQLiteTarget,
        scope: OperationScope,
        write: WorkingWrite,
    ) -> None:
        self._storage = storage
        self._target = target
        self._scope = scope
        self._write = write
        self._reserved = False
        self._dispatched = False
        self._prepared = False

    def _admit(self, file: WorkingFile) -> None:
        if not self._reserved or file != self.file:
            raise WorkingError("working_stale")
        self._reserved = False

    def _reverted(self) -> None:
        # Called by the native owner only after a successful ROLLBACK.
        self._dispatched = False

    def _check_authority(self) -> None:
        self._scope.recheck()
        if self._scope.permissions.revoked:
            raise WorkingError("working_denied")

    def _check(self) -> None:
        self.budget.check()
        self._check_authority()
        if self._storage._verify(self._target, self.budget) != self.file:
            raise WorkingError("working_stale")
        if not self.db.in_transaction:
            raise WorkingError("working_uncertain")

    def started(self, evidence: str) -> None:
        """Persist the exact precondition before allowing any mutation."""
        if self._dispatched:
            raise WorkingError("working_denied")
        self._check()
        # The checkpoint locks and checks the active claim in its own
        # metadata transaction. Recheck after any wait, before dispatch.
        self._write.started(self.file, evidence)
        self._check()
        self._dispatched = True

    def committing(self, evidence: str) -> None:
        """Persist the verified result before the final authority checkout."""
        if not self._dispatched or self._prepared:
            raise WorkingError("working_denied")
        self._check()
        self._write.committing(self.file, evidence)
        self._prepared = True

    def _commit(self) -> None:
        if not self._prepared:
            raise WorkingError("working_denied")
        self._check()
        # The guard pins the claim, approval and authority on ONE cursor.
        # No nested resolver or checkpoint runs until this guard exits.
        with self._scope.commit_guard() as recheck_session:
            if not callable(recheck_session):
                raise WorkingError("working_denied")
            if self._storage._verify(self._target, self.budget) != self.file:
                raise WorkingError("working_stale")
            recheck_session()
            if self._scope.permissions.revoked:
                raise WorkingError("working_denied")
            self.budget.check()
            if not self.db.in_transaction:
                raise WorkingError("working_uncertain")
            if self._scope.custody is not None:
                self._scope.custody.require_live()
            self.db.commit()
            if self.db.in_transaction:
                raise WorkingError("working_uncertain")

    @contextmanager
    def open(self, budget: ReadBudget) -> Iterator[None]:
        self.file = self._storage._verify(self._target, budget)
        scope = self._scope
        self._check_authority()
        budget.check()
        # Return the metadata connection before opening mode=rw or waiting
        # for BEGIN IMMEDIATE. A missing acknowledgement is not a reservation.
        nonce = self._write.reserve(
            scope.binding, scope.operation, self.file, custody=scope.custody
        )
        if type(nonce) is not UUID:
            raise WorkingError("working_uncertain")
        self._reserved = True
        try:
            self._check_authority()
            with self._storage._database(self._target, budget, self) as db:
                self.db = db
                self.budget = ReadBudget.start(
                    min(budget.deadline, monotonic() + QUERY_SECONDS), budget.cancel
                )
                self._check()
                yield
                self._commit()
            if self._storage._verify(self._target, budget) != self.file:
                raise WorkingError("working_uncertain")
            self._write.committed(self.file, nonce)
        except BaseException:
            # A failed COMMIT with no live transaction, lost response,
            # failed rollback or failed cleanup must leave the claim intact.
            if self._dispatched:
                raise WorkingError("working_uncertain") from None
            self._write.rolled_back()
            raise
