"""Validated owner-scoped desired-design persistence boundary."""

from __future__ import annotations

import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable, Protocol, runtime_checkable

from schemii.common.backends.design import DesignValidationError, SchemiiDesignContent, design_fingerprint
from schemii.common.backends.registry import design_dialect
from schemii.common.errors import MetadataStorageUnavailableError
from schemii.common.json_delta import json_delta

from .service import DesignService
from .history import design_change_summary
from .history_retention import history_target_index, retained_history_entries
from .models import (
    DesignHistoryAction,
    DesignHistoryBaseline,
    DesignHistoryState,
    DesignWorkspaceSnapshot,
    SchemiiDesign,
    SchemiiDesignLayout,
    SchemiiDesignLayoutContent,
    SchemiiDesignLayoutReplace,
    SchemiiDesignReplace,
)


EMPTY_DESIGN_CONTENT = SchemiiDesignContent()


class DesignRepositoryError(RuntimeError):
    """Base error for desired-design persistence."""


class DesignConflictError(DesignRepositoryError):
    """Semantic desired state changed after it was read."""

    def __init__(self, current_revision: int) -> None:
        self.current_revision = current_revision
        super().__init__("The saved schema design changed in another request")


class DesignWorkspaceNotFoundError(DesignRepositoryError):
    """The owner-scoped workspace for this design no longer exists."""


class DesignLayoutConflictError(DesignRepositoryError):
    """Visual state or its semantic design changed after it was read."""

    def __init__(self, current_layout_revision: int, current_design_revision: int) -> None:
        self.current_layout_revision = current_layout_revision
        self.current_design_revision = current_design_revision
        super().__init__("The saved schema layout changed in another request")


class DesignHistoryBoundaryError(DesignRepositoryError):
    """The requested undo or redo direction has no retained action."""

    def __init__(self, action: str) -> None:
        self.action = action
        super().__init__(f"There is nothing to {action} in this design")


class DesignMutationBlockedError(DesignRepositoryError):
    """A target migration currently owns the workspace mutation boundary."""

    def __init__(self) -> None:
        super().__init__("Finish or reconcile the active migration before changing this design")


class DesignStorageUnavailableError(
    DesignRepositoryError,
    MetadataStorageUnavailableError,
):
    """Durable desired-design metadata cannot currently be used."""


def design_object_ids(content: SchemiiDesignContent) -> dict[str, str]:
    ids = {table.id: "tables" for table in content.tables}
    ids.update({view.id: "views" for view in content.views})
    return ids


@runtime_checkable
class DesignRepository(Protocol):
    def initialize(
        self,
        owner_id: str,
        workspace_id: str,
        content: SchemiiDesignContent,
        layout: SchemiiDesignLayoutContent,
    ) -> tuple[SchemiiDesign, SchemiiDesignLayout]: ...

    def get(self, owner_id: str, workspace_id: str) -> SchemiiDesign: ...

    def replace(
        self,
        owner_id: str,
        workspace_id: str,
        request: SchemiiDesignReplace,
        *,
        operation_kind: str = "edit",
        expected_baseline_id: str | None = None,
    ) -> SchemiiDesign: ...

    def history_state(
        self,
        owner_id: str,
        workspace_id: str,
        baseline: DesignHistoryBaseline,
    ) -> DesignHistoryState: ...

    def snapshot(
        self,
        owner_id: str,
        workspace_id: str,
        baseline: DesignHistoryBaseline,
    ) -> DesignWorkspaceSnapshot: ...

    def undo(
        self,
        owner_id: str,
        workspace_id: str,
        expected_design_revision: int,
    ) -> SchemiiDesign: ...

    def redo(
        self,
        owner_id: str,
        workspace_id: str,
        expected_design_revision: int,
    ) -> SchemiiDesign: ...

    def initial_content(self, owner_id: str, workspace_id: str) -> tuple[int, SchemiiDesignContent]: ...

    def get_layout(self, owner_id: str, workspace_id: str) -> SchemiiDesignLayout: ...

    def replace_layout(
        self,
        owner_id: str,
        workspace_id: str,
        request: SchemiiDesignLayoutReplace,
    ) -> SchemiiDesignLayout: ...


