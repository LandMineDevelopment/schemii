"""Owner-scoped Schemii workspace repository and prototype implementation."""

from __future__ import annotations

import builtins
import secrets
import threading
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from typing import Any, Callable, Iterator, Protocol, runtime_checkable

from schemii.common.auth.sessions import WriteSession
from schemii.common.backends.design import SchemiiDesignContent
from schemii.common.backends.schema import SchemaModel
from schemii.common.connections.dependencies import ConnectionDependentResource
from schemii.common.connections.models import is_working_id
from schemii.common.connections.operations import TargetBinding, TargetChangedError
from schemii.common.connections.service import LockedConnection
from schemii.common.connections.store import WriteCheck
from schemii.common.errors import MetadataStorageUnavailableError
from schemii.schemii.designs.models import SchemiiDesignLayoutContent
from schemii.schemii.designs.store import DesignConflictError, DesignRepository

from .models import (
    SchemiiWorkspace,
    SchemiiWorkspaceCreate,
    WorkspaceCreateRecord,
    SchemiiWorkspaceLayoutUpdate,
    TableColumnDisplayOrder,
    WorkspaceImportSummary,
    WorkspaceMetadataUpdate,
)
from .snapshot_design import SnapshotDesignState, validate_design_json
from .snapshot_models import (
    SnapshotAuthorizer,
    SnapshotLayoutUpdate,
    SnapshotWorkspace,
    SnapshotWorkspaceSummary,
    catalog_evidence,
    valid_diagram_binding,
)

MAX_WORKSPACES_PER_OWNER = 1_000
MAX_TABLE_POSITIONS_PER_OWNER = 100_000
MAX_COLUMN_DISPLAY_ORDER_ENTRIES_PER_OWNER = 100_000


@dataclass(frozen=True, slots=True)
class WorkspaceTarget:
    """Current revision and optional database binding, independent of layout."""

    revision: int
    connection_id: str | None
    connection_owner_id: str | None
    database: str | None
    namespace: str | None

    @classmethod
    def from_workspace(cls, workspace: SchemiiWorkspace) -> WorkspaceTarget:
        return cls(
            revision=workspace.revision,
            connection_id=workspace.connection_id,
            connection_owner_id=workspace.connection_owner_id,
            database=workspace.database,
            namespace=workspace.namespace,
        )


@dataclass(frozen=True, slots=True)
class WorkspaceMutationGuard:
    """Pin the selected workspace even for a database-independent design."""

    target: WorkspaceTarget | None
    authorize: WriteCheck

    def check(self, current: WorkspaceTarget | None, cursor: Any | None) -> None:
        if self.target != current:
            raise TargetChangedError()
        self.authorize(cursor)


@dataclass(frozen=True, slots=True)
class WorkspaceLayoutGuard:
    """Recheck the inspected workspace and its permissions inside the writer."""

    target: WorkspaceTarget
    authorize: Callable[[LockedConnection | None], None]
    check_turn: WriteCheck | None = None

    def check(self, current: WorkspaceTarget, locked: LockedConnection | None) -> None:
        if self.target != current:
            raise TargetChangedError()
        self.authorize(locked)


@dataclass(frozen=True, slots=True)
class WorkspaceDesignBootstrap:
    """Validated initial design state written with a brand-new workspace."""

    content: SchemiiDesignContent
    layout: SchemiiDesignLayoutContent
    import_summary: WorkspaceImportSummary | None = None


@dataclass(frozen=True, slots=True)
class WorkspaceImportBaseline:
    """The synchronization point that must commit with an imported workspace."""

    connection_revision: int
    content: SchemiiDesignContent
    catalog: SchemaModel
    complete: bool
    issues: list[dict[str, Any]]


class WorkspaceImportBaselineStore(Protocol):
    """Persist an import baseline inside the workspace's metadata transaction."""

    def create_import_baseline(
        self,
        *,
        metadata_cursor: Any | None,
        owner_id: str,
        workspace_id: str,
        connection_id: str,
        connection_owner_id: str | None = None,
        database: str,
        namespace: str,
        baseline: WorkspaceImportBaseline,
    ) -> Any: ...


