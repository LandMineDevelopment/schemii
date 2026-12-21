"""Authorize, validate and version desired schemas without opening a target."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Literal

from pydantic import ConfigDict, Field

from schemii.common.api.models import ApiModel
from schemii.common.auth.sessions import WriteSession
from schemii.common.connections.operations import TargetBinding
from schemii.common.sqlite.catalog import SQLiteCatalog
from schemii.common.sqlite.reader import ReadBudget, _MAX_ROWS
from schemii.schemii.workspaces.snapshot_design import SnapshotDesignState
from schemii.schemii.workspaces.snapshot_models import (
    SnapshotWorkspace,
    SnapshotWorkspaceSummary,
    valid_snapshot_binding,
)
from schemii.schemii.workspaces.snapshot_service import (
    Revision,
    SnapshotWorkspaceService,
    _validated_catalog,
)
from schemii.schemii.workspaces.store import (
    WorkspaceConflictError,
    WorkspaceNotFoundError,
    WorkspaceStorageUnavailableError,
)

from .sqlite_definitions import SQLiteDefinition, SQLiteDesignError, SQLiteEdit
from .sqlite_document import (
    SQLiteDesignDocument,
    edit_sqlite_document,
    sqlite_document_from_catalog,
)
from .sqlite_export import export_sqlite_json, export_sqlite_sql
from .sqlite_validation import validate_sqlite_definitions

# These are the only diagnostics crossing from scratch validation to the wire.
_REASONS = frozenset(
    """
    protected_schema virtual_table_uninspected possible_shadow_table
    view_columns_unavailable table_flags_unavailable unresolved_foreign_key
    internal_table internal_object unknown_metadata definition_unavailable
    columns_unavailable table_metadata_unavailable index_metadata_unavailable
    ambiguous_index automatic_index automatic_sequence invalid_definition
    invalid_document invalid_catalog protected_object
    definition_identity unsupported_definition unresolved_dependency unknown_object
    duplicate_edit incomplete_definition object_set_changed identity_mismatch
    unintended_change positional_dependency definition_mismatch recreation_mismatch snapshot_cancelled
    snapshot_timeout snapshot_busy sqlite_unavailable snapshot_limit
    """.split()
)


def public_reason(code: str) -> str:
    return code if code in _REASONS else "invalid_definition"


class SQLiteDesignUpdate(ApiModel):
    model_config = ConfigDict(validate_by_name=False, populate_by_name=False)

    expected_revision: Revision
    source_fingerprint: str = Field(strict=True, pattern="^[0-9a-f]{64}$")
    edits: list[SQLiteEdit] = Field(min_length=1, max_length=_MAX_ROWS, repr=False)


class ObjectEligibility(ApiModel):
    ordinal: int
    role: Literal["definition", "auxiliary", "protected"]
    reason: str | None
    editable: bool


class SQLiteDesignView(ApiModel):
    workspace_id: str
    revision: Revision
    source_fingerprint: str
    saved: bool
    document: SQLiteDesignDocument = Field(repr=False)
    eligibility: tuple[ObjectEligibility, ...]
    can_edit: bool
    can_export_sql: bool
    unavailable_reason: str | None
    unavailable_ordinal: int | None


@dataclass(frozen=True)
class DesignDelivery:
    expected: SnapshotWorkspaceSummary = field(repr=False)
    body: str = field(repr=False)


def _identities(document: SQLiteDesignDocument) -> list[tuple[str, str, str]]:
    # definitions() rejects unknown coverage, including schema-level warnings.
    # Key edits can add or remove generated indexes and sqlite_sequence.
    return [(obj.kind, obj.name, obj.table_name) for obj in document.definitions()]


def _document(state: SnapshotDesignState) -> SQLiteDesignDocument:
    saved = state.workspace
    catalog = _validated_catalog(saved.binding, saved.catalog_json, saved.fingerprint)
    try:
        source = sqlite_document_from_catalog(catalog)
        if state.design_json is None:
            return source
        desired = SQLiteDesignDocument.model_validate_json(state.design_json)
        if export_sqlite_json(desired) != state.design_json:
            raise ValueError
        if source != desired and _identities(source) != _identities(desired):
            raise ValueError
        return desired
    except (ValueError, RecursionError, TypeError):
        raise WorkspaceStorageUnavailableError("Invalid saved SQLite design") from None


def _view(
    state: SnapshotDesignState,
    document: SQLiteDesignDocument,
    reason: str | None,
    ordinal: int | None = None,
) -> DesignDelivery:
    entries = tuple(
        ObjectEligibility(
            ordinal=entry.ordinal,
            role=entry.role,
            reason=public_reason(entry.reason) if entry.reason is not None else None,
            editable=entry.editable,
        )
        for entry in document.eligibility
    )
    saved = state.workspace
    result = SQLiteDesignView(
        workspace_id=saved.id,
        revision=saved.revision,
        source_fingerprint=saved.fingerprint,
        saved=state.design_json is not None,
        document=document,
        eligibility=entries,
        can_edit=reason is None and any(item.editable for item in entries),
        can_export_sql=reason is None,
        unavailable_reason=reason,
        unavailable_ordinal=ordinal,
    )
    return DesignDelivery(saved.summary(), result.model_dump_json(by_alias=True))


@dataclass(frozen=True)
class SQLiteDesignService:
    workspaces: SnapshotWorkspaceService
    workspace_id: str
    session: Callable[[], None] = field(repr=False)
    budget: ReadBudget
    writer_session: WriteSession = field(repr=False)

    def _authorize(self, binding: TargetBinding) -> None:
        self.budget.check()
        self.workspaces.authorize(binding)
        self.session()
        self.budget.check()

    def confirm(self, expected: SnapshotWorkspaceSummary) -> None:
        """Check the owner, original grant and shared revision after each wait."""
        self.budget.check()
        current = self.workspaces.store.get_snapshot_summary(
            self.workspaces.actor, self.workspace_id
        )
        if (
            current.id != self.workspace_id
            or current.binding != expected.binding
            or current.fingerprint != expected.fingerprint
        ):
            raise WorkspaceNotFoundError("Snapshot workspace was not found")
        self._authorize(current.binding)
        if current.revision != expected.revision:
            raise WorkspaceConflictError(current.revision)

    def _load(self, revision: int | None = None) -> SnapshotDesignState:
        self.budget.check()
        self.session()
        state = self.workspaces.store.get_snapshot_design(
            self.workspaces.actor,
            self.workspace_id,
            authorize=self._authorize,
            check=self.budget.check,
        )
        saved = state.workspace
        if saved.id != self.workspace_id or not valid_snapshot_binding(
            self.workspaces.actor, saved.binding
        ):
            raise WorkspaceNotFoundError("Snapshot workspace was not found")
        self.budget.check()
        if revision is not None and revision != saved.revision:
            raise WorkspaceConflictError(saved.revision)
        return state

    def _validate(self, definitions: tuple[SQLiteDefinition, ...]) -> SQLiteCatalog:
        self.budget.check()
        return validate_sqlite_definitions(definitions, budget=self.budget)

    def _sql(self, document: SQLiteDesignDocument) -> str:
        self.budget.check()
        return export_sqlite_sql(document, validate=self._validate)

    def get(self) -> DesignDelivery:
        state = self._load()
        document = _document(state)
        try:
            self._sql(document)
        except SQLiteDesignError as error:
            self.budget.check()
            if error.code in {
                "snapshot_timeout",
                "snapshot_cancelled",
                "snapshot_busy",
            }:
                raise
            ordinal = error.ordinal
            if type(ordinal) is not int or not 0 <= ordinal < len(document.objects):
                ordinal = None
            return _view(state, document, public_reason(error.code), ordinal)
        return _view(state, document, None)

    def export(self, revision: int, *, sql: bool) -> DesignDelivery:
        state = self._load(revision)
        document = _document(state)
        try:
            body = self._sql(document) if sql else export_sqlite_json(document)
        except SQLiteDesignError:
            self.confirm(state.workspace)
            raise
        return DesignDelivery(state.workspace.summary(), body)

    def save(self, request: SQLiteDesignUpdate) -> DesignDelivery:
        state = self._load(request.expected_revision)
        saved = state.workspace
        if saved.fingerprint != request.source_fingerprint:
            raise WorkspaceConflictError(saved.revision)
        current = _document(state)
        try:
            # A direct PUT has the same coverage and runtime gate as the editor.
            self._sql(current)
            desired = edit_sqlite_document(
                current, tuple(request.edits), validate=self._validate
            )
            self._sql(desired)
            encoded = export_sqlite_json(desired)
            if len(encoded.encode()) > 16 * 1024 * 1024:
                raise SQLiteDesignError("snapshot_limit")
        except SQLiteDesignError:
            self.confirm(saved)
            raise
        self.confirm(saved)
        updated = self.workspaces.store.save_snapshot_design(
            self.workspaces.actor,
            self.workspace_id,
            expected_revision=saved.revision,
            binding=saved.binding,
            source_fingerprint=saved.fingerprint,
            design_json=encoded,
            session=self.writer_session,
            authorize=self._authorize,
            check=self.budget.check,
        )
        self.budget.check()
        _verify_save(saved, updated, encoded)
        return _view(updated, desired, None)


def _verify_save(
    saved: SnapshotWorkspace, updated: SnapshotDesignState, encoded: str
) -> None:
    current = updated.workspace
    if (
        current.id != saved.id
        or current.revision != saved.revision + 1
        or current.binding != saved.binding
        or current.fingerprint != saved.fingerprint
        or current.catalog_json != saved.catalog_json
        or current.tables != saved.tables
        or updated.design_json != encoded
    ):
        raise WorkspaceStorageUnavailableError("Invalid SQLite design update")
