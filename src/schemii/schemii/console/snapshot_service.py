"""One request against an owner's saved snapshot. No caller-supplied target."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field

from schemii.common.backends import BackendUnavailableError, TargetOperation
from schemii.common.connections.operations import (
    AuthorizedTarget,
    TargetBinding,
    TargetChangedError,
)
from schemii.common.connections.store import ConnectionNotFoundError
from schemii.common.errors import MetadataStorageUnavailableError
from schemii.common.backends.budgets import ReadBudget
from schemii.common.backends.files import MAX_ROWS, SnapshotError, SnapshotReadError
from schemii.common.backends.results import BrowseRequest, Statement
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
    access_lost: bool = field(default=False, init=False)

    @property
    def actor(self) -> str:
        return self.workspaces.actor

    def cancel(self) -> None:
        # Only retire a handle in this actor's exact workspace, even when the
        # grant or file is no longer available. Never acquire a file to cancel.
        if self.read_id is not None:
            self.reads.cancel(self.actor, self.workspace_id, self.read_id)

    def _retire(self, binding: TargetBinding | None = None) -> None:
        # Nested reader guards and the HTTP error mapper can see the same
        # denial. Never replay it against a fresh read admitted after regrant.
        if self.access_lost:
            return
        self.access_lost = True
        lease = self.publication.lease
        self.reads.retire_actor(
            self.actor,
            workspace=self.workspace_id,
            binding=binding,
            observer=lease[1].cancel if lease else None,
        )

    @contextmanager
    def _access(
        self, budget: ReadBudget | None = None
    ) -> Iterator[Callable[[TargetBinding], None]]:
        """Act on definitive loss before reader callbacks sanitize exceptions."""
        # Native checks use the admitted scope even when the runtime grant
        # lookup fails before the workspace guard can observe a binding.
        binding = self.scope.binding if self.scope is not None else None

        def observe(saved: TargetBinding) -> None:
            nonlocal binding
            binding = saved
            if budget is not None and self.scope is None:
                self.scope = self.reads.observe_binding(
                    self.workspace_id, saved, budget.cancel
                )

        try:
            yield observe
        except WorkspaceNotFoundError:
            self._retire()
            raise
        except ConnectionNotFoundError:
            self._retire(binding)
            raise
        except (BackendUnavailableError, MetadataStorageUnavailableError):
            raise SnapshotReadError("snapshot_unavailable") from None
        except (SnapshotError, SnapshotReadError) as error:
            if error.code == "snapshot_stale":
                self._retire(binding)
            raise

    def guard(self, expected: ReadScope | None = None) -> None:
        """Metadata only. Safe inside a pinned reader and on failed operations."""
        self.session()
        with self._access() as observe:
            current = self.workspaces.store.get_snapshot_summary(
                self.actor, self.workspace_id
            )
            if current.id != self.workspace_id:
                raise WorkspaceNotFoundError("Snapshot workspace was not found")
            observe(current.binding)
            self.workspaces.authorize(current.binding)
        if expected is not None and (
            current.id != expected.workspace_id
            or current.binding != expected.binding
            or current.fingerprint != expected.fingerprint
        ):
            self._retire()
            raise TargetChangedError()
        self.session()

    def check(self, operation: TargetOperation, budget: ReadBudget) -> ReadScope:
        self.operation = operation
        with self._access(budget) as observe:
            return self._check(operation, budget, observe)

    def _check(
        self,
        operation: TargetOperation,
        budget: ReadBudget,
        observe: Callable[[TargetBinding], None],
    ) -> ReadScope:
        budget.check()
        self.session()
        saved, _ = self.workspaces.load_catalog(self.workspace_id, observe=observe)
        scope = ReadScope(saved.id, saved.binding, saved.fingerprint)
        if self.scope is not None and self.scope != scope:
            self._retire()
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
                with self._access(budget) as observe:
                    return self._run(scope, budget, operation, statement, observe)
            except SnapshotReadError as error:
                if error.code == "snapshot_denied" and not self.access_lost:
                    self.guard(scope)
                    self.rejected_statement = True
                raise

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
        observe: Callable[[TargetBinding], None],
    ) -> RetainedRead:
        self.session()
        saved, catalog = self.workspaces.load_catalog(
            self.workspace_id, observe=observe
        )
        if ReadScope(saved.id, saved.binding, saved.fingerprint) != scope:
            self._retire()
            raise TargetChangedError()

        def guard() -> None:
            budget.check()
            self.guard(scope)
            budget.check()

        with self.workspaces.connections.use_operation(
            self.actor,
            scope.binding.identity.profile_id,
            operation,
            expected=scope.binding,
            deadline=budget.deadline,
            cancel=budget.cancel,
            check_access=guard,
        ) as target:
            if not isinstance(target, AuthorizedTarget) or target.operation is not operation:
                raise TargetChangedError()
            scope.binding.require_current(target.binding)
            with target.adapter.session(catalog.namespace) as session:
                if operation is TargetOperation.BROWSE_ROWS:
                    page = session.browse(BrowseRequest(statement, limit=MAX_ROWS, schema=catalog))
                    return RetainedRead(page.result, truncated=page.has_more, stable_key=page.table.stable_key)
                if operation is TargetOperation.CONSOLE_READ:
                    (result,) = session.execute((Statement(statement),))
                    return RetainedRead(result, truncated=result.truncated)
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