class WorkspaceRepositoryError(RuntimeError):
    """Base error for owner-scoped workspace operations."""


class WorkspaceNotFoundError(WorkspaceRepositoryError):
    """The requested workspace does not exist for this owner."""


class WorkspaceAlreadyCreatedError(WorkspaceRepositoryError):
    """The reviewed destination is already in use."""


class SnapshotLayoutError(WorkspaceRepositoryError):
    """The submitted positions do not belong to this immutable snapshot."""


class WorkspaceConflictError(WorkspaceRepositoryError):
    """The workspace changed after it was read."""

    def __init__(self, current_revision: int) -> None:
        self.current_revision = current_revision
        super().__init__("Schemii workspace changed in another request")


class WorkspaceLimitError(WorkspaceRepositoryError):
    """The prototype owner has reached a bounded workspace resource limit."""

    def __init__(self, category: str, limit: int) -> None:
        self.category = category
        self.limit = limit
        super().__init__(f"The Schemii {category} limit has been reached")


class WorkspaceStorageUnavailableError(
    WorkspaceRepositoryError,
    MetadataStorageUnavailableError,
):
    """Durable workspace metadata cannot currently be read or changed."""


class WorkspaceImportTargetChangedError(WorkspaceRepositoryError):
    """The selected connection changed after PostgreSQL was inspected."""

    def __init__(
        self,
        *,
        expected_revision: int,
        current_revision: int | None,
        expected_database: str,
        current_database: str | None,
    ) -> None:
        self.expected_revision = expected_revision
        self.current_revision = current_revision
        self.expected_database = expected_database
        self.current_database = current_database
        super().__init__(
            "The PostgreSQL connection changed while its catalog was being imported"
        )


class WorkspaceMutationBlockedError(WorkspaceRepositoryError):
    """A workspace lifecycle mutation would invalidate an active execution."""

    def __init__(self, operation: str) -> None:
        self.operation = operation
        super().__init__(
            f"The workspace cannot be {operation} while a migration execution is active"
        )


class WorkspaceTargetExistsError(WorkspaceRepositoryError):
    """A concurrent request already created the owner's exact target design."""

    def __init__(self, workspace: SchemiiWorkspace) -> None:
        self.workspace = workspace
        super().__init__("The PostgreSQL workspace already exists")


def prepare_snapshot(
    owner_id: str, name: str, binding: TargetBinding, catalog_json: str, expected_fingerprint: str,
) -> str:
    if not valid_diagram_binding(owner_id, binding):
        raise WorkspaceNotFoundError("Snapshot workspace was not found")
    name = SchemiiWorkspaceCreate(name=name).name
    if "\x00" in name:
        raise ValueError("Invalid workspace name")
    try:
        catalog_evidence(binding, catalog_json, expected_fingerprint)
    except (ValueError, KeyError, TypeError, RecursionError):
        raise TargetChangedError() from None
    return name


def validate_snapshot_layout(
    revision: int, request: SnapshotLayoutUpdate, names: set[str],
) -> None:
    if revision != request.expected_revision:
        raise WorkspaceConflictError(revision)
    if any(position.name not in names for position in request.tables):
        raise SnapshotLayoutError("Positions must refer to saved tables or views")


def prepare_snapshot_design(
    owner_id: str, binding: TargetBinding, expected_revision: int, design_json: str,
) -> None:
    if not valid_diagram_binding(owner_id, binding):
        raise WorkspaceNotFoundError("Snapshot workspace was not found")
    if type(expected_revision) is not int or expected_revision < 1:
        raise ValueError("Invalid snapshot revision")
    validate_design_json(binding, design_json)


def require_snapshot_source(
    current: SnapshotWorkspaceSummary, binding: TargetBinding, source_fingerprint: str,
) -> None:
    if current.binding != binding or current.fingerprint != source_fingerprint:
        raise WorkspaceNotFoundError("Snapshot workspace was not found")


