"""One request against an owner's saved snapshot. No caller-supplied target."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field

from schemii.common.backends import BackendUnavailableError, TargetOperation
from schemii.common.connections.operations import AuthorizedSnapshot, TargetChangedError
from schemii.common.errors import MetadataStorageUnavailableError
from schemii.common.sqlite.reader import ReadBudget, SnapshotReadError
from schemii.schemii.workspaces.snapshot_service import SnapshotWorkspaceService
from schemii.schemii.workspaces.store import WorkspaceNotFoundError

from .snapshot_reads import (
    ReadPublication,
    ReadReceipt,
    ReadScope,
    RetainedRead,
    SnapshotReads,
)


@dataclass
class SnapshotReadService:
    workspaces: SnapshotWorkspaceService
    reads: SnapshotReads
    workspace_id: str
    session: Callable[[], None] = field(repr=False)
    read_id: str | None = None
    publication: ReadPublication = field(
        default_factory=ReadPublication, init=False, repr=False
    )
    # SnapshotReads deliberately collapses all callback exceptions to fixed
    # codes. A stale handle is rejected before the first authorization call.
    operation: TargetOperation | None = field(default=None, init=False)
    scope: ReadScope | None = field(default=None, init=False, repr=False)
    rejected_statement: bool = field(default=False, init=False)

    @property
    def actor(self) -> str:
        return self.workspaces.actor

    def cancel(self) -> None:
        # Only retire a handle in this actor's exact workspace, even when the
        # grant or file is no longer available. Never acquire a file to cancel.
        if self.read_id is not None:
            self.reads.cancel(self.actor, self.workspace_id, self.read_id)

    def guard(self, expected: ReadScope | None = None) -> None:
        """Metadata only. Safe inside a pinned reader and on failed operations."""
        self.session()
        current = self.workspaces.store.get_snapshot_summary(
            self.actor, self.workspace_id
        )
        if current.id != self.workspace_id:
            raise WorkspaceNotFoundError("Snapshot workspace was not found")
        self.workspaces.authorize(current.binding)
        if expected is not None and (
            current.id != expected.workspace_id
            or current.binding != expected.binding
            or current.fingerprint != expected.fingerprint
        ):
            raise TargetChangedError()
        self.session()

    def check(self, operation: TargetOperation, budget: ReadBudget) -> ReadScope:
        self.operation = operation
        try:
            return self._check(operation, budget)
        except (BackendUnavailableError, MetadataStorageUnavailableError):
            raise SnapshotReadError("snapshot_unavailable") from None

    def _check(self, operation: TargetOperation, budget: ReadBudget) -> ReadScope:
        budget.check()
        self.session()
        saved, _ = self.workspaces.load_catalog(self.workspace_id)
        scope = ReadScope(saved.id, saved.binding, saved.fingerprint)
        if self.scope is not None and self.scope != scope:
            raise TargetChangedError()
        self.scope = scope
        budget.check()
        self.session()
        # The grant check above completes its metadata transaction before
        # check_operation acquires a file permit and verifies the live digest.
        current = self.workspaces.connections.check_operation(
            self.actor,
            saved.binding.identity.profile_id,
            operation,
            expected=saved.binding,
            deadline=budget.deadline,
            cancel=budget.cancel,
        )
        saved.binding.require_current(current)
        self.guard(scope)
        budget.check()
        return scope

    def confirm_publication(self) -> None:
        """Revalidate session, saved scope, file and operations after every wait."""
        self.publication.authorize(self.check)

    def reserve(
        self, operation: TargetOperation, fingerprint: str, budget: ReadBudget
    ) -> ReadReceipt:
        def checked(operation: TargetOperation, budget: ReadBudget) -> ReadScope:
            current = self.check(operation, budget)
            if current.fingerprint != fingerprint:
                raise TargetChangedError()
            return current

        receipt = self.reads.reserve(
            self.actor,
            self.workspace_id,
            operation,
            check=checked,
            budget=budget,
            publication=self.publication,
        )
        self.read_id = receipt.read_id
        return receipt

    def execute(
        self, operation: TargetOperation, statement: str, budget: ReadBudget
    ) -> ReadReceipt:
        assert self.read_id is not None

        def run(scope: ReadScope, budget: ReadBudget) -> RetainedRead:
            try:
                return self._run(scope, budget, operation, statement)
            except SnapshotReadError as error:
                if error.code == "snapshot_denied":
                    self.guard(scope)
                    self.rejected_statement = True
                raise
            except (BackendUnavailableError, MetadataStorageUnavailableError):
                raise SnapshotReadError("snapshot_unavailable") from None

        return self.reads.execute(
            self.actor,
            self.workspace_id,
            self.read_id,
            operation,
            check=self.check,
            run=run,
            budget=budget,
            publication=self.publication,
        )

    def _run(
        self,
        scope: ReadScope,
        budget: ReadBudget,
        operation: TargetOperation,
        statement: str,
    ) -> RetainedRead:
        self.session()
        saved, catalog = self.workspaces.load_catalog(self.workspace_id)
        if ReadScope(saved.id, saved.binding, saved.fingerprint) != scope:
            raise TargetChangedError()

        def guard() -> None:
            budget.check()
            self.guard(scope)
            budget.check()

        with self.workspaces.connections.use_operation(
            self.actor,
            scope.binding.identity.profile_id,
            operation,
            self.workspaces.gateway,
            expected=scope.binding,
            deadline=budget.deadline,
            cancel=budget.cancel,
        ) as target:
            if (
                not isinstance(target, AuthorizedSnapshot)
                or target.operation is not operation
            ):
                raise TargetChangedError()
            scope.binding.require_current(target.binding)
            guard()
            if operation is TargetOperation.BROWSE_ROWS:
                result, truncated, stable = target.backend.browse(
                    catalog, statement, guard=guard
                )
                return RetainedRead(result, truncated=truncated, stable_key=stable)
            if operation is TargetOperation.CONSOLE_READ:
                return RetainedRead(target.backend.query(statement, guard=guard))
            raise SnapshotReadError("snapshot_denied")

    @contextmanager
    def delivery(self, budget: ReadBudget, *, export: bool) -> Iterator[RetainedRead]:
        assert self.read_id is not None
        with self.reads.delivery(
            self.actor,
            self.workspace_id,
            self.read_id,
            check=self.check,
            export=export,
            budget=budget,
            publication=self.publication,
        ) as retained:
            try:
                yield retained
            except (SnapshotReadError, MemoryError):
                raise
            except Exception:
                raise SnapshotReadError("snapshot_unavailable") from None
