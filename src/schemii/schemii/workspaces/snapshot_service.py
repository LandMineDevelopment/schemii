"""Granted managed-file diagrams. Only newly inspected sources can be saved."""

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
from schemii.common.backends.registry import dialect, file_namespace
from schemii.common.backends.schema import SchemaModel
from schemii.common.connections.models import ManagedProfile, is_sqlite_id
from schemii.common.connections.operations import TargetBinding, TargetChangedError, TargetPermissions
from schemii.common.connections.service import ProductConnectionAccess

from .snapshot_models import (
    SnapshotLayoutUpdate,
    SnapshotTablePosition,
    SnapshotWorkspace,
    SnapshotWorkspaceSummary,
    catalog_evidence,
    supports_snapshot_design,
    valid_diagram_binding,
    valid_diagram_catalog,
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
    backend: str
    database: str
    namespace: str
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
    backend: str
    database: str
    namespace: str
    generation: Generation | None
    mode: Mode
    fingerprint: str
    updated_at: datetime


class SnapshotInventory(ApiModel):
    enabled: bool
    profiles: list[SnapshotProfile]
    workspaces: list[GrantedDiagram | RevokedDiagram]


class DiagramCatalog(ApiModel):
    """Canvas facts and optional legacy inspector fields, without private evidence."""

    version: Literal[1]
    namespace: str
    objects: tuple[dict[str, object], ...]
    relationships: tuple[dict[str, object], ...]
    warnings: tuple[str, ...]
    fingerprint: str


class SnapshotDiagram(ApiModel):
    workspace: GrantedDiagram
    tables: tuple[SnapshotTablePosition, ...]
    catalog: DiagramCatalog
    can_design: bool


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
        backend=identity.resource.backend,
        database=str(identity.resource.parts[0]),
        namespace=file_namespace(identity.resource.backend),
        generation=str(generation) if generation is not None else None,
        mode="read_write" if identity.role == "working" else "read_only",
        fingerprint=saved.fingerprint,
        updated_at=saved.updated_at,
    )


def _validated_catalog(
    binding: TargetBinding, document: str, fingerprint: str
) -> SchemaModel:
    try:
        return catalog_evidence(binding, document, fingerprint)
    except (ValueError, KeyError, TypeError, RecursionError):
        raise WorkspaceStorageUnavailableError("Invalid snapshot catalog") from None