def saved_snapshot_design(
    workspace: SnapshotWorkspace, design_json: str | None,
) -> SnapshotDesignState:
    if design_json is not None:
        try:
            validate_design_json(workspace.binding, design_json)
        except ValueError:
            raise WorkspaceStorageUnavailableError("Invalid saved snapshot design") from None
    return SnapshotDesignState(workspace, design_json)


def snapshot_source_names(current: SnapshotWorkspaceSummary, catalog_json: str) -> set[str]:
    try:
        catalog = catalog_evidence(current.binding, catalog_json, current.fingerprint)
    except (ValueError, KeyError, TypeError, RecursionError):
        raise WorkspaceStorageUnavailableError("Invalid saved snapshot document") from None
    return {item.name for item in (*catalog.tables, *catalog.views)}


def snapshot_dependency(
    provider: str, workspace_id: str, revision: int, connection_id: str,
) -> ConnectionDependentResource:
    # A profile administrator need not have access to the owner's saved source.
    label = "working design" if is_working_id(connection_id) else "snapshot diagram"
    return ConnectionDependentResource(
        provider=provider, kind="snapshot_workspace", resource_id=workspace_id,
        revision=revision, name=f"Saved {label}", deletion_blocked=True,
        blocking_reason=f"Remove the saved {label} before deleting this profile.",
    )


@runtime_checkable
class WorkspaceRepository(Protocol):
    dependency_name: str

    def list(self, owner_id: str) -> list[SchemiiWorkspace]: ...

    def get(self, owner_id: str, workspace_id: str) -> SchemiiWorkspace: ...

    def get_target(self, owner_id: str, workspace_id: str) -> WorkspaceTarget: ...

    def rename(
        self, owner_id: str, workspace_id: str, request: WorkspaceMetadataUpdate,
        *, guard: WorkspaceMutationGuard | None = None,
    ) -> SchemiiWorkspace: ...

    def find_by_target(
        self,
        owner_id: str,
        connection_id: str,
        database: str,
        namespace: str,
    ) -> SchemiiWorkspace | None: ...

    def create(
        self,
        owner_id: str,
        request: WorkspaceCreateRecord,
        *,
        bootstrap: WorkspaceDesignBootstrap | None = None,
        expected_connection_revision: int | None = None,
        guard: WorkspaceMutationGuard | None = None,
    ) -> SchemiiWorkspace: ...

    def create_import(
        self,
        owner_id: str,
        request: WorkspaceCreateRecord,
        *,
        bootstrap: WorkspaceDesignBootstrap,
        baseline: WorkspaceImportBaseline,
        baselines: WorkspaceImportBaselineStore,
    ) -> SchemiiWorkspace: ...

    def update_layout(
        self,
        owner_id: str,
        workspace_id: str,
        request: SchemiiWorkspaceLayoutUpdate,
        *,
        guard: WorkspaceLayoutGuard,
    ) -> SchemiiWorkspace: ...

    def delete(
        self, owner_id: str, workspace_id: str, expected_revision: int,
        *, guard: WorkspaceMutationGuard | None = None,
    ) -> None: ...

    def list_snapshots(self, owner_id: str) -> builtins.list[SnapshotWorkspaceSummary]: ...

    def get_snapshot_summary(self, owner_id: str, workspace_id: str) -> SnapshotWorkspaceSummary: ...

    def create_snapshot(
        self, owner_id: str, *, name: str, binding: TargetBinding, catalog_json: str,
        expected_fingerprint: str, authorize: SnapshotAuthorizer, check: Callable[[], None],
    ) -> SnapshotWorkspace: ...

    def get_snapshot(
        self, owner_id: str, workspace_id: str, *, authorize: SnapshotAuthorizer,
    ) -> SnapshotWorkspace: ...

    def get_snapshot_design(
        self, owner_id: str, workspace_id: str, *,
        authorize: SnapshotAuthorizer, check: Callable[[], None],
    ) -> SnapshotDesignState: ...

    def save_snapshot_design(
        self, owner_id: str, workspace_id: str, *, expected_revision: int,
        binding: TargetBinding, source_fingerprint: str, design_json: str,
        session: WriteSession, authorize: SnapshotAuthorizer, check: Callable[[], None],
    ) -> SnapshotDesignState: ...

    def update_snapshot_layout(
        self, owner_id: str, workspace_id: str, request: SnapshotLayoutUpdate, *,
        authorize: SnapshotAuthorizer,
    ) -> SnapshotWorkspace: ...

    def delete_snapshot(self, owner_id: str, workspace_id: str, expected_revision: int) -> None: ...

    def count_for_connection(self, owner_id: str, connection_id: str) -> int: ...

    def dependencies_for_connection(
        self,
        owner_id: str,
        connection_id: str,
    ) -> tuple[ConnectionDependentResource, ...]: ...