class InMemoryDesignRepository:
    """Thread-safe desired-design adapter for isolated application tests."""

    def __init__(self, *, history_action_limit: int = 100) -> None:
        if history_action_limit < 1:
            raise ValueError("history_action_limit must be positive")
        self._designs: dict[tuple[str, str], SchemiiDesign] = {}
        self._layouts: dict[tuple[str, str], SchemiiDesignLayout] = {}
        self._history: dict[tuple[str, str], dict[int, _MemoryHistoryEntry]] = {}
        self._history_state: dict[tuple[str, str], tuple[int, int]] = {}
        self._position_memory: dict[tuple[str, str], dict[str, Any]] = {}
        self._next_history_id = 1
        self._history_action_limit = history_action_limit
        self._mutation_guard: Any = None
        self._lock = threading.RLock()

    def set_mutation_guard(self, guard: Any) -> None:
        self._mutation_guard = guard

    def initialize(
        self,
        owner_id: str,
        workspace_id: str,
        content: SchemiiDesignContent,
        layout: SchemiiDesignLayoutContent,
    ) -> tuple[SchemiiDesign, SchemiiDesignLayout]:
        """Create the first design revision; an existing design is never replaced."""

        design_dialect({}).validate_design(content)
        allowed = design_object_ids(content)
        for position in layout.objects:
            if allowed.get(position.object_id) != position.layer:
                raise DesignValidationError(
                    "Initial layout positions must reference imported design objects",
                    details={"objectId": position.object_id, "layer": position.layer},
                )
        key = (owner_id, workspace_id)
        with self._lock:
            current = self._designs.get(key)
            if current is not None:
                raise DesignConflictError(current.revision)
            design = SchemiiDesign(
                workspace_id=workspace_id,
                revision=1,
                content=content.model_copy(deep=True),
                fingerprint=design_fingerprint(content),
            )
            saved_layout = SchemiiDesignLayout(
                workspace_id=workspace_id,
                revision=1,
                design_revision=1,
                content=layout.model_copy(deep=True),
            )
            self._designs[key] = design
            self._layouts[key] = saved_layout
            entry = self._new_history_entry(
                key,
                parent_id=None,
                source_design_revision=design.revision,
                operation_kind="initial",
                operation_group_id=None,
                content=design.content,
            )
            self._history_state[key] = (entry.id, entry.id)
            self._position_memory[key] = {
                position.object_id: position.model_copy(deep=True)
                for position in saved_layout.content.objects
            }
            return design.model_copy(deep=True), saved_layout.model_copy(deep=True)

    def discard_initialization(self, owner_id: str, workspace_id: str) -> None:
        """Remove every process-local child created for a rolled-back workspace."""

        key = (owner_id, workspace_id)
        with self._lock:
            self._designs.pop(key, None)
            self._layouts.pop(key, None)
            self._history.pop(key, None)
            self._history_state.pop(key, None)
            self._position_memory.pop(key, None)

    def get(self, owner_id: str, workspace_id: str) -> SchemiiDesign:
        with self._lock:
            return self._design(owner_id, workspace_id).model_copy(deep=True)

    def replace(
        self,
        owner_id: str,
        workspace_id: str,
        request: SchemiiDesignReplace,
        *,
        operation_kind: str = "edit",
        expected_baseline_id: str | None = None,
    ) -> SchemiiDesign:
        del expected_baseline_id
        with self._lock:
            self._guard_mutation(owner_id, workspace_id, operation_kind)
            current = self._design(owner_id, workspace_id)
            self._ensure_history(owner_id, workspace_id, current)
            if current.revision != request.expected_design_revision:
                raise DesignConflictError(current.revision)
            updated = DesignService.authored(current.content).edit(request.content)
            fingerprint = design_fingerprint(updated)
            if operation_kind == "edit" and current.fingerprint == fingerprint:
                return current.model_copy(deep=True)
            revised = SchemiiDesign(
                workspace_id=workspace_id,
                revision=current.revision + 1,
                content=updated.model_copy(deep=True),
                fingerprint=fingerprint,
            )
            self._designs[(owner_id, workspace_id)] = revised
            key = (owner_id, workspace_id)
            cursor_id, _ = self._history_state[key]
            entry = self._new_history_entry(
                key,
                parent_id=cursor_id,
                source_design_revision=revised.revision,
                operation_kind=operation_kind,
                operation_group_id=request.history_group_id,
                content=revised.content,
            )
            self._history_state[key] = (entry.id, entry.id)
            self._prune_history(key)
            self._advance_layout(owner_id, workspace_id, revised)
            return revised.model_copy(deep=True)

    def history_state(
        self,
        owner_id: str,
        workspace_id: str,
        baseline: DesignHistoryBaseline,
    ) -> DesignHistoryState:
        with self._lock:
            design = self._design(owner_id, workspace_id)
            self._ensure_history(owner_id, workspace_id, design)
            entries, cursor_index = self._active_chain(owner_id, workspace_id)
            return _history_state(design, entries, cursor_index, baseline)

    def snapshot(
        self,
        owner_id: str,
        workspace_id: str,
        baseline: DesignHistoryBaseline,
    ) -> DesignWorkspaceSnapshot:
        """Read every canonical design surface under one repository lock."""

        with self._lock:
            design = self._design(owner_id, workspace_id)
            self._ensure_history(owner_id, workspace_id, design)
            entries, cursor_index = self._active_chain(owner_id, workspace_id)
            layout = self._layout(owner_id, workspace_id, design.revision)
            return DesignWorkspaceSnapshot(
                design=design.model_copy(deep=True),
                layout=layout.model_copy(deep=True),
                history=_history_state(design, entries, cursor_index, baseline),
            )

    def undo(self, owner_id: str, workspace_id: str, expected_design_revision: int) -> SchemiiDesign:
        return self._move_history(owner_id, workspace_id, expected_design_revision, "undo")

    def redo(self, owner_id: str, workspace_id: str, expected_design_revision: int) -> SchemiiDesign:
        return self._move_history(owner_id, workspace_id, expected_design_revision, "redo")

    def initial_content(self, owner_id: str, workspace_id: str) -> tuple[int, SchemiiDesignContent]:
        with self._lock:
            design = self._design(owner_id, workspace_id)
            self._ensure_history(owner_id, workspace_id, design)
            entries = self._history[(owner_id, workspace_id)]
            root = next(entry for entry in entries.values() if entry.parent_id is None)
            return root.source_design_revision, root.content.model_copy(deep=True)

    def get_layout(self, owner_id: str, workspace_id: str) -> SchemiiDesignLayout:
        with self._lock:
            design = self._design(owner_id, workspace_id)
            return self._layout(owner_id, workspace_id, design.revision).model_copy(deep=True)

    def replace_layout(
        self,
        owner_id: str,
        workspace_id: str,
        request: SchemiiDesignLayoutReplace,
    ) -> SchemiiDesignLayout:
        with self._lock:
            design = self._design(owner_id, workspace_id)
            current = self._layout(owner_id, workspace_id, design.revision)
            if (
                current.revision != request.expected_layout_revision
                or design.revision != request.expected_design_revision
            ):
                raise DesignLayoutConflictError(current.revision, design.revision)
            allowed = design_object_ids(design.content)
            for position in request.content.objects:
                if allowed.get(position.object_id) != position.layer:
                    raise DesignValidationError(
                        "Layout positions must reference a design object on its correct layer",
                        details={"objectId": position.object_id, "layer": position.layer},
                    )
            revised = SchemiiDesignLayout(
                workspace_id=workspace_id,
                revision=current.revision + 1,
                design_revision=design.revision,
                content=request.content.model_copy(deep=True),
            )
            self._layouts[(owner_id, workspace_id)] = revised
            memory = self._position_memory.setdefault((owner_id, workspace_id), {})
            for position in revised.content.objects:
                memory[position.object_id] = position.model_copy(deep=True)
            return revised.model_copy(deep=True)

    def _design(self, owner_id: str, workspace_id: str) -> SchemiiDesign:
        return self._designs.get((owner_id, workspace_id)) or SchemiiDesign(
            workspace_id=workspace_id,
            revision=0,
            content=EMPTY_DESIGN_CONTENT.model_copy(deep=True),
            fingerprint=design_fingerprint(EMPTY_DESIGN_CONTENT),
        )

    def _layout(
        self,
        owner_id: str,
        workspace_id: str,
        design_revision: int,
    ) -> SchemiiDesignLayout:
        return self._layouts.get((owner_id, workspace_id)) or SchemiiDesignLayout(
            workspace_id=workspace_id,
            revision=0,
            design_revision=design_revision,
            content=SchemiiDesignLayoutContent(),
        )

    def _advance_layout(
        self,
        owner_id: str,
        workspace_id: str,
        design: SchemiiDesign,
    ) -> None:
        current = self._layout(owner_id, workspace_id, design.revision - 1)
        allowed = design_object_ids(design.content)
        objects = [
            position
            for position in current.content.objects
            if allowed.get(position.object_id) == position.layer
        ]
        retained_ids = {position.object_id for position in objects}
        for object_id, position in self._position_memory.get((owner_id, workspace_id), {}).items():
            if object_id not in retained_ids and allowed.get(object_id) == position.layer:
                objects.append(position.model_copy(deep=True))
        self._layouts[(owner_id, workspace_id)] = SchemiiDesignLayout(
            workspace_id=workspace_id,
            revision=current.revision + 1,
            design_revision=design.revision,
            content=SchemiiDesignLayoutContent(objects=objects),
        )

    def _guard_mutation(self, owner_id: str, workspace_id: str, operation_kind: str) -> None:
        if operation_kind != "checkpoint" and self._mutation_guard and self._mutation_guard(owner_id, workspace_id):
            raise DesignMutationBlockedError()

    def _ensure_history(self, owner_id: str, workspace_id: str, design: SchemiiDesign) -> None:
        key = (owner_id, workspace_id)
        if key in self._history_state:
            return
        entry = self._new_history_entry(
            key,
            parent_id=None,
            source_design_revision=design.revision,
            operation_kind="initial",
            operation_group_id=None,
            content=design.content,
        )
        self._history_state[key] = (entry.id, entry.id)
        self._position_memory.setdefault(key, {})

    def _new_history_entry(
        self,
        key: tuple[str, str],
        *,
        parent_id: int | None,
        source_design_revision: int,
        operation_kind: str,
        operation_group_id: str | None,
        content: SchemiiDesignContent,
    ) -> "_MemoryHistoryEntry":
        entry = _MemoryHistoryEntry(
            id=self._next_history_id,
            parent_id=parent_id,
            source_design_revision=source_design_revision,
            operation_kind=operation_kind,
            operation_group_id=operation_group_id,
            content=content.model_copy(deep=True),
            created_at=datetime.now(timezone.utc),
        )
        self._next_history_id += 1
        self._history.setdefault(key, {})[entry.id] = entry
        return entry

    def _prune_history(self, key: tuple[str, str]) -> None:
        entries, _ = self._active_chain(*key)
        retained = retained_history_entries(entries, self._history_action_limit)
        previous_id: int | None = None
        compacted: dict[int, _MemoryHistoryEntry] = {}
        for entry in retained:
            kept = _MemoryHistoryEntry(
                id=entry.id,
                parent_id=previous_id,
                source_design_revision=entry.source_design_revision,
                operation_kind=entry.operation_kind,
                operation_group_id=entry.operation_group_id,
                content=entry.content,
                created_at=entry.created_at,
            )
            compacted[kept.id] = kept
            previous_id = kept.id
        self._history[key] = compacted

    def _active_chain(self, owner_id: str, workspace_id: str) -> tuple[list["_MemoryHistoryEntry"], int]:
        key = (owner_id, workspace_id)
        cursor_id, tip_id = self._history_state[key]
        by_id = self._history[key]
        chain: list[_MemoryHistoryEntry] = []
        current: int | None = tip_id
        while current is not None:
            entry = by_id[current]
            chain.append(entry)
            current = entry.parent_id
        chain.reverse()
        return chain, next(index for index, entry in enumerate(chain) if entry.id == cursor_id)

    def _move_history(
        self,
        owner_id: str,
        workspace_id: str,
        expected_design_revision: int,
        action: str,
    ) -> SchemiiDesign:
        with self._lock:
            self._guard_mutation(owner_id, workspace_id, "edit")
            current = self._design(owner_id, workspace_id)
            if current.revision != expected_design_revision:
                raise DesignConflictError(current.revision)
            self._ensure_history(owner_id, workspace_id, current)
            entries, cursor_index = self._active_chain(owner_id, workspace_id)
            target_index = history_target_index(entries, cursor_index, action)
            if target_index is None:
                raise DesignHistoryBoundaryError(action)
            target = entries[target_index]
            design_dialect({}).validate_design(target.content)
            revised = SchemiiDesign(
                workspace_id=workspace_id,
                revision=current.revision + 1,
                content=target.content.model_copy(deep=True),
                fingerprint=design_fingerprint(target.content),
            )
            self._designs[(owner_id, workspace_id)] = revised
            _, tip_id = self._history_state[(owner_id, workspace_id)]
            self._history_state[(owner_id, workspace_id)] = (target.id, tip_id)
            self._advance_layout(owner_id, workspace_id, revised)
            return revised.model_copy(deep=True)


