"""Durable PostgreSQL adapter for database-independent desired designs."""

from __future__ import annotations

import json
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, Callable, Iterator

from .deletion_impact import validate_design_transition
from .history_retention import history_target_index, prune_postgres_history
from .models import (
    DesignHistoryBaseline,
    DesignHistoryState,
    DesignWorkspaceSnapshot,
    DesignObjectPosition,
    SchemiiDesign,
    SchemiiDesignContent,
    SchemiiDesignLayout,
    SchemiiDesignLayoutContent,
    SchemiiDesignLayoutReplace,
    SchemiiDesignReplace,
)
from .store import (
    DesignConflictError,
    DesignHistoryBoundaryError,
    DesignLayoutConflictError,
    DesignMutationBlockedError,
    DesignRepositoryError,
    DesignStorageUnavailableError,
    DesignValidationError,
    DesignWorkspaceNotFoundError,
    _history_state,
    authored_content_document,
    design_fingerprint,
    design_object_ids,
    validate_design_content,
)


@dataclass(frozen=True, slots=True)
class _HistoryRef:
    id: int
    source_design_revision: int
    operation_group_id: str | None


class PostgresDesignRepository:
    """Persist canonical designs, layout, and durable semantic history."""

    def __init__(
        self,
        connection_factory: Callable[[], Any],
        *,
        history_action_limit: int = 100,
    ) -> None:
        if history_action_limit < 1:
            raise ValueError("history_action_limit must be positive")
        self._connection_factory = connection_factory
        self._history_action_limit = history_action_limit

    def initialize(
        self,
        owner_id: str,
        workspace_id: str,
        content: SchemiiDesignContent,
        layout: SchemiiDesignLayoutContent,
    ) -> tuple[SchemiiDesign, SchemiiDesignLayout]:
        """Replace a pristine root so an import is the workspace starting point."""

        validate_design_content(content)
        self._validate_layout(content, layout, initial=True)
        serialized = self._content_json(content)
        fingerprint = design_fingerprint(content)
        with self._transaction() as connection:
            with connection.cursor() as cursor:
                self._ensure_rows(cursor, owner_id, workspace_id)
                current = self._locked_design_row(cursor, owner_id, workspace_id)
                revision = int(current["revision"])
                if revision != 0:
                    raise DesignConflictError(revision)
                self._ensure_history(cursor, owner_id, workspace_id, current)
                cursor.execute(
                    """
                    UPDATE schemii.workspace_designs
                    SET revision = 1, content = %s::jsonb, fingerprint = %s,
                        updated_at = clock_timestamp()
                    WHERE owner_id = %s AND workspace_id = %s
                    """,
                    (serialized, fingerprint, owner_id, workspace_id),
                )
                cursor.execute(
                    """
                    UPDATE schemii.workspace_design_history_entries AS entry
                    SET source_design_revision = 1, content = %s::jsonb,
                        fingerprint = %s, created_at = clock_timestamp()
                    FROM schemii.workspace_design_history_state AS state
                    WHERE state.owner_id = %s AND state.workspace_id = %s
                      AND entry.id = state.cursor_id AND entry.parent_id IS NULL
                    """,
                    (serialized, fingerprint, owner_id, workspace_id),
                )
                cursor.execute(
                    """
                    UPDATE schemii.workspace_design_layouts
                    SET revision = 1, design_revision = 1, objects = %s::jsonb,
                        updated_at = clock_timestamp()
                    WHERE owner_id = %s AND workspace_id = %s
                    RETURNING revision, design_revision, objects
                    """,
                    (self._layout_json(layout), owner_id, workspace_id),
                )
                layout_row = cursor.fetchone()
                if layout.objects:
                    self._remember_positions(cursor, owner_id, workspace_id)
                design = SchemiiDesign(
                    workspace_id=workspace_id,
                    revision=1,
                    content=content.model_copy(deep=True),
                    fingerprint=fingerprint,
                )
                return design, self._layout(workspace_id, layout_row)

    def get(self, owner_id: str, workspace_id: str) -> SchemiiDesign:
        with self._transaction() as connection:
            with connection.cursor() as cursor:
                self._ensure_rows(cursor, owner_id, workspace_id)
                return self._select_design(cursor, owner_id, workspace_id)

    def replace(
        self,
        owner_id: str,
        workspace_id: str,
        request: SchemiiDesignReplace,
        *,
        operation_kind: str = "edit",
        expected_baseline_id: str | None = None,
    ) -> SchemiiDesign:
        validate_design_content(request.content)
        serialized = self._content_json(request.content)
        fingerprint = design_fingerprint(request.content)
        with self._transaction() as connection:
            with connection.cursor() as cursor:
                self._ensure_rows(cursor, owner_id, workspace_id)
                current_row = self._locked_design_row(cursor, owner_id, workspace_id)
                current_revision = int(current_row["revision"])
                if current_revision != request.expected_design_revision:
                    raise DesignConflictError(current_revision)
                self._guard_mutation(cursor, owner_id, workspace_id, operation_kind)
                current_content = SchemiiDesignContent.model_validate(
                    self._json(current_row["content"])
                )
                if (
                    operation_kind == "edit"
                    and design_fingerprint(current_content) == fingerprint
                ):
                    return SchemiiDesign(
                        workspace_id=workspace_id,
                        revision=current_revision,
                        content=current_content,
                        fingerprint=fingerprint,
                    )
                if expected_baseline_id is not None:
                    self._check_baseline(cursor, owner_id, workspace_id, expected_baseline_id)
                try:
                    validate_design_transition(current_content, request.content)
                except ValueError as error:
                    raise DesignValidationError(
                        str(error), details={"reason": "dependent_object"}
                    ) from error
                self._ensure_history(cursor, owner_id, workspace_id, current_row)
                next_revision = current_revision + 1
                cursor.execute(
                    """
                    UPDATE schemii.workspace_designs
                    SET revision = %s, content = %s::jsonb, fingerprint = %s,
                        updated_at = clock_timestamp()
                    WHERE owner_id = %s AND workspace_id = %s
                    """,
                    (next_revision, serialized, fingerprint, owner_id, workspace_id),
                )
                cursor.execute(
                    """
                    SELECT cursor_id FROM schemii.workspace_design_history_state
                    WHERE owner_id = %s AND workspace_id = %s FOR UPDATE
                    """,
                    (owner_id, workspace_id),
                )
                parent_id = int(cursor.fetchone()["cursor_id"])
                cursor.execute(
                    """
                    INSERT INTO schemii.workspace_design_history_entries (
                        workspace_id, owner_id, parent_id, source_design_revision,
                        operation_kind, operation_group_id, content, fingerprint
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s::jsonb, %s)
                    RETURNING id
                    """,
                    (
                        workspace_id, owner_id, parent_id, next_revision,
                        operation_kind, request.history_group_id, serialized, fingerprint,
                    ),
                )
                entry_id = int(cursor.fetchone()["id"])
                cursor.execute(
                    """
                    UPDATE schemii.workspace_design_history_state
                    SET cursor_id = %s, active_tip_id = %s, updated_at = clock_timestamp()
                    WHERE owner_id = %s AND workspace_id = %s
                    """,
                    (entry_id, entry_id, owner_id, workspace_id),
                )
                prune_postgres_history(
                    cursor, owner_id, workspace_id, self._history_action_limit
                )
                design = SchemiiDesign(
                    workspace_id=workspace_id,
                    revision=next_revision,
                    content=request.content.model_copy(deep=True),
                    fingerprint=fingerprint,
                )
                self._advance_layout(cursor, owner_id, workspace_id, design)
                return design

    def history_state(
        self,
        owner_id: str,
        workspace_id: str,
        baseline: DesignHistoryBaseline,
    ) -> DesignHistoryState:
        with self._transaction() as connection:
            with connection.cursor() as cursor:
                self._ensure_rows(cursor, owner_id, workspace_id)
                design = self._locked_history_design(cursor, owner_id, workspace_id)
                return self._read_history(cursor, owner_id, design, baseline)

    def snapshot(
        self,
        owner_id: str,
        workspace_id: str,
        baseline: DesignHistoryBaseline,
    ) -> DesignWorkspaceSnapshot:
        """Read design, layout, and history while their design row is locked."""

        with self._transaction() as connection:
            with connection.cursor() as cursor:
                self._ensure_rows(cursor, owner_id, workspace_id)
                design = self._locked_history_design(cursor, owner_id, workspace_id)
                cursor.execute(
                    """
                    SELECT revision, design_revision, objects
                    FROM schemii.workspace_design_layouts
                    WHERE owner_id = %s AND workspace_id = %s
                    """,
                    (owner_id, workspace_id),
                )
                layout = self._layout(workspace_id, cursor.fetchone())
                return DesignWorkspaceSnapshot(
                    design=design,
                    layout=layout,
                    history=self._read_history(cursor, owner_id, design, baseline),
                )

    def undo(
        self, owner_id: str, workspace_id: str, expected_design_revision: int
    ) -> SchemiiDesign:
        return self._move_history(owner_id, workspace_id, expected_design_revision, "undo")

    def redo(
        self, owner_id: str, workspace_id: str, expected_design_revision: int
    ) -> SchemiiDesign:
        return self._move_history(owner_id, workspace_id, expected_design_revision, "redo")

    def initial_content(
        self, owner_id: str, workspace_id: str
    ) -> tuple[int, SchemiiDesignContent]:
        with self._transaction() as connection:
            with connection.cursor() as cursor:
                self._ensure_rows(cursor, owner_id, workspace_id)
                self._locked_design_revision(cursor, owner_id, workspace_id)
                self._ensure_history(cursor, owner_id, workspace_id)
                # Retention preserves the initial root across every branch and prune.
                cursor.execute(
                    """
                    SELECT source_design_revision, content
                    FROM schemii.workspace_design_history_entries
                    WHERE owner_id = %s AND workspace_id = %s
                      AND parent_id IS NULL AND operation_kind = 'initial'
                    """,
                    (owner_id, workspace_id),
                )
                root = cursor.fetchone()
                content = SchemiiDesignContent.model_validate(self._json(root["content"]))
                return int(root["source_design_revision"]), content

    def get_layout(self, owner_id: str, workspace_id: str) -> SchemiiDesignLayout:
        with self._transaction() as connection:
            with connection.cursor() as cursor:
                self._ensure_rows(cursor, owner_id, workspace_id)
                cursor.execute(
                    """
                    SELECT revision, design_revision, objects
                    FROM schemii.workspace_design_layouts
                    WHERE owner_id = %s AND workspace_id = %s
                    """,
                    (owner_id, workspace_id),
                )
                return self._layout(workspace_id, cursor.fetchone())

    def replace_layout(
        self,
        owner_id: str,
        workspace_id: str,
        request: SchemiiDesignLayoutReplace,
    ) -> SchemiiDesignLayout:
        with self._transaction() as connection:
            with connection.cursor() as cursor:
                self._ensure_rows(cursor, owner_id, workspace_id)
                design_row = self._locked_design_row(cursor, owner_id, workspace_id)
                design_revision = int(design_row["revision"])
                content = SchemiiDesignContent.model_validate(self._json(design_row["content"]))
                cursor.execute(
                    """
                    SELECT revision FROM schemii.workspace_design_layouts
                    WHERE owner_id = %s AND workspace_id = %s FOR UPDATE
                    """,
                    (owner_id, workspace_id),
                )
                current_revision = int(cursor.fetchone()["revision"])
                if (
                    current_revision != request.expected_layout_revision
                    or design_revision != request.expected_design_revision
                ):
                    raise DesignLayoutConflictError(current_revision, design_revision)
                self._validate_layout(content, request.content)
                cursor.execute(
                    """
                    UPDATE schemii.workspace_design_layouts
                    SET revision = revision + 1, design_revision = %s,
                        objects = %s::jsonb, updated_at = clock_timestamp()
                    WHERE owner_id = %s AND workspace_id = %s
                    RETURNING revision, design_revision, objects
                    """,
                    (
                        design_revision, self._layout_json(request.content),
                        owner_id, workspace_id,
                    ),
                )
                row = cursor.fetchone()
                if request.content.objects:
                    self._remember_positions(cursor, owner_id, workspace_id)
                return self._layout(workspace_id, row)

    def _move_history(
        self,
        owner_id: str,
        workspace_id: str,
        expected_design_revision: int,
        action: str,
    ) -> SchemiiDesign:
        with self._transaction() as connection:
            with connection.cursor() as cursor:
                self._ensure_rows(cursor, owner_id, workspace_id)
                current_revision = self._locked_design_revision(cursor, owner_id, workspace_id)
                if current_revision != expected_design_revision:
                    raise DesignConflictError(current_revision)
                self._guard_mutation(cursor, owner_id, workspace_id, "edit")
                self._ensure_history(cursor, owner_id, workspace_id)
                entries, cursor_index = self._active_chain(cursor, owner_id, workspace_id)
                target_index = history_target_index(entries, cursor_index, action)
                if target_index is None:
                    raise DesignHistoryBoundaryError(action)
                target_id = entries[target_index].id
                content = self._history_contents(
                    cursor, owner_id, workspace_id, [target_id]
                )[target_id]
                validate_design_content(content)
                next_revision = current_revision + 1
                fingerprint = design_fingerprint(content)
                cursor.execute(
                    """
                    UPDATE schemii.workspace_designs
                    SET revision = %s, content = %s::jsonb, fingerprint = %s,
                        updated_at = clock_timestamp()
                    WHERE owner_id = %s AND workspace_id = %s
                    """,
                    (
                        next_revision, self._content_json(content), fingerprint,
                        owner_id, workspace_id,
                    ),
                )
                from_id = entries[cursor_index].id
                cursor.execute(
                    """
                    UPDATE schemii.workspace_design_history_state
                    SET cursor_id = %s, updated_at = clock_timestamp()
                    WHERE owner_id = %s AND workspace_id = %s
                    """,
                    (target_id, owner_id, workspace_id),
                )
                cursor.execute(
                    """
                    INSERT INTO schemii.workspace_design_history_transitions (
                        workspace_id, owner_id, action, from_entry_id, to_entry_id,
                        design_revision
                    ) VALUES (%s, %s, %s, %s, %s, %s)
                    """,
                    (workspace_id, owner_id, action, from_id, target_id, next_revision),
                )
                prune_postgres_history(
                    cursor, owner_id, workspace_id, self._history_action_limit
                )
                design = SchemiiDesign(
                    workspace_id=workspace_id,
                    revision=next_revision,
                    content=content,
                    fingerprint=fingerprint,
                )
                self._advance_layout(cursor, owner_id, workspace_id, design)
                return design

    def _locked_history_design(
        self, cursor: Any, owner_id: str, workspace_id: str
    ) -> SchemiiDesign:
        row = self._locked_design_row(cursor, owner_id, workspace_id)
        self._ensure_history(cursor, owner_id, workspace_id, row)
        return self._design(workspace_id, row)

    def _read_history(
        self,
        cursor: Any,
        owner_id: str,
        design: SchemiiDesign,
        baseline: DesignHistoryBaseline,
    ) -> DesignHistoryState:
        entries, cursor_index = self._active_chain(cursor, owner_id, design.workspace_id)
        return _history_state(
            design,
            entries,
            cursor_index,
            baseline,
            load_targets=lambda ids: self._history_contents(
                cursor, owner_id, design.workspace_id, ids
            ),
        )

    @staticmethod
    def _active_chain(
        cursor: Any, owner_id: str, workspace_id: str
    ) -> tuple[list[_HistoryRef], int]:
        cursor.execute(
            """
            WITH RECURSIVE chain AS (
                SELECT entry.id, entry.parent_id, entry.source_design_revision,
                       entry.operation_group_id, state.cursor_id, 0 AS depth
                FROM schemii.workspace_design_history_entries AS entry
                JOIN schemii.workspace_design_history_state AS state
                  ON state.active_tip_id = entry.id
                 AND state.owner_id = entry.owner_id AND state.workspace_id = entry.workspace_id
                WHERE state.owner_id = %s AND state.workspace_id = %s
                UNION ALL
                SELECT parent.id, parent.parent_id, parent.source_design_revision,
                       parent.operation_group_id, chain.cursor_id, chain.depth + 1
                FROM schemii.workspace_design_history_entries AS parent
                JOIN chain ON chain.parent_id = parent.id
                WHERE parent.owner_id = %s AND parent.workspace_id = %s
            )
            SELECT id, source_design_revision, operation_group_id, cursor_id
            FROM chain ORDER BY depth DESC
            """,
            (owner_id, workspace_id, owner_id, workspace_id),
        )
        rows = cursor.fetchall()
        entries = [
            _HistoryRef(
                id=int(row["id"]),
                source_design_revision=int(row["source_design_revision"]),
                operation_group_id=row["operation_group_id"],
            )
            for row in rows
        ]
        cursor_id = int(rows[0]["cursor_id"])
        return entries, next(index for index, entry in enumerate(entries) if entry.id == cursor_id)

    def _history_contents(
        self, cursor: Any, owner_id: str, workspace_id: str, entry_ids: list[int]
    ) -> dict[int, SchemiiDesignContent]:
        cursor.execute(
            """
            SELECT id, content FROM schemii.workspace_design_history_entries
            WHERE owner_id = %s AND workspace_id = %s AND id = ANY(%s)
            """,
            (owner_id, workspace_id, entry_ids),
        )
        return {
            int(row["id"]): SchemiiDesignContent.model_validate(self._json(row["content"]))
            for row in cursor.fetchall()
        }

    def _ensure_history(
        self,
        cursor: Any,
        owner_id: str,
        workspace_id: str,
        design_row: dict[str, Any] | None = None,
    ) -> None:
        cursor.execute(
            """
            SELECT cursor_id FROM schemii.workspace_design_history_state
            WHERE owner_id = %s AND workspace_id = %s FOR UPDATE
            """,
            (owner_id, workspace_id),
        )
        if cursor.fetchone() is not None:
            return
        if design_row is None:
            design_row = self._locked_design_row(cursor, owner_id, workspace_id)
        content = SchemiiDesignContent.model_validate(self._json(design_row["content"]))
        fingerprint = design_fingerprint(content)
        cursor.execute(
            """
            INSERT INTO schemii.workspace_design_history_entries (
                workspace_id, owner_id, parent_id, source_design_revision,
                operation_kind, content, fingerprint
            ) VALUES (%s, %s, NULL, %s, 'initial', %s::jsonb, %s)
            RETURNING id
            """,
            (
                workspace_id, owner_id, int(design_row["revision"]),
                self._content_json(content), fingerprint,
            ),
        )
        entry_id = int(cursor.fetchone()["id"])
        cursor.execute(
            """
            INSERT INTO schemii.workspace_design_history_state (
                workspace_id, owner_id, cursor_id, active_tip_id
            ) VALUES (%s, %s, %s, %s)
            """,
            (workspace_id, owner_id, entry_id, entry_id),
        )

    def _advance_layout(
        self, cursor: Any, owner_id: str, workspace_id: str, design: SchemiiDesign
    ) -> None:
        cursor.execute(
            """
            SELECT revision, objects FROM schemii.workspace_design_layouts
            WHERE owner_id = %s AND workspace_id = %s FOR UPDATE
            """,
            (owner_id, workspace_id),
        )
        row = cursor.fetchone()
        current = SchemiiDesignLayoutContent(objects=self._json(row["objects"]))
        # An imported layout can predate its first memory rows. Capture it
        # before the edit drops objects that undo could bring back.
        if current.objects:
            self._remember_positions(cursor, owner_id, workspace_id)
        allowed = design_object_ids(design.content)
        positions = {
            item.object_id: item
            for item in current.objects
            if allowed.get(item.object_id) == item.layer
        }
        missing = allowed.keys() - positions.keys()
        if missing:
            cursor.execute(
                """
                SELECT object_id, layer, x, y
                FROM schemii.workspace_design_position_memory
                WHERE owner_id = %s AND workspace_id = %s AND object_id = ANY(%s)
                ORDER BY updated_at, object_id
                """,
                (owner_id, workspace_id, list(missing)),
            )
            for memory in cursor.fetchall():
                object_id = memory["object_id"]
                if allowed[object_id] == memory["layer"]:
                    positions[object_id] = DesignObjectPosition.model_validate(memory)
        content = SchemiiDesignLayoutContent(objects=list(positions.values()))
        cursor.execute(
            """
            UPDATE schemii.workspace_design_layouts
            SET revision = %s, design_revision = %s, objects = %s::jsonb,
                updated_at = clock_timestamp()
            WHERE owner_id = %s AND workspace_id = %s
            """,
            (
                int(row["revision"]) + 1, design.revision, self._layout_json(content),
                owner_id, workspace_id,
            ),
        )

    @staticmethod
    def _remember_positions(
        cursor: Any,
        owner_id: str,
        workspace_id: str,
    ) -> None:
        """Read the locked layout in place and avoid locking unchanged memory rows."""

        cursor.execute(
            """
            INSERT INTO schemii.workspace_design_position_memory (
                workspace_id, owner_id, object_id, layer, x, y
            )
            SELECT layout.workspace_id, layout.owner_id,
                   COALESCE(pos.object_id, pos."objectId"), pos.layer, pos.x, pos.y
            FROM schemii.workspace_design_layouts AS layout
            CROSS JOIN LATERAL ROWS FROM (
                jsonb_to_recordset(layout.objects) AS (
                    object_id text, "objectId" text, layer text, x double precision, y double precision
                )
            ) WITH ORDINALITY AS pos
            LEFT JOIN schemii.workspace_design_position_memory AS saved
              ON saved.owner_id = layout.owner_id AND saved.workspace_id = layout.workspace_id
             AND saved.object_id = COALESCE(pos.object_id, pos."objectId")
            WHERE layout.owner_id = %s AND layout.workspace_id = %s
              AND (saved.layer, saved.x, saved.y) IS DISTINCT FROM (pos.layer, pos.x, pos.y)
            ORDER BY pos.ordinality
            ON CONFLICT (owner_id, workspace_id, object_id) DO UPDATE
            SET layer = EXCLUDED.layer, x = EXCLUDED.x, y = EXCLUDED.y,
                updated_at = clock_timestamp()
            """,
            (owner_id, workspace_id),
        )

    @staticmethod
    def _guard_mutation(
        cursor: Any, owner_id: str, workspace_id: str, operation_kind: str
    ) -> None:
        if operation_kind == "checkpoint":
            return
        cursor.execute(
            """
            SELECT EXISTS (
                SELECT 1 FROM schemii.migration_executions
                WHERE owner_id = %s AND workspace_id = %s
                  AND status IN ('reserved', 'applying', 'uncertain', 'reconciliation_required')
            ) AS active
            """,
            (owner_id, workspace_id),
        )
        if cursor.fetchone()["active"]:
            raise DesignMutationBlockedError()

    @staticmethod
    def _check_baseline(
        cursor: Any, owner_id: str, workspace_id: str, expected_id: str
    ) -> None:
        cursor.execute(
            """
            SELECT baseline_id FROM schemii.workspace_schema_baseline_heads
            WHERE owner_id = %s AND workspace_id = %s FOR UPDATE
            """,
            (owner_id, workspace_id),
        )
        row = cursor.fetchone()
        current = row["baseline_id"] if row else None
        if current != expected_id:
            raise DesignValidationError(
                "The PostgreSQL synchronization baseline changed after review",
                details={"reason": "baseline_changed", "currentBaselineId": current},
            )

    @staticmethod
    def _validate_layout(
        content: SchemiiDesignContent,
        layout: SchemiiDesignLayoutContent,
        *,
        initial: bool = False,
    ) -> None:
        allowed = design_object_ids(content)
        for position in layout.objects:
            if allowed.get(position.object_id) != position.layer:
                prefix = "Initial layout" if initial else "Layout"
                raise DesignValidationError(
                    f"{prefix} positions must reference a design object on its correct layer",
                    details={"objectId": position.object_id, "layer": position.layer},
                )

    def _ensure_rows(self, cursor: Any, owner_id: str, workspace_id: str) -> None:
        cursor.execute(
            """
            INSERT INTO schemii.workspace_designs (workspace_id, owner_id)
            SELECT id, owner_id FROM schemii.workspaces
            WHERE owner_id = %s AND id = %s
            ON CONFLICT (workspace_id) DO NOTHING
            """,
            (owner_id, workspace_id),
        )
        cursor.execute(
            """
            INSERT INTO schemii.workspace_design_layouts (workspace_id, owner_id)
            SELECT id, owner_id FROM schemii.workspaces
            WHERE owner_id = %s AND id = %s
            ON CONFLICT (workspace_id) DO NOTHING
            """,
            (owner_id, workspace_id),
        )
        cursor.execute(
            """
            SELECT EXISTS (
                SELECT 1 FROM schemii.workspaces WHERE owner_id = %s AND id = %s
            ) AS workspace_exists
            """,
            (owner_id, workspace_id),
        )
        if not cursor.fetchone()["workspace_exists"]:
            raise DesignWorkspaceNotFoundError("Schemii workspace was not found")

    @staticmethod
    def _locked_design_revision(cursor: Any, owner_id: str, workspace_id: str) -> int:
        cursor.execute(
            """
            SELECT revision FROM schemii.workspace_designs
            WHERE owner_id = %s AND workspace_id = %s FOR UPDATE
            """,
            (owner_id, workspace_id),
        )
        return int(cursor.fetchone()["revision"])

    @staticmethod
    def _locked_design_row(cursor: Any, owner_id: str, workspace_id: str) -> dict[str, Any]:
        cursor.execute(
            """
            SELECT revision, content, fingerprint FROM schemii.workspace_designs
            WHERE owner_id = %s AND workspace_id = %s FOR UPDATE
            """,
            (owner_id, workspace_id),
        )
        return cursor.fetchone()

    def _select_design(self, cursor: Any, owner_id: str, workspace_id: str) -> SchemiiDesign:
        cursor.execute(
            """
            SELECT revision, content, fingerprint FROM schemii.workspace_designs
            WHERE owner_id = %s AND workspace_id = %s
            """,
            (owner_id, workspace_id),
        )
        return self._design(workspace_id, cursor.fetchone())

    def _design(self, workspace_id: str, row: dict[str, Any]) -> SchemiiDesign:
        content = SchemiiDesignContent.model_validate(self._json(row["content"]))
        return SchemiiDesign(
            workspace_id=workspace_id,
            revision=int(row["revision"]),
            content=content,
            fingerprint=design_fingerprint(content),
        )

    @staticmethod
    def _layout(workspace_id: str, row: dict[str, Any]) -> SchemiiDesignLayout:
        return SchemiiDesignLayout(
            workspace_id=workspace_id,
            revision=int(row["revision"]),
            design_revision=int(row["design_revision"]),
            content=SchemiiDesignLayoutContent(
                objects=PostgresDesignRepository._json(row["objects"])
            ),
        )

    @staticmethod
    def _content_json(content: SchemiiDesignContent) -> str:
        return json.dumps(
            authored_content_document(content),
            ensure_ascii=False,
            separators=(",", ":"),
            sort_keys=True,
        )

    @staticmethod
    def _layout_json(content: SchemiiDesignLayoutContent) -> str:
        return json.dumps(
            content.model_dump(mode="json")["objects"],
            separators=(",", ":"),
            sort_keys=True,
        )

    @staticmethod
    def _json(value: Any) -> Any:
        return json.loads(value) if isinstance(value, str) else value

    @contextmanager
    def _transaction(self) -> Iterator[Any]:
        try:
            connection = self._connection_factory()
        except Exception as error:
            raise DesignStorageUnavailableError(
                "Saved Schemii designs are temporarily unavailable"
            ) from error
        try:
            yield connection
            connection.commit()
        except DesignRepositoryError:
            connection.rollback()
            raise
        except Exception as error:
            connection.rollback()
            raise DesignStorageUnavailableError(
                "Saved Schemii designs are temporarily unavailable"
            ) from error
        finally:
            connection.close()