class InMemoryWorkspaceRepository:
    """Ephemeral workspace adapter retained as a useful test implementation."""

    dependency_name = "schemiiWorkspaces"

    def __init__(
        self,
        *,
        max_workspaces_per_owner: int = MAX_WORKSPACES_PER_OWNER,
        max_table_positions_per_owner: int = MAX_TABLE_POSITIONS_PER_OWNER,
        max_column_display_order_entries_per_owner: int = (
            MAX_COLUMN_DISPLAY_ORDER_ENTRIES_PER_OWNER
        ),
        designs: DesignRepository | None = None,
    ) -> None:
        if (
            max_workspaces_per_owner < 1
            or max_table_positions_per_owner < 1
            or max_column_display_order_entries_per_owner < 1
        ):
            raise ValueError("workspace limits must be positive")
        self._records: dict[str, dict[str, SchemiiWorkspace]] = {}
        self._import_receipts: set[tuple[str, str]] = set()
        self._snapshots: dict[str, dict[str, SnapshotWorkspace]] = {}
        self._snapshot_designs: dict[tuple[str, str], str] = {}
        self._lock = threading.RLock()
        self._max_workspaces_per_owner = max_workspaces_per_owner
        self._max_table_positions_per_owner = max_table_positions_per_owner
        self._max_column_display_order_entries_per_owner = max_column_display_order_entries_per_owner
        self._designs = designs
        self._mutation_guards: list[Callable[[str, str], bool]] = []

    def set_mutation_guard(self, guard: Callable[[str, str], bool]) -> None:
        """Replace process-local lifecycle guards with one guard."""

        self._mutation_guards = [guard]

    def add_mutation_guard(self, guard: Callable[[str, str], bool]) -> None:
        """Add a lifecycle guard without replacing guards owned by other services."""

        if guard not in self._mutation_guards:
            self._mutation_guards.append(guard)

    def _mutation_blocked(self, owner_id: str, workspace_id: str) -> bool:
        return any(guard(owner_id, workspace_id) for guard in self._mutation_guards)

    def _check_workspace_capacity(self, owner_id: str) -> None:
        count = len(self._records.get(owner_id, {})) + len(self._snapshots.get(owner_id, {}))
        if count >= self._max_workspaces_per_owner:
            raise WorkspaceLimitError("workspace", self._max_workspaces_per_owner)

    def _check_position_capacity(self, owner_id: str, workspace_id: str, requested: int) -> None:
        others = sum(
            len(workspace.tables)
            for records in (self._records, self._snapshots)
            for candidate_id, workspace in records.get(owner_id, {}).items()
            if candidate_id != workspace_id
        )
        if others + requested > self._max_table_positions_per_owner:
            raise WorkspaceLimitError("table position", self._max_table_positions_per_owner)

    @contextmanager
    def execution_claim_guard(
        self,
        owner_id: str,
        workspace_id: str,
    ) -> Iterator[None]:
        """Serialize a process-local execution claim with lifecycle mutation."""

        with self._lock:
            self._record(owner_id, workspace_id)
            yield

    def list(self, owner_id: str) -> list[SchemiiWorkspace]:
        with self._lock:
            records = [
                workspace.model_copy(deep=True)
                for workspace in self._records.get(owner_id, {}).values()
            ]
        return sorted(records, key=lambda workspace: workspace.created_at)

    def get(self, owner_id: str, workspace_id: str) -> SchemiiWorkspace:
        with self._lock:
            return self._record(owner_id, workspace_id).model_copy(deep=True)

    def get_target(self, owner_id: str, workspace_id: str) -> WorkspaceTarget:
        with self._lock:
            return WorkspaceTarget.from_workspace(self._record(owner_id, workspace_id))

    def find_by_target(
        self,
        owner_id: str,
        connection_id: str,
        database: str,
        namespace: str,
    ) -> SchemiiWorkspace | None:
        with self._lock:
            for workspace in self._records.get(owner_id, {}).values():
                if (
                    workspace.connection_id == connection_id
                    and workspace.database == database
                    and workspace.namespace == namespace
                ):
                    return workspace.model_copy(deep=True)
        return None

    def create(
        self,
        owner_id: str,
        request: WorkspaceCreateRecord,
        *,
        bootstrap: WorkspaceDesignBootstrap | None = None,
        expected_connection_revision: int | None = None,
        guard: WorkspaceMutationGuard | None = None,
    ) -> SchemiiWorkspace:
        del expected_connection_revision
        with self._lock:
            owner_records = self._records.setdefault(owner_id, {})
            self._check_workspace_capacity(owner_id)
            now = datetime.now(timezone.utc)
            workspace_id = request.reviewed_id or f"ws_{secrets.token_hex(16)}"
            workspace = SchemiiWorkspace(
                id=workspace_id,
                revision=1,
                name=request.name,
                connection_id=request.connection_id,
                connection_owner_id=request.connection_owner_id or (owner_id if request.connection_id else None),
                database=request.database,
                namespace=request.namespace,
                tables=[],
                column_orders=[],
                import_summary=(
                    bootstrap.import_summary.model_copy(deep=True)
                    if bootstrap and bootstrap.import_summary else None
                ),
                portable_warnings=request.portable_warnings,
                created_at=now,
                updated_at=now,
            )
            with self._initialize(owner_id, workspace, bootstrap):
                if guard is not None:
                    guard.check(None, None)
                owner_records[workspace.id] = workspace
                if request.reviewed_id:
                    self._import_receipts.add((owner_id, workspace.id))
                return workspace.model_copy(deep=True)

    @contextmanager
    def _initialize(
        self, owner_id: str, workspace: SchemiiWorkspace, bootstrap: WorkspaceDesignBootstrap | None,
    ) -> Iterator[None]:
        if workspace.id in self._records[owner_id] or (owner_id, workspace.id) in self._import_receipts:
            raise WorkspaceAlreadyCreatedError()
        if bootstrap is None:
            yield
            return
        discard = getattr(self._designs, "discard_initialization", None)
        if self._designs is None or not callable(discard):
            raise WorkspaceStorageUnavailableError("Imported workspace persistence is not configured")
        try:
            self._designs.initialize(owner_id, workspace.id, bootstrap.content, bootstrap.layout)
            yield
        except BaseException as error:
            if isinstance(error, DesignConflictError) and workspace.id not in self._records[owner_id]:
                raise WorkspaceAlreadyCreatedError() from error
            self._records[owner_id].pop(workspace.id, None)
            discard(owner_id, workspace.id)
            raise

    def create_import(
        self,
        owner_id: str,
        request: WorkspaceCreateRecord,
        *,
        bootstrap: WorkspaceDesignBootstrap,
        baseline: WorkspaceImportBaseline,
        baselines: WorkspaceImportBaselineStore,
    ) -> SchemiiWorkspace:
        """Commit every process-local import record as one observable mutation."""

        if (
            request.connection_id is None
            or request.database is None
            or request.namespace is None
            or bootstrap.import_summary is None
        ):
            raise ValueError("Imported workspaces require a complete PostgreSQL target")
        with self._lock:
            owner_records = self._records.setdefault(owner_id, {})
            existing = self.find_by_target(
                owner_id,
                request.connection_id,
                request.database,
                request.namespace,
            )
            if existing is not None:
                raise WorkspaceTargetExistsError(existing)
            self._check_workspace_capacity(owner_id)
            now = datetime.now(timezone.utc)
            workspace = SchemiiWorkspace(
                id=f"ws_{secrets.token_hex(16)}",
                revision=1,
                name=request.name,
                connection_id=request.connection_id,
                connection_owner_id=request.connection_owner_id or owner_id,
                database=request.database,
                namespace=request.namespace,
                tables=[],
                column_orders=[],
                import_summary=bootstrap.import_summary.model_copy(deep=True),
                created_at=now,
                updated_at=now,
            )
            with self._initialize(owner_id, workspace, bootstrap):
                owner_records[workspace.id] = workspace
                baselines.create_import_baseline(
                    metadata_cursor=None,
                    owner_id=owner_id,
                    workspace_id=workspace.id,
                    connection_id=request.connection_id,
                    connection_owner_id=request.connection_owner_id or owner_id,
                    database=request.database,
                    namespace=request.namespace,
                    baseline=baseline,
                )
                return workspace.model_copy(deep=True)

    def rename(
        self, owner_id: str, workspace_id: str, request: WorkspaceMetadataUpdate,
        *, guard: WorkspaceMutationGuard | None = None,
    ) -> SchemiiWorkspace:
        with self._lock:
            current = self._record(owner_id, workspace_id)
            if current.revision != request.expected_revision:
                raise WorkspaceConflictError(current.revision)
            if guard is not None:
                guard.check(WorkspaceTarget.from_workspace(current), None)
            updated = current.model_copy(update={
                "name": request.name,
                "revision": current.revision + 1,
                "updated_at": datetime.now(timezone.utc),
            }, deep=True)
            self._records[owner_id][workspace_id] = updated
            return updated.model_copy(deep=True)

    def update_layout(
        self,
        owner_id: str,
        workspace_id: str,
        request: SchemiiWorkspaceLayoutUpdate,
        *,
        guard: WorkspaceLayoutGuard | None = None,
    ) -> SchemiiWorkspace:
        with self._lock:
            current = self._record(owner_id, workspace_id)
            if current.revision != request.expected_revision:
                raise WorkspaceConflictError(current.revision)
            if guard is not None:
                guard.check(WorkspaceTarget.from_workspace(current), None)
            self._check_position_capacity(owner_id, workspace_id, len(request.tables))
            column_orders = current.column_orders
            if request.column_orders is not None:
                other_order_entries = sum(
                    sum(len(order.columns) for order in workspace.column_orders)
                    for candidate_id, workspace in self._records[owner_id].items()
                    if candidate_id != workspace_id
                )
                requested_entries = sum(
                    len(order.columns) for order in request.column_orders
                )
                if (
                    other_order_entries + requested_entries
                    > self._max_column_display_order_entries_per_owner
                ):
                    raise WorkspaceLimitError(
                        "column display order entry",
                        self._max_column_display_order_entries_per_owner,
                    )
                column_orders = [
                    TableColumnDisplayOrder.model_validate(order).model_copy(deep=True)
                    for order in request.column_orders
                ]
            updated = current.model_copy(
                update={
                    "revision": current.revision + 1,
                    "tables": [table.model_copy(deep=True) for table in request.tables],
                    "column_orders": column_orders,
                    "updated_at": datetime.now(timezone.utc),
                },
                deep=True,
            )
            if guard is not None and guard.check_turn is not None:
                guard.check_turn(None)
            self._records[owner_id][workspace_id] = SchemiiWorkspace.model_validate(updated)
            return updated.model_copy(deep=True)

    def delete(
        self, owner_id: str, workspace_id: str, expected_revision: int,
        *, guard: WorkspaceMutationGuard | None = None,
    ) -> None:
        with self._lock:
            current = self._record(owner_id, workspace_id)
            if current.revision != expected_revision:
                raise WorkspaceConflictError(current.revision)
            if self._mutation_blocked(owner_id, workspace_id):
                raise WorkspaceMutationBlockedError("deleted")
            if guard is not None:
                guard.check(WorkspaceTarget.from_workspace(current), None)
            if self._designs is not None:
                discard = getattr(self._designs, "discard_initialization", None)
                if callable(discard):
                    discard(owner_id, workspace_id)
            del self._records[owner_id][workspace_id]

    def _snapshot(self, owner_id: str, workspace_id: str) -> SnapshotWorkspace:
        try:
            return self._snapshots[owner_id][workspace_id]
        except KeyError:
            raise WorkspaceNotFoundError("Snapshot workspace was not found") from None

    def list_snapshots(self, owner_id: str) -> builtins.list[SnapshotWorkspaceSummary]:
        with self._lock:
            return [item.summary() for item in self._snapshots.get(owner_id, {}).values()]

    def get_snapshot_summary(self, owner_id: str, workspace_id: str) -> SnapshotWorkspaceSummary:
        with self._lock:
            return self._snapshot(owner_id, workspace_id).summary()

    def create_snapshot(
        self, owner_id: str, *, name: str, binding: TargetBinding, catalog_json: str,
        expected_fingerprint: str, authorize: SnapshotAuthorizer, check: Callable[[], None],
    ) -> SnapshotWorkspace:
        name = prepare_snapshot(owner_id, name, binding, catalog_json, expected_fingerprint)
        with self._lock:
            check()
            authorize(binding)
            check()
            for current in self._snapshots.get(owner_id, {}).values():
                if current.binding == binding and current.fingerprint == expected_fingerprint:
                    return current
            self._check_workspace_capacity(owner_id)
            now = datetime.now(timezone.utc)
            saved = SnapshotWorkspace(
                id=f"sw_{secrets.token_hex(16)}", name=name, revision=1,
                binding=binding, fingerprint=expected_fingerprint, catalog_json=catalog_json,
                tables=(), created_at=now, updated_at=now,
            )
            check()
            self._snapshots.setdefault(owner_id, {})[saved.id] = saved
            return saved

    def get_snapshot(
        self, owner_id: str, workspace_id: str, *, authorize: SnapshotAuthorizer,
    ) -> SnapshotWorkspace:
        with self._lock:
            current = self._snapshot(owner_id, workspace_id)
            authorize(current.binding)
            return current

    def get_snapshot_design(
        self, owner_id: str, workspace_id: str, *,
        authorize: SnapshotAuthorizer, check: Callable[[], None],
    ) -> SnapshotDesignState:
        check()
        with self._lock:
            check()
            current = self._snapshot(owner_id, workspace_id)
            authorize(current.binding)
            check()
            design_json = self._snapshot_designs.get((owner_id, workspace_id))
        # Validate immutable snapshots outside the lock so other writers can proceed.
        snapshot_source_names(current, current.catalog_json)
        check()
        state = saved_snapshot_design(current, design_json)
        check()
        authorize(current.binding)
        check()
        return state

    def save_snapshot_design(
        self, owner_id: str, workspace_id: str, *, expected_revision: int,
        binding: TargetBinding, source_fingerprint: str, design_json: str,
        session: WriteSession, authorize: SnapshotAuthorizer, check: Callable[[], None],
    ) -> SnapshotDesignState:
        check()
        prepare_snapshot_design(owner_id, binding, expected_revision, design_json)
        check()
        with self._lock:
            check()
            current = self._snapshot(owner_id, workspace_id)
            require_snapshot_source(current, binding, source_fingerprint)
            authorize(current.binding)
            check()
            updated = None
            if current.revision == expected_revision:
                snapshot_source_names(current, current.catalog_json)
                updated = replace(
                    current, revision=current.revision + 1, updated_at=datetime.now(timezone.utc),
                )
                check()
                authorize(current.binding)
                check()
            with session.memory_write(current.binding):
                check()
                if updated is None:
                    raise WorkspaceConflictError(current.revision)
                self._snapshot_designs[owner_id, workspace_id] = design_json
                self._snapshots[owner_id][workspace_id] = updated
        authorize(updated.binding)
        check()
        return SnapshotDesignState(updated, design_json)

    def update_snapshot_layout(
        self, owner_id: str, workspace_id: str, request: SnapshotLayoutUpdate, *,
        authorize: SnapshotAuthorizer,
    ) -> SnapshotWorkspace:
        request = SnapshotLayoutUpdate.model_validate(request)
        with self._lock:
            current = self._snapshot(owner_id, workspace_id)
            authorize(current.binding)
            names = snapshot_source_names(current, current.catalog_json)
            validate_snapshot_layout(current.revision, request, names)
            self._check_position_capacity(owner_id, workspace_id, len(request.tables))
            authorize(current.binding)
            updated = replace(
                current, revision=current.revision + 1, updated_at=datetime.now(timezone.utc),
                tables=request.tables,
            )
            self._snapshots[owner_id][workspace_id] = updated
            return updated

    def delete_snapshot(self, owner_id: str, workspace_id: str, expected_revision: int) -> None:
        with self._lock:
            current = self._snapshot(owner_id, workspace_id)
            if current.revision != expected_revision:
                raise WorkspaceConflictError(current.revision)
            del self._snapshots[owner_id][workspace_id]
            self._snapshot_designs.pop((owner_id, workspace_id), None)

    def _profile_snapshots(self, owner_id: str, connection_id: str) -> Iterator[SnapshotWorkspace]:
        for workspaces in self._snapshots.values():
            for workspace in workspaces.values():
                identity = workspace.binding.identity
                if identity.owner_id == owner_id and identity.profile_id == connection_id:
                    yield workspace

    def count_for_connection(self, owner_id: str, connection_id: str) -> int:
        with self._lock:
            return sum(
                workspace.connection_id == connection_id
                and (workspace.connection_owner_id or actor_id) == owner_id
                for actor_id, workspaces in self._records.items()
                for workspace in workspaces.values()
            ) + sum(1 for _ in self._profile_snapshots(owner_id, connection_id))

    def dependencies_for_connection(
        self,
        owner_id: str,
        connection_id: str,
    ) -> tuple[ConnectionDependentResource, ...]:
        with self._lock:
            resources: list[ConnectionDependentResource] = []
            for actor_id, workspaces in self._records.items():
                for workspace in workspaces.values():
                    if (
                        workspace.connection_id != connection_id
                        or (workspace.connection_owner_id or actor_id) != owner_id
                    ):
                        continue
                    blocked = self._mutation_blocked(actor_id, workspace.id)
                    resources.append(
                        ConnectionDependentResource(
                            provider=self.dependency_name,
                            kind="workspace",
                            resource_id=workspace.id,
                            revision=workspace.revision,
                            name=workspace.name,
                            target=(
                                f"{workspace.database}.{workspace.namespace}"
                                if workspace.database and workspace.namespace
                                else None
                            ),
                            deletion_blocked=blocked,
                            blocking_reason=(
                                "An active or unreconciled migration must finish first."
                                if blocked
                                else None
                            ),
                        )
                    )
            resources.extend(
                snapshot_dependency(self.dependency_name, workspace.id, workspace.revision, connection_id)
                for workspace in self._profile_snapshots(owner_id, connection_id)
            )
            return tuple(resources)

    def _record(self, owner_id: str, workspace_id: str) -> SchemiiWorkspace:
        try:
            return self._records[owner_id][workspace_id]
        except KeyError as error:
            raise WorkspaceNotFoundError("Schemii workspace was not found") from error