@dataclass(frozen=True, slots=True)
class _MemoryHistoryEntry:
    id: int
    parent_id: int | None
    source_design_revision: int
    operation_kind: str
    operation_group_id: str | None
    content: SchemiiDesignContent
    created_at: datetime


def _history_state(
    design: SchemiiDesign,
    entries: list[Any],
    cursor_index: int,
    baseline: DesignHistoryBaseline,
    *,
    load_targets: Callable[[list[int]], dict[int, SchemiiDesignContent]] | None = None,
) -> DesignHistoryState:
    undo_index = history_target_index(entries, cursor_index, "undo")
    redo_index = history_target_index(entries, cursor_index, "redo")
    targets = [entries[index] for index in (undo_index, redo_index) if index is not None]
    contents = (
        load_targets([entry.id for entry in targets])
        if load_targets is not None and targets
        else {entry.id: entry.content for entry in targets}
    )
    # The locked design is the cursor document, even after a revision-advancing undo.
    current = design.content.model_dump(mode="json", by_alias=True) if targets else None
    baseline_index = next(
        (
            index
            for index, entry in enumerate(entries)
            if entry.source_design_revision == baseline.design_revision
        ),
        None,
    )

    def action(target_index: int | None, direction: str) -> DesignHistoryAction | None:
        if target_index is None:
            return None
        target = contents[entries[target_index].id]
        summary = (
            design_change_summary(target, design.content)
            if direction == "undo"
            else design_change_summary(design.content, target)
        )
        crosses = bool(
            baseline_index is not None
            and (
                target_index < baseline_index <= cursor_index
                if direction == "undo"
                else cursor_index < baseline_index <= target_index
            )
        )
        return DesignHistoryAction.model_validate({
            "title": summary.title,
            "change_count": max(1, summary.change_count),
            "crosses_baseline": crosses,
            "delta": json_delta(current, target.model_dump(mode="json", by_alias=True)),
        })

    blocked_reason = None
    if not baseline.complete:
        blocked_reason = "The current PostgreSQL baseline is incomplete and cannot be restored losslessly."
    can_reset = baseline.complete and design.fingerprint != baseline.fingerprint
    return DesignHistoryState(
        design_revision=design.revision,
        can_undo=undo_index is not None,
        can_redo=redo_index is not None,
        undo=action(undo_index, "undo"),
        redo=action(redo_index, "redo"),
        baseline=baseline,
        can_reset_to_baseline=can_reset,
        reset_blocked_reason=blocked_reason,
    )