def _public_catalog(catalog: SchemaModel) -> DiagramCatalog:
    """Project only diagram facts. Never forward a generic provider's document."""
    public = catalog.model_dump(
        mode="json",
        by_alias=True,
        include={
            "version": True,
            "namespace": True,
            "fingerprint": True,
            "warnings": True,
            "objects": {
                "__all__": {
                    "namespace": True,
                    "kind": True,
                    "name": True,
                    "columns": {
                        "__all__": {"name", "ordinal", "data_type", "nullable"}
                    },
                    "primary_key": {"name", "columns"},
                    "unique_constraints": {"__all__": {"name", "columns"}},
                    "warnings": True,
                }
            },
            "relationships": {
                "__all__": {
                    "name",
                    "source_namespace",
                    "source_table",
                    "source_columns",
                    "target_namespace",
                    "target_table",
                    "target_columns",
                }
            },
        },
    )
    for item, facts in zip(public["objects"], catalog.objects, strict=True):
        item["browsable"] = facts.browsable is True

    if catalog.identity is not None and is_sqlite_id(catalog.identity.profile_id):
        # Only the legacy codec has an identity-free native inspector contract.
        # Add canvas facts in place, preserving unavailable columns as null.
        codec = dialect(catalog.engine, catalog.version)
        native = codec.schema_document(catalog)["objects"]
        if not isinstance(native, list):
            raise WorkspaceStorageUnavailableError("Invalid snapshot catalog")
        for item, projected in zip(native, public["objects"], strict=True):
            if item["columns"] is not None:
                for column, fields in zip(
                    item["columns"], projected["columns"], strict=True
                ):
                    column.update(fields)
            item.update(projected, columns=item["columns"])
        public["objects"] = native
    return DiagramCatalog.model_validate(public)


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
            if isinstance(profile, ManagedProfile)
        }
        return SnapshotInventory(
            enabled=enabled,
            profiles=[
                SnapshotProfile(
                    id=item.profile.id,
                    name=item.profile.name,
                    revision=item.profile.revision,
                    backend=item.profile.backend,
                    database=item.database,
                    namespace=item.namespace,
                    generation=item.generation,
                    mode=item.mode,
                    can_review=item.can_review,
                )
                for item in choices
                if isinstance(item.profile, ManagedProfile)
                and item.mode != "server"
                and item.namespace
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

    def authorize(
        self, binding: TargetBinding, permissions: TargetPermissions | None = None
    ) -> None:
        """Store callback. Never acquire a file or a second target lock here."""
        if not valid_diagram_binding(self.actor, binding):
            raise WorkspaceNotFoundError("Snapshot workspace was not found")
        self.connections.workspace_profile(
            self.actor, binding.identity.profile_id, expected=binding, expected_permissions=permissions
        )

    @contextmanager
    def _inspect(
        self,
        binding: TargetBinding,
        namespace: str,
        budget: ReadBudget,
        *,
        review: bool = False,
    ) -> Iterator[SchemaModel]:
        if not valid_diagram_binding(self.actor, binding):
            raise TargetChangedError()
        if review and binding.identity.role != "working":
            raise WorkspaceNotFoundError("Working design was not found")
        resource = binding.identity.resource
        if namespace != file_namespace(resource.backend):
            raise TargetChangedError()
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
            binding.require_current(target.binding)
            if target.operation is not TargetOperation.INSPECT_CATALOG:
                raise TargetChangedError()
            with target.adapter.session(namespace) as session:
                catalog = session.inspect_catalog()
            if (
                not valid_diagram_catalog(binding, catalog, namespace)
                or catalog.identity != target.adapter.identity
                or catalog.database != target.adapter.database
            ):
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
        namespace = file_namespace(saved.binding.identity.resource.backend)
        with self._inspect(saved.binding, namespace, budget, review=True) as live:
            if saved.fingerprint != live.fingerprint:
                raise WorkingError("working_stale")
            yield

    def open(
        self,
        connection_id: str,
        revision: int,
        generation: int | None,
        budget: ReadBudget,
    ) -> str:
        budget.check()
        binding, name, namespace = self.connections.workspace_profile(
            self.actor, connection_id
        )
        budget.check()
        if (
            binding.identity.profile_id != connection_id
            or type(revision) is not int
            or binding.identity.revision != revision
        ):
            raise TargetChangedError()
        if (
            generation is not None and type(generation) is not int
        ) or binding.identity.resource.generation != generation:
            raise SnapshotError("snapshot_stale")

        def authorize(current: TargetBinding) -> None:
            budget.check()
            binding.require_current(current)
            self.authorize(current)
            budget.check()

        with self._inspect(binding, namespace, budget) as catalog:
            try:
                source = dialect(catalog.engine, catalog.version).dump_schema(catalog)
            except (ValueError, KeyError, TypeError, RecursionError):
                raise TargetChangedError() from None
            # Serialize publication with the profile deletion dependency check.
            with self.connections.guard_file_reference(binding, budget):
                saved = self.store.create_snapshot(
                    self.actor,
                    name=name,
                    binding=binding,
                    expected_fingerprint=catalog.fingerprint,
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
            catalog=_public_catalog(catalog),
            can_design=supports_snapshot_design(saved.binding),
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
        saved, catalog = self.load_catalog(workspace_id)
        budget.check()
        state: Literal["retired", "unavailable"] = "unavailable"
        try:
            with self._inspect(saved.binding, catalog.namespace, budget) as live:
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
