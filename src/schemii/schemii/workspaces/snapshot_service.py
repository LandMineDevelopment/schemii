"""Granted SQLite diagrams. Only the newly inspected source can be saved."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from typing import Annotated, Literal

from pydantic import Field

from schemii.common.api.models import ApiModel
from schemii.common.auth.sessions import WriteSession
from schemii.common.backends import BackendUnavailableError, TargetOperation
from schemii.common.backends.budgets import ReadBudget
from schemii.common.backends.files import SnapshotError, SnapshotReadError, WorkingError
from schemii.common.backends.registry import dialect
from schemii.common.backends.schema import SchemaModel
from schemii.common.connections.models import ManagedSnapshotProfile, ManagedWorkingProfile
from schemii.common.connections.operations import TargetBinding, TargetChangedError
from schemii.common.connections.service import ProductConnectionAccess

from .snapshot_models import (
    SnapshotLayoutUpdate,
    SnapshotTablePosition,
    SnapshotWorkspace,
    SnapshotWorkspaceSummary,
    catalog_evidence,
    valid_diagram_binding,
    valid_snapshot_binding,
)
from .store import (
    WorkspaceNotFoundError,
    WorkspaceRepository,
    WorkspaceStorageUnavailableError,
)


Revision = Annotated[int, Field(strict=True, ge=1, le=2**53 - 1)]
Generation = Annotated[str, Field(strict=True, pattern=r"^[1-9][0-9]{0,18}$")]
Mode = Literal["read_only", "read_write"]


class SnapshotProfile(ApiModel):
    id: str
    name: str
    revision: Revision
    generation: Generation | None
    mode: Mode
    can_review: bool


class RevokedDiagram(ApiModel):
    id: str
    revision: Revision
    access: Literal["revoked"] = "revoked"


class GrantedDiagram(ApiModel):
    id: str
    revision: Revision
    access: Literal["granted"] = "granted"
    name: str
    connection_id: str
    connection_revision: Revision
    generation: Generation | None
    mode: Mode
    fingerprint: str
    updated_at: datetime


class SnapshotInventory(ApiModel):
    enabled: bool
    profiles: list[SnapshotProfile]
    workspaces: list[GrantedDiagram | RevokedDiagram]


class DiagramCatalog(ApiModel):
    """Preserve native object fields, without the private target identity."""

    version: Literal[1]
    namespace: Literal["main"]
    objects: tuple[dict[str, object], ...]
    warnings: tuple[str, ...]
    fingerprint: str


class SnapshotDiagram(ApiModel):
    workspace: GrantedDiagram
    tables: tuple[SnapshotTablePosition, ...]
    catalog: DiagramCatalog


class SnapshotComparison(ApiModel):
    state: Literal["current", "changed", "retired", "unavailable"]
    saved_fingerprint: str
    live_fingerprint: str | None = None


def _summary(saved: SnapshotWorkspaceSummary) -> GrantedDiagram:
    identity = saved.binding.identity
    generation = identity.resource.generation
    return GrantedDiagram(
        id=saved.id,
        revision=saved.revision,
        name=saved.name,
        connection_id=identity.profile_id,
        connection_revision=identity.revision,
        generation=str(generation) if generation is not None else None,
        mode="read_write" if identity.role == "working" else "read_only",
        fingerprint=saved.fingerprint,
        updated_at=saved.updated_at,
    )


def _validated_catalog(
    binding: TargetBinding, document: str, fingerprint: str
) -> SchemaModel:
    try:
        catalog = catalog_evidence(binding, document)
    except (ValueError, KeyError, TypeError, RecursionError):
        raise WorkspaceStorageUnavailableError("Invalid snapshot catalog") from None
    if catalog.fingerprint != fingerprint:
        raise WorkspaceStorageUnavailableError("Invalid snapshot catalog")
    return catalog


@dataclass(frozen=True)
class SnapshotWorkspaceService:
    actor: str
    store: WorkspaceRepository
    connections: ProductConnectionAccess
    session: WriteSession = field(repr=False)

    def inventory(self, *, enabled: bool, saved_only: bool) -> SnapshotInventory:
        saved = self.store.list_snapshots(self.actor)
        # The shared picker already has the live descriptions. In that case
        # only recheck saved grants, including disabled and retired profiles.
        choices = [] if saved_only else self.connections.describe(self.actor)
        profiles = (
            self.connections.list(self.actor, include_disabled=True)
            if saved_only
            else [item.profile for item in choices]
        )
        granted = {
            self.connections.saved_binding(self.actor, profile)
            for profile in profiles
            if isinstance(profile, (ManagedSnapshotProfile, ManagedWorkingProfile))
        }
        return SnapshotInventory(
            enabled=enabled,
            profiles=[
                SnapshotProfile(
                    id=item.profile.id,
                    name=item.profile.name,
                    revision=item.profile.revision,
                    generation=item.generation,
                    mode=item.mode,
                    can_review=item.can_review,
                )
                for item in choices
                if isinstance(item.profile, (ManagedSnapshotProfile, ManagedWorkingProfile))
                and item.mode != "server"
                and item.available
                and TargetOperation.INSPECT_CATALOG in item.actions
            ],
            workspaces=[
                _summary(item)
                if item.binding in granted
                and valid_diagram_binding(self.actor, item.binding)
                else RevokedDiagram(id=item.id, revision=item.revision)
                for item in saved
            ],
        )

    def authorize(self, binding: TargetBinding) -> None:
        """Store callback. Never acquire a file or a second target lock here."""
        if not valid_diagram_binding(self.actor, binding):
            raise WorkspaceNotFoundError("Snapshot workspace was not found")
        self.connections.workspace_profile(
            self.actor, binding.identity.profile_id, expected=binding
        )

    @contextmanager
    def _inspect(
        self, binding: TargetBinding, budget: ReadBudget, *, review: bool = False
    ) -> Iterator[SchemaModel]:
        if not valid_diagram_binding(self.actor, binding):
            raise TargetChangedError()
        if review and binding.identity.role != "working":
            raise WorkspaceNotFoundError("Working design was not found")
        with self.connections.use_operation(
            self.actor,
            binding.identity.profile_id,
            TargetOperation.INSPECT_CATALOG,
            expected=binding,
            write_session=self.session,
            require_schema=review,
            deadline=budget.deadline,
            cancel=budget.cancel,
        ) as target:
            with target.adapter.session("main") as session:
                catalog = session.inspect_catalog()
            if catalog.identity != binding.identity or catalog.namespace != "main":
                raise TargetChangedError()
            budget.check()
            yield catalog
            # The operation context checks both the approved digest and the
            # grant after persistence and serialization, before returning.

    @contextmanager
    def review_source(
        self, saved: SnapshotWorkspaceSummary, budget: ReadBudget
    ) -> Iterator[None]:
        """Fence the workspace revision check with live schema authority."""
        with self._inspect(saved.binding, budget, review=True) as live:
            if saved.fingerprint != live.fingerprint:
                raise WorkingError("working_stale")
            yield

    def open(
        self, connection_id: str, revision: int, generation: int | None, budget: ReadBudget
    ) -> str:
        budget.check()
        binding, name = self.connections.workspace_profile(
            self.actor, connection_id
        )
        budget.check()
        if binding.identity.revision != revision:
            raise TargetChangedError()
        if binding.identity.resource.generation != generation:
            raise SnapshotError("snapshot_stale")

        def authorize(current: TargetBinding) -> None:
            budget.check()
            binding.require_current(current)
            self.authorize(current)
            budget.check()

        with self._inspect(binding, budget) as catalog:
            source = dialect(catalog.engine, catalog.version).dump_schema(catalog)
            # Serialize publication with the profile deletion dependency check.
            with self.connections.guard_file_reference(binding, budget):
                saved = self.store.create_snapshot(
                    self.actor,
                    name=name,
                    binding=binding,
                    catalog_json=source,
                    authorize=authorize,
                    check=budget.check,
                )
            binding.require_current(saved.binding)
            if saved.fingerprint != catalog.fingerprint:
                raise TargetChangedError()
            return self._document(saved)

    def load_catalog(
        self,
        workspace_id: str,
        *,
        observe: Callable[[TargetBinding], None] | None = None,
    ) -> tuple[SnapshotWorkspace, SchemaModel]:
        """Load only the owner's original, validated document under its saved grant."""

        def authorize(binding: TargetBinding) -> None:
            # Associate a pending read with its saved target before a grant
            # lookup can wait or fail. Observation never replaces authorization.
            if observe is not None:
                if not valid_snapshot_binding(self.actor, binding):
                    raise WorkspaceNotFoundError("Snapshot workspace was not found")
                observe(binding)
            self.authorize(binding)

        saved = self.store.get_snapshot(self.actor, workspace_id, authorize=authorize)
        if saved.id != workspace_id or not valid_diagram_binding(
            self.actor, saved.binding
        ):
            raise WorkspaceNotFoundError("Snapshot workspace was not found")
        catalog = _validated_catalog(
            saved.binding, saved.catalog_json, saved.fingerprint
        )
        self.authorize(saved.binding)
        return saved, catalog

    def _document(
        self, saved: SnapshotWorkspace, catalog: SchemaModel | None = None
    ) -> str:
        if catalog is None:
            catalog = _validated_catalog(
                saved.binding, saved.catalog_json, saved.fingerprint
            )
        document = SnapshotDiagram(
            workspace=_summary(saved),
            tables=saved.tables,
            catalog=DiagramCatalog.model_validate(
                dialect(catalog.engine, catalog.version).schema_document(catalog)
            ),
        ).model_dump_json(by_alias=True)
        self.authorize(saved.binding)
        return document

    def get(self, workspace_id: str) -> str:
        return self._document(*self.load_catalog(workspace_id))

    def layout(self, workspace_id: str, request: SnapshotLayoutUpdate) -> str:
        # Validate the immutable source before mutating even presentation state.
        saved, catalog = self.load_catalog(workspace_id)
        updated = self.store.update_snapshot_layout(
            self.actor, workspace_id, request, authorize=self.authorize
        )
        if (
            updated.binding != saved.binding
            or updated.fingerprint != saved.fingerprint
            or updated.catalog_json != saved.catalog_json
        ):
            raise TargetChangedError()
        return self._document(updated, catalog)

    def compare(self, workspace_id: str, budget: ReadBudget) -> SnapshotComparison:
        budget.check()
        saved, _ = self.load_catalog(workspace_id)
        budget.check()
        state: Literal["retired", "unavailable"] = "unavailable"
        try:
            with self._inspect(saved.binding, budget) as live:
                return SnapshotComparison(
                    state="current"
                    if saved.fingerprint == live.fingerprint
                    else "changed",
                    saved_fingerprint=saved.fingerprint,
                    live_fingerprint=live.fingerprint,
                )
        except BackendUnavailableError:
            pass
        except WorkingError as error:
            if error.code in {"working_denied", "working_cancelled", "working_timeout"}:
                raise
        except (SnapshotError, SnapshotReadError) as error:
            if error.code in {
                "snapshot_denied",
                "snapshot_cancelled",
                "snapshot_timeout",
            }:
                raise
            if error.code == "snapshot_stale":
                state = "retired"
        # Live failure must never turn a revoked grant into an offline disclosure.
        self.authorize(saved.binding)
        budget.check()
        return SnapshotComparison(state=state, saved_fingerprint=saved.fingerprint)
