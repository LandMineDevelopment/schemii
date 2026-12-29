"""Durable metadata PostgreSQL adapter for Schemii workspaces."""

from __future__ import annotations

import json
import secrets
from collections import defaultdict
from contextlib import contextmanager
from typing import Any, Callable, Iterator, Literal

from schemii.common.auth.sessions import SessionEndedError, WriteSession
from schemii.common.backends import BackendUnavailableError
from schemii.common.backends.design import canonical_content, design_fingerprint
from schemii.common.backends.files import SnapshotReadError
from schemii.common.backends.registry import design_dialect
from schemii.common.connections.dependencies import ConnectionDependentResource
from schemii.common.connections.models import is_file_id
from schemii.common.connections.operations import TargetBinding
from schemii.common.connections.policy import ConnectionTargetForbiddenError
from schemii.common.connections.postgres_store import PostgresConnectionRepository
from schemii.common.connections.service import LockedConnection
from schemii.common.connections.store import ConnectionInUseError, ConnectionNotFoundError, WriteCancelledError
from schemii.common.metadata.users import ensure_local_metadata_user
from schemii.schemii.designs.store import design_object_ids

from . import snapshot_store
from .models import (
    SchemiiWorkspace,
    WorkspaceCreateRecord,
    SchemiiWorkspaceLayoutUpdate,
    TableColumnDisplayOrder,
    TablePosition,
    WorkspaceImportIssue,
    WorkspaceImportSummary,
    WorkspaceMetadataUpdate,
)
from .snapshot_design import SnapshotDesignState
from .snapshot_models import (
    SnapshotAuthorizer,
    SnapshotLayoutUpdate,
    SnapshotWorkspace,
    SnapshotWorkspaceSummary,
)
from .store import (
    MAX_COLUMN_DISPLAY_ORDER_ENTRIES_PER_OWNER,
    MAX_TABLE_POSITIONS_PER_OWNER,
    MAX_WORKSPACES_PER_OWNER,
    WorkspaceAlreadyCreatedError,
    WorkspaceConflictError,
    WorkspaceImportBaseline,
    WorkspaceImportBaselineStore,
    WorkspaceImportTargetChangedError,
    WorkspaceLayoutGuard,
    WorkspaceMutationGuard,
    WorkspaceLimitError,
    WorkspaceMutationBlockedError,
    WorkspaceNotFoundError,
    WorkspaceRepositoryError,
    WorkspaceStorageUnavailableError,
    WorkspaceTarget,
    WorkspaceTargetExistsError,
    WorkspaceDesignBootstrap,
    prepare_snapshot,
    prepare_snapshot_design,
    snapshot_dependency,
)


class PostgresWorkspaceRepository:
    """Persist editable designs and separate read-only snapshot documents."""

    dependency_name = "schemiiWorkspaces"

    def __init__(
        self,
        connection_factory: Callable[[], Any],
        *,
        max_workspaces_per_owner: int = MAX_WORKSPACES_PER_OWNER,
        max_table_positions_per_owner: int = MAX_TABLE_POSITIONS_PER_OWNER,
        max_column_display_order_entries_per_owner: int = (
            MAX_COLUMN_DISPLAY_ORDER_ENTRIES_PER_OWNER
        ),
    ) -> None:
        if (
            max_workspaces_per_owner < 1
            or max_table_positions_per_owner < 1
            or max_column_display_order_entries_per_owner < 1
        ):
            raise ValueError("workspace limits must be positive")
        self._connection_factory = connection_factory
        self._max_workspaces_per_owner = max_workspaces_per_owner
        self._max_table_positions_per_owner = max_table_positions_per_owner
        self._max_column_display_order_entries_per_owner = (
            max_column_display_order_entries_per_owner
        )

    def list(self, owner_id: str) -> list[SchemiiWorkspace]:
        with self._transaction() as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    """
                    SELECT workspace.*,
                           target.connection_id,
                           target.connection_owner_id,
                           target.database_name,
                           target.namespace
                    FROM schemii.workspaces AS workspace
                    LEFT JOIN schemii.workspace_targets AS target
                      ON target.owner_id = workspace.owner_id
                     AND target.workspace_id = workspace.id
                    WHERE workspace.owner_id = %s
                    ORDER BY workspace.created_at, workspace.id
                    """,
                    (owner_id,),
                )
                rows = cursor.fetchall()
                if not rows:
                    return []
                positions = self._owner_positions(cursor, owner_id)
                column_orders = self._owner_column_orders(cursor, owner_id)
                imports = self._owner_import_summaries(cursor, owner_id)
                return [
                    self._workspace(
                        row,
                        positions.get(row["id"], []),
                        column_orders.get(row["id"], []),
                        imports.get(row["id"]),
                    )
                    for row in rows
                ]

    def get(self, owner_id: str, workspace_id: str) -> SchemiiWorkspace:
        with self._transaction() as connection:
            with connection.cursor() as cursor:
                row = self._select_workspace(cursor, owner_id, workspace_id)
                if row is None:
                    raise WorkspaceNotFoundError("Schemii workspace was not found")
                return self._workspace(
                    row,
                    self._workspace_positions(cursor, owner_id, workspace_id),
                    self._workspace_column_orders(cursor, owner_id, workspace_id),
                    self._workspace_import_summary(cursor, owner_id, workspace_id),
                )

    def get_target(self, owner_id: str, workspace_id: str) -> WorkspaceTarget:
        with self._transaction() as connection:
            with connection.cursor() as cursor:
                row = self._select_workspace(cursor, owner_id, workspace_id)
                if row is None:
                    raise WorkspaceNotFoundError("Schemii workspace was not found")
                return self._workspace_target(row)

    @staticmethod
    def _workspace_target(row: dict[str, Any]) -> WorkspaceTarget:
        return WorkspaceTarget(
            revision=row["revision"],
            connection_id=row["connection_id"],
            connection_owner_id=row["connection_owner_id"],
            database=row["database_name"],
            namespace=row["namespace"],
        )

    def find_by_target(
        self,
        owner_id: str,
        connection_id: str,
        database: str,
        namespace: str,
    ) -> SchemiiWorkspace | None:
        with self._transaction() as connection:
            with connection.cursor() as cursor:
                return self._find_by_target(
                    cursor,
                    owner_id,
                    connection_id,
                    database,
                    namespace,
                )

    def create(
        self,
        owner_id: str,
        request: WorkspaceCreateRecord,
        *,
        bootstrap: WorkspaceDesignBootstrap | None = None,
        expected_connection_revision: int | None = None,
        guard: WorkspaceMutationGuard | None = None,
    ) -> SchemiiWorkspace:
        self._validate_bootstrap(bootstrap)
        if request.connection_id is not None and expected_connection_revision is None:
            raise ValueError(
                "Targeted workspaces require the inspected connection revision"
            )
        workspace_id = request.reviewed_id or f"ws_{secrets.token_hex(16)}"
        with self._transaction() as connection:
            with connection.cursor() as cursor:
                if request.connection_id is not None:
                    assert request.database is not None
                    assert expected_connection_revision is not None
                    self._lock_target_connection(
                        cursor,
                        request.connection_owner_id or owner_id,
                        request.connection_id,
                        request.database,
                        expected_connection_revision,
                    )
                return self._insert_workspace(
                    cursor,
                    owner_id,
                    workspace_id,
                    request,
                    bootstrap=bootstrap,
                    guard=guard,
                )

    def create_import(
        self,
        owner_id: str,
        request: WorkspaceCreateRecord,
        *,
        bootstrap: WorkspaceDesignBootstrap,
        baseline: WorkspaceImportBaseline,
        baselines: WorkspaceImportBaselineStore,
    ) -> SchemiiWorkspace:
        """Commit target validation, design state, provenance, and baseline together."""

        if (
            request.connection_id is None
            or request.database is None
            or request.namespace is None
            or bootstrap.import_summary is None
        ):
            raise ValueError("Imported workspaces require a complete PostgreSQL target")
        self._validate_bootstrap(bootstrap)
        workspace_id = f"ws_{secrets.token_hex(16)}"
        with self._transaction() as connection:
            with connection.cursor() as cursor:
                self._lock_target_connection(
                    cursor,
                    request.connection_owner_id or owner_id,
                    request.connection_id,
                    request.database,
                    baseline.connection_revision,
                )
                existing = self._find_by_target(
                    cursor,
                    owner_id,
                    request.connection_id,
                    request.database,
                    request.namespace,
                )
                if existing is not None:
                    raise WorkspaceTargetExistsError(existing)
                workspace = self._insert_workspace(
                    cursor,
                    owner_id,
                    workspace_id,
                    request,
                    bootstrap=bootstrap,
                )
                baselines.create_import_baseline(
                    metadata_cursor=cursor,
                    owner_id=owner_id,
                    workspace_id=workspace_id,
                    connection_id=request.connection_id,
                    connection_owner_id=request.connection_owner_id or owner_id,
                    database=request.database,
                    namespace=request.namespace,
                    baseline=baseline,
                )
                return workspace

    def _find_by_target(
        self,
        cursor: Any,
        owner_id: str,
        connection_id: str,
        database: str,
        namespace: str,
    ) -> SchemiiWorkspace | None:
        cursor.execute(
            """
            SELECT workspace.*,
                   target.connection_id,
                   target.connection_owner_id,
                   target.database_name,
                   target.namespace
            FROM schemii.workspace_targets AS target
            JOIN schemii.workspaces AS workspace
              ON workspace.owner_id = target.owner_id
             AND workspace.id = target.workspace_id
            WHERE target.owner_id = %s
              AND target.connection_id = %s
              AND target.database_name = %s
              AND target.namespace = %s
            """,
            (owner_id, connection_id, database, namespace),
        )
        row = cursor.fetchone()
        if row is None:
            return None
        workspace_id = row["id"]
        return self._workspace(
            row,
            self._workspace_positions(cursor, owner_id, workspace_id),
            self._workspace_column_orders(cursor, owner_id, workspace_id),
            self._workspace_import_summary(cursor, owner_id, workspace_id),
        )

    def _check_workspace_capacity(self, cursor: Any, owner_id: str) -> None:
        cursor.execute(
            """
            SELECT (SELECT count(*) FROM schemii.workspaces WHERE owner_id = %s)
                 + (SELECT count(*) FROM schemii.snapshot_workspaces WHERE owner_id = %s)
                   AS workspace_count
            """,
            (owner_id, owner_id),
        )
        if int(cursor.fetchone()["workspace_count"]) >= self._max_workspaces_per_owner:
            raise WorkspaceLimitError("workspace", self._max_workspaces_per_owner)

    def _check_position_capacity(
        self, cursor: Any, owner_id: str, workspace_id: str, requested: int,
    ) -> None:
        cursor.execute(
            """
            SELECT (SELECT count(*) FROM schemii.workspace_table_positions
                    WHERE owner_id = %s AND workspace_id <> %s)
                 + (SELECT coalesce(sum(position_count), 0) FROM schemii.snapshot_workspaces
                    WHERE owner_id = %s AND id <> %s)
                   AS position_count
            """,
            (owner_id, workspace_id, owner_id, workspace_id),
        )
        if int(cursor.fetchone()["position_count"]) + requested > self._max_table_positions_per_owner:
            raise WorkspaceLimitError("table position", self._max_table_positions_per_owner)

    def _insert_workspace(
        self,
        cursor: Any,
        owner_id: str,
        workspace_id: str,
        request: WorkspaceCreateRecord,
        *,
        bootstrap: WorkspaceDesignBootstrap | None,
        guard: WorkspaceMutationGuard | None = None,
    ) -> SchemiiWorkspace:
        ensure_local_metadata_user(cursor, owner_id)
        self._check_workspace_capacity(cursor, owner_id)
        if guard is not None:
            guard.check(None, cursor)
        if request.reviewed_id:
            cursor.execute(
                "INSERT INTO schemii.design_import_receipts (owner_id, destination_id) "
                "VALUES (%s, %s) ON CONFLICT DO NOTHING",
                (owner_id, workspace_id),
            )
            if not cursor.rowcount:
                raise WorkspaceAlreadyCreatedError()
        cursor.execute(
            """
            INSERT INTO schemii.workspaces (id, owner_id, name, portable_warnings)
            VALUES (%s, %s, %s, %s::jsonb)
            ON CONFLICT (id) DO NOTHING
            RETURNING *
            """,
            (workspace_id, owner_id, request.name, json.dumps(request.portable_warnings)),
        )
        row = cursor.fetchone()
        if row is None:
            raise WorkspaceAlreadyCreatedError()
        if request.connection_id is not None:
            cursor.execute(
                """
                INSERT INTO schemii.workspace_targets (
                    owner_id, workspace_id, connection_owner_id, connection_id,
                    database_name, namespace
                )
                VALUES (%s, %s, %s, %s, %s, %s)
                """,
                (
                    owner_id,
                    workspace_id,
                    request.connection_owner_id or owner_id,
                    request.connection_id,
                    request.database,
                    request.namespace,
                ),
            )
        if bootstrap is None:
            cursor.execute(
                "INSERT INTO schemii.workspace_designs (workspace_id, owner_id) VALUES (%s, %s)",
                (workspace_id, owner_id),
            )
            cursor.execute(
                "INSERT INTO schemii.workspace_design_layouts (workspace_id, owner_id) VALUES (%s, %s)",
                (workspace_id, owner_id),
            )
        else:
            cursor.execute(
                """
                INSERT INTO schemii.workspace_designs (
                    workspace_id, owner_id, revision, content, fingerprint
                )
                VALUES (%s, %s, 1, %s::jsonb, %s)
                """,
                (
                    workspace_id,
                    owner_id,
                    canonical_content(bootstrap.content),
                    design_fingerprint(bootstrap.content),
                ),
            )
            cursor.execute(
                """
                INSERT INTO schemii.workspace_design_layouts (
                    workspace_id, owner_id, revision, design_revision, objects
                )
                VALUES (%s, %s, 1, 1, %s::jsonb)
                """,
                (
                    workspace_id,
                    owner_id,
                    json.dumps(
                        bootstrap.layout.model_dump(mode="json")["objects"],
                        separators=(",", ":"),
                        sort_keys=True,
                    ),
                ),
            )
        summary = bootstrap.import_summary if bootstrap is not None else None
        if summary is not None:
            cursor.execute(
                """
                INSERT INTO schemii.workspace_design_imports (
                    workspace_id, owner_id, catalog_fingerprint,
                    catalog_captured_at, complete, imported_objects, issues,
                    safety_evidence_version, migration_guidance
                )
                VALUES (%s, %s, %s, %s, %s, %s::jsonb, %s::jsonb, %s, %s)
                """,
                (
                    workspace_id,
                    owner_id,
                    summary.catalog_fingerprint,
                    summary.catalog_captured_at,
                    summary.complete,
                    json.dumps(
                        summary.imported_objects,
                        separators=(",", ":"),
                        sort_keys=True,
                    ),
                    json.dumps(
                        [
                            issue.model_dump(mode="json", exclude_unset=True)
                            for issue in summary.issues
                        ],
                        ensure_ascii=False,
                        separators=(",", ":"),
                        sort_keys=True,
                    ),
                    summary.safety_evidence_version,
                    summary.migration_guidance,
                ),
            )
        row.update(
            connection_id=request.connection_id,
            connection_owner_id=request.connection_owner_id or (owner_id if request.connection_id else None),
            database_name=request.database,
            namespace=request.namespace,
        )
        return self._workspace(
            row,
            [],
            [],
            summary,
        )

    @staticmethod
    def _validate_bootstrap(bootstrap: WorkspaceDesignBootstrap | None) -> None:
        if bootstrap is None:
            return
        design_dialect({}).validate_design(bootstrap.content)
        allowed = design_object_ids(bootstrap.content)
        if any(
            allowed.get(position.object_id) != position.layer
            for position in bootstrap.layout.objects
        ):
            raise WorkspaceStorageUnavailableError(
                "Imported workspace layout contains an invalid object reference"
            )

    @staticmethod
    def _lock_profile(
        cursor: Any, owner_id: str, connection_id: str,
    ) -> LockedConnection | None:
        cursor.execute(
            """
            SELECT *
            FROM metadata.postgres_connections
            WHERE owner_id = %s AND id = %s
            FOR UPDATE
            """,
            (owner_id, connection_id),
        )
        row = cursor.fetchone()
        if row is None:
            return None
        profile = PostgresConnectionRepository.profile_from_row(dict(row, credential_stored=False))
        return LockedConnection(cursor, profile)

    @classmethod
    def _lock_target_connection(
        cls,
        cursor: Any,
        owner_id: str,
        connection_id: str,
        expected_database: str,
        expected_revision: int,
    ) -> None:
        current = cls._lock_profile(cursor, owner_id, connection_id)
        current_revision = current.profile.revision if current is not None else None
        current_database = current.profile.database if current is not None else None
        if (
            current_revision != expected_revision
            or current_database != expected_database
        ):
            raise WorkspaceImportTargetChangedError(
                expected_revision=expected_revision,
                current_revision=current_revision,
                expected_database=expected_database,
                current_database=current_database,
            )

    @classmethod
    def _lock_mutation_profile(
        cls, cursor: Any, owner_id: str, guard: WorkspaceMutationGuard | None,
    ) -> None:
        # Preserve profile-before-workspace ordering. Grants and all sources
        # are checked after the workspace and its lifecycle checks have waited.
        target = guard.target if guard is not None else None
        if target is not None and target.connection_id:
            if cls._lock_profile(cursor, target.connection_owner_id or owner_id, target.connection_id) is None:
                raise ConnectionNotFoundError("PostgreSQL connection was not found")

    def rename(
        self, owner_id: str, workspace_id: str, request: WorkspaceMetadataUpdate,
        *, guard: WorkspaceMutationGuard | None = None,
    ) -> SchemiiWorkspace:
        with self._transaction() as connection:
            with connection.cursor() as cursor:
                self._lock_mutation_profile(cursor, owner_id, guard)
                cursor.execute(
                    "SELECT revision FROM schemii.workspaces WHERE owner_id = %s AND id = %s FOR UPDATE",
                    (owner_id, workspace_id),
                )
                current = cursor.fetchone()
                if current is None:
                    raise WorkspaceNotFoundError("Schemii workspace was not found")
                if current["revision"] != request.expected_revision:
                    raise WorkspaceConflictError(current["revision"])
                if guard is not None:
                    guard.check(self._workspace_target(self._select_workspace(cursor, owner_id, workspace_id)), cursor)
                cursor.execute(
                    "UPDATE schemii.workspaces SET name = %s, revision = revision + 1, updated_at = clock_timestamp() WHERE owner_id = %s AND id = %s",
                    (request.name, owner_id, workspace_id),
                )
                row = self._select_workspace(cursor, owner_id, workspace_id)
                return self._workspace(
                    row,
                    self._workspace_positions(cursor, owner_id, workspace_id),
                    self._workspace_column_orders(cursor, owner_id, workspace_id),
                    self._workspace_import_summary(cursor, owner_id, workspace_id),
                )

    def update_layout(
        self,
        owner_id: str,
        workspace_id: str,
        request: SchemiiWorkspaceLayoutUpdate,
        *,
        guard: WorkspaceLayoutGuard,
    ) -> SchemiiWorkspace:
        with self._transaction() as connection:
            with connection.cursor() as cursor:
                # Match import and connection mutation lock order. Pin the profile
                # first, then check the grant after the owner and workspace waits.
                expected = guard.target
                if expected.connection_id is None:
                    raise ConnectionNotFoundError("PostgreSQL connection was not found")
                locked = self._lock_profile(
                    cursor, expected.connection_owner_id or owner_id, expected.connection_id,
                )
                if locked is None:
                    raise ConnectionNotFoundError("PostgreSQL connection was not found")
                ensure_local_metadata_user(cursor, owner_id)
                cursor.execute(
                    """
                    SELECT workspace.revision, target.connection_id, target.connection_owner_id,
                           target.database_name, target.namespace
                    FROM schemii.workspaces AS workspace
                    JOIN schemii.workspace_targets AS target
                      ON target.owner_id = workspace.owner_id AND target.workspace_id = workspace.id
                    WHERE workspace.owner_id = %s AND workspace.id = %s
                    FOR UPDATE OF workspace FOR SHARE OF target
                    """,
                    (owner_id, workspace_id),
                )
                current = cursor.fetchone()
                if current is None:
                    raise WorkspaceNotFoundError("Schemii workspace was not found")
                if current["revision"] != request.expected_revision:
                    raise WorkspaceConflictError(current["revision"])
                guard.check(self._workspace_target(current), locked)
                self._check_position_capacity(cursor, owner_id, workspace_id, len(request.tables))
                if request.column_orders is not None:
                    cursor.execute(
                        """
                        SELECT count(*) AS entry_count
                        FROM schemii.workspace_table_column_orders
                        WHERE owner_id = %s AND workspace_id <> %s
                        """,
                        (owner_id, workspace_id),
                    )
                    other_order_entries = int(cursor.fetchone()["entry_count"])
                    requested_order_entries = sum(
                        len(order.columns) for order in request.column_orders
                    )
                    if (
                        other_order_entries + requested_order_entries
                        > self._max_column_display_order_entries_per_owner
                    ):
                        raise WorkspaceLimitError(
                            "column display order entry",
                            self._max_column_display_order_entries_per_owner,
                        )
                cursor.execute(
                    """
                    DELETE FROM schemii.workspace_table_positions
                    WHERE owner_id = %s AND workspace_id = %s
                    """,
                    (owner_id, workspace_id),
                )
                if request.tables:
                    cursor.executemany(
                        """
                        INSERT INTO schemii.workspace_table_positions (
                            owner_id, workspace_id, table_name, ordinal, x, y
                        )
                        VALUES (%s, %s, %s, %s, %s, %s)
                        """,
                        [
                            (
                                owner_id,
                                workspace_id,
                                table.name,
                                ordinal,
                                table.x,
                                table.y,
                            )
                            for ordinal, table in enumerate(request.tables)
                        ],
                    )
                if request.column_orders is not None:
                    cursor.execute(
                        """
                        DELETE FROM schemii.workspace_table_column_orders
                        WHERE owner_id = %s AND workspace_id = %s
                        """,
                        (owner_id, workspace_id),
                    )
                    order_rows = [
                        (
                            owner_id,
                            workspace_id,
                            order.name,
                            column_name,
                            ordinal,
                        )
                        for order in request.column_orders
                        for ordinal, column_name in enumerate(order.columns)
                    ]
                    if order_rows:
                        cursor.executemany(
                            """
                            INSERT INTO schemii.workspace_table_column_orders (
                                owner_id, workspace_id, table_name,
                                column_name, ordinal
                            )
                            VALUES (%s, %s, %s, %s, %s)
                            """,
                            order_rows,
                        )
                cursor.execute(
                    """
                    UPDATE schemii.workspaces
                    SET revision = revision + 1,
                        updated_at = clock_timestamp()
                    WHERE owner_id = %s AND id = %s
                    RETURNING *
                    """,
                    (owner_id, workspace_id),
                )
                row = cursor.fetchone()
                row.update(
                    connection_id=current["connection_id"],
                    connection_owner_id=current["connection_owner_id"],
                    database_name=current["database_name"],
                    namespace=current["namespace"],
                )
                saved = self._workspace(
                    row,
                    [table.model_copy(deep=True) for table in request.tables],
                    self._workspace_column_orders(cursor, owner_id, workspace_id),
                    self._workspace_import_summary(cursor, owner_id, workspace_id),
                )
                if guard.check_turn is not None:
                    guard.check_turn(cursor)
                return saved

    def delete(
        self, owner_id: str, workspace_id: str, expected_revision: int,
        *, guard: WorkspaceMutationGuard | None = None,
    ) -> None:
        with self._transaction() as connection:
            with connection.cursor() as cursor:
                self._lock_mutation_profile(cursor, owner_id, guard)
                current = self._lock_lifecycle_mutation(
                    cursor,
                    owner_id,
                    workspace_id,
                    operation="deleted",
                    expected_revision=expected_revision,
                )
                if guard is not None:
                    guard.check(self._workspace_target(self._select_workspace(cursor, owner_id, workspace_id)), cursor)
                cursor.execute(
                    """
                    DELETE FROM schemii.workspaces
                    WHERE owner_id = %s AND id = %s
                    """,
                    (owner_id, workspace_id),
                )

    @staticmethod
    def _lock_lifecycle_mutation(
        cursor: Any,
        owner_id: str,
        workspace_id: str,
        *,
        operation: str,
        expected_revision: int,
    ) -> dict[str, Any]:
        """Serialize lifecycle changes with claims and reject durable active work."""

        cursor.execute(
            """
            SELECT revision
            FROM schemii.workspaces
            WHERE owner_id = %s AND id = %s
            FOR UPDATE
            """,
            (owner_id, workspace_id),
        )
        current = cursor.fetchone()
        if current is None:
            raise WorkspaceNotFoundError("Schemii workspace was not found")
        if current["revision"] != expected_revision:
            raise WorkspaceConflictError(current["revision"])
        cursor.execute(
            """
            SELECT EXISTS (
                SELECT 1
                FROM schemii.migration_executions AS execution
                LEFT JOIN schemii.migration_syncs AS sync
                  ON sync.execution_id = execution.id
                WHERE execution.owner_id = %s
                  AND execution.workspace_id = %s
                  AND (
                      execution.status IN (
                          'reserved', 'applying', 'uncertain',
                          'reconciliation_required'
                      )
                      OR (
                          execution.status = 'succeeded'
                          AND execution.commit_outcome = 'committed'
                          AND sync.status IN ('pending', 'failed')
                      )
                  )
            ) OR EXISTS (
                SELECT 1 FROM schemii.bulk_jobs
                WHERE owner_id = %s AND workspace_id = %s
                  AND document->>'status' IN ('queued', 'running', 'cancelling', 'reconciliation_required')
            ) AS active
            """,
            (owner_id, workspace_id, owner_id, workspace_id),
        )
        if bool(cursor.fetchone()["active"]):
            raise WorkspaceMutationBlockedError(operation)
        return current

    def list_snapshots(self, owner_id: str) -> list[SnapshotWorkspaceSummary]:
        with self._transaction() as connection, connection.cursor() as cursor:
            return snapshot_store.summaries(cursor, owner_id)

    def get_snapshot_summary(self, owner_id: str, workspace_id: str) -> SnapshotWorkspaceSummary:
        with self._transaction() as connection, connection.cursor() as cursor:
            return snapshot_store.summary(cursor, owner_id, workspace_id)

    def create_snapshot(
        self, owner_id: str, *, name: str, binding: TargetBinding, catalog_json: str,
        expected_fingerprint: str, authorize: SnapshotAuthorizer, check: Callable[[], None],
    ) -> SnapshotWorkspace:
        name = prepare_snapshot(owner_id, name, binding, catalog_json, expected_fingerprint)
        # Service checks can acquire their own metadata connections. Keep both
        # admission and delivery outside our transaction, even for a one-slot pool.
        authorize(binding)
        with self._transaction() as connection:
            with connection.cursor() as cursor:
                # Only the local deadline and stop signal are safe to check
                # here. Pin the profile before waiting for the quota owner.
                check()
                snapshot_store.lock_profile(cursor, binding)
                check()
                ensure_local_metadata_user(cursor, owner_id)
                check()
                saved = snapshot_store.find(cursor, binding, expected_fingerprint, check=check)
                if saved is None:
                    self._check_workspace_capacity(cursor, owner_id)
                    check()
                    saved = snapshot_store.insert(
                        cursor, f"sw_{secrets.token_hex(16)}", name, binding, expected_fingerprint, catalog_json,
                    )
            # The INSERT itself can wait. Check after cursor exit, before commit.
            check()
        authorize(saved.binding)
        return saved

    def get_snapshot(
        self, owner_id: str, workspace_id: str, *, authorize: SnapshotAuthorizer,
    ) -> SnapshotWorkspace:
        expected = self.get_snapshot_summary(owner_id, workspace_id)
        authorize(expected.binding)
        with self._transaction() as connection, connection.cursor() as cursor:
            saved = snapshot_store.load(cursor, expected)
        authorize(saved.binding)
        return saved

    @contextmanager
    def _snapshot_design_cursor(
        self, binding: TargetBinding, *, authorize: SnapshotAuthorizer, check: Callable[[], None],
    ) -> Iterator[Any]:
        # Service authorization can need its own checkout. Only local budget
        # checks and same-cursor access checks may run inside the transaction.
        check()
        authorize(binding)
        check()
        with self._transaction() as connection:
            with connection.cursor() as cursor:
                check()
                yield cursor
            check()  # Include cursor exit and any write wait before commit.
        check()
        authorize(binding)
        check()

    def get_snapshot_design(
        self, owner_id: str, workspace_id: str, *,
        authorize: SnapshotAuthorizer, check: Callable[[], None],
    ) -> SnapshotDesignState:
        check()
        expected = self.get_snapshot_summary(owner_id, workspace_id)
        with self._snapshot_design_cursor(expected.binding, authorize=authorize, check=check) as cursor:
            return snapshot_store.load_design(cursor, expected, check=check)

    def save_snapshot_design(
        self, owner_id: str, workspace_id: str, *, expected_revision: int,
        binding: TargetBinding, source_fingerprint: str, design_json: str,
        session: WriteSession, authorize: SnapshotAuthorizer, check: Callable[[], None],
    ) -> SnapshotDesignState:
        check()
        prepare_snapshot_design(owner_id, binding, expected_revision, design_json)
        with self._snapshot_design_cursor(binding, authorize=authorize, check=check) as cursor:
            return snapshot_store.save_design(
                cursor, workspace_id, expected_revision=expected_revision, binding=binding,
                source_fingerprint=source_fingerprint, design_json=design_json,
                session=session, check=check,
            )

    def update_snapshot_layout(
        self, owner_id: str, workspace_id: str, request: SnapshotLayoutUpdate, *,
        authorize: SnapshotAuthorizer,
    ) -> SnapshotWorkspace:
        request = SnapshotLayoutUpdate.model_validate(request)
        expected = self.get_snapshot_summary(owner_id, workspace_id)
        authorize(expected.binding)
        with self._transaction() as connection, connection.cursor() as cursor:
            current = snapshot_store.load(cursor, expected, request)
            self._check_position_capacity(cursor, owner_id, workspace_id, len(request.tables))
            saved = snapshot_store.update_layout(cursor, current, request)
        authorize(saved.binding)
        return saved

    def delete_snapshot(self, owner_id: str, workspace_id: str, expected_revision: int) -> None:
        with self._transaction() as connection, connection.cursor() as cursor:
            snapshot_store.delete(cursor, owner_id, workspace_id, expected_revision)

    def count_for_connection(self, owner_id: str, connection_id: str) -> int:
        with self._transaction() as connection:
            with connection.cursor() as cursor:
                if is_file_id(connection_id):
                    return self._snapshot_count(cursor, owner_id, connection_id)
                cursor.execute(
                    """
                    SELECT count(*) AS workspace_count
                    FROM schemii.workspace_targets
                    WHERE connection_owner_id = %s AND connection_id = %s
                    """,
                    (owner_id, connection_id),
                )
                return int(cursor.fetchone()["workspace_count"])

    @staticmethod
    def _snapshot_count(cursor: Any, owner_id: str, connection_id: str) -> int:
        cursor.execute(
            """
            SELECT count(*) AS workspace_count FROM schemii.snapshot_workspaces
            WHERE connection_owner_id = %s AND connection_id = %s
            """,
            (owner_id, connection_id),
        )
        return int(cursor.fetchone()["workspace_count"])

    def dependencies_for_connection(
        self,
        owner_id: str,
        connection_id: str,
    ) -> tuple[ConnectionDependentResource, ...]:
        """Return exact workspace references and current lifecycle blockers."""

        with self._transaction() as connection:
            with connection.cursor() as cursor:
                if is_file_id(connection_id):
                    cursor.execute(
                        """
                        SELECT id, revision FROM schemii.snapshot_workspaces
                        WHERE connection_owner_id = %s AND connection_id = %s
                        ORDER BY created_at, id
                        """,
                        (owner_id, connection_id),
                    )
                    return tuple(
                        snapshot_dependency(self.dependency_name, row["id"], row["revision"], connection_id)
                        for row in cursor.fetchall()
                    )
                cursor.execute(
                    """
                    SELECT workspace.id,
                           workspace.revision,
                           workspace.name,
                           target.database_name,
                           target.namespace,
                           EXISTS (
                               SELECT 1
                               FROM schemii.migration_executions AS execution
                               LEFT JOIN schemii.migration_syncs AS sync
                                 ON sync.execution_id = execution.id
                               WHERE execution.owner_id = workspace.owner_id
                                 AND execution.workspace_id = workspace.id
                                 AND (
                                     execution.status IN (
                                         'reserved', 'applying', 'uncertain',
                                         'reconciliation_required'
                                     )
                                     OR (
                                         execution.status = 'succeeded'
                                         AND execution.commit_outcome = 'committed'
                                         AND sync.status IN ('pending', 'failed')
                                     )
                                 )
                           ) OR EXISTS (
                               SELECT 1 FROM schemii.bulk_jobs AS job
                               WHERE job.owner_id = workspace.owner_id AND job.workspace_id = workspace.id
                                 AND job.document->>'status' IN ('queued', 'running', 'cancelling', 'reconciliation_required')
                           ) AS deletion_blocked
                    FROM schemii.workspace_targets AS target
                    JOIN schemii.workspaces AS workspace
                      ON workspace.owner_id = target.owner_id
                     AND workspace.id = target.workspace_id
                    WHERE target.connection_owner_id = %s
                      AND target.connection_id = %s
                    ORDER BY workspace.created_at, workspace.id
                    """,
                    (owner_id, connection_id),
                )
                return tuple(
                    ConnectionDependentResource(
                        provider=self.dependency_name,
                        kind="workspace",
                        resource_id=row["id"],
                        revision=row["revision"],
                        name=row["name"],
                        target=f'{row["database_name"]}.{row["namespace"]}',
                        deletion_blocked=bool(row["deletion_blocked"]),
                        blocking_reason=(
                            "An active or unreconciled migration or bulk job must finish first."
                            if row["deletion_blocked"]
                            else None
                        ),
                    )
                    for row in cursor.fetchall()
                )

    @staticmethod
    def guard_connection_mutation(
        cursor: Any,
        owner_id: str,
        connection_id: str,
        operation: Literal["update", "delete"],
        changed_fields: frozenset[str] = frozenset(),
    ) -> None:
        """Join a connection mutation transaction to the execution lifecycle lock."""

        if is_file_id(connection_id):
            # The connection row is already locked against snapshot creation.
            count = PostgresWorkspaceRepository._snapshot_count(cursor, owner_id, connection_id)
            if count:
                raise ConnectionInUseError({PostgresWorkspaceRepository.dependency_name: count})
            return
        cursor.execute(
            """
            SELECT workspace.id
            FROM schemii.workspace_targets AS target
            JOIN schemii.workspaces AS workspace
              ON workspace.owner_id = target.owner_id
             AND workspace.id = target.workspace_id
            WHERE target.connection_owner_id = %s AND target.connection_id = %s
            ORDER BY workspace.id
            FOR UPDATE OF workspace
            """,
            (owner_id, connection_id),
        )
        workspace_count = len(cursor.fetchall())
        target_identity_fields = {"host", "port", "database", "username"}
        if workspace_count and (
            operation == "delete" or not target_identity_fields.isdisjoint(changed_fields)
        ):
            raise ConnectionInUseError(
                {PostgresWorkspaceRepository.dependency_name: workspace_count}
            )
        cursor.execute(
            """
            SELECT count(DISTINCT execution.workspace_id) AS active_count
            FROM schemii.migration_executions AS execution
            JOIN schemii.workspace_targets AS target
              ON target.owner_id = execution.owner_id
             AND target.workspace_id = execution.workspace_id
            LEFT JOIN schemii.migration_syncs AS sync
              ON sync.execution_id = execution.id
            WHERE target.connection_owner_id = %s AND target.connection_id = %s
              AND (
                  execution.status IN (
                      'reserved', 'applying', 'uncertain',
                      'reconciliation_required'
                  )
                  OR (
                      execution.status = 'succeeded'
                      AND execution.commit_outcome = 'committed'
                      AND sync.status IN ('pending', 'failed')
                  )
              )
            """,
            (owner_id, connection_id),
        )
        active_count = int(cursor.fetchone()["active_count"])
        if active_count:
            raise ConnectionInUseError(
                {PostgresWorkspaceRepository.dependency_name: active_count}
            )

    def _select_workspace(
        self,
        cursor: Any,
        owner_id: str,
        workspace_id: str,
    ) -> dict[str, Any] | None:
        cursor.execute(
            """
            SELECT workspace.*,
                   target.connection_id,
                   target.connection_owner_id,
                   target.database_name,
                   target.namespace
            FROM schemii.workspaces AS workspace
            LEFT JOIN schemii.workspace_targets AS target
              ON target.owner_id = workspace.owner_id
             AND target.workspace_id = workspace.id
            WHERE workspace.owner_id = %s AND workspace.id = %s
            """,
            (owner_id, workspace_id),
        )
        return cursor.fetchone()

    def _owner_positions(
        self,
        cursor: Any,
        owner_id: str,
    ) -> dict[str, list[TablePosition]]:
        cursor.execute(
            """
            SELECT workspace_id, table_name, x, y
            FROM schemii.workspace_table_positions
            WHERE owner_id = %s
            ORDER BY workspace_id, ordinal
            """,
            (owner_id,),
        )
        grouped: dict[str, list[TablePosition]] = defaultdict(list)
        for row in cursor.fetchall():
            grouped[row["workspace_id"]].append(self._position(row))
        return grouped

    def _workspace_positions(
        self,
        cursor: Any,
        owner_id: str,
        workspace_id: str,
    ) -> list[TablePosition]:
        cursor.execute(
            """
            SELECT table_name, x, y
            FROM schemii.workspace_table_positions
            WHERE owner_id = %s AND workspace_id = %s
            ORDER BY ordinal
            """,
            (owner_id, workspace_id),
        )
        return [self._position(row) for row in cursor.fetchall()]

    def _owner_column_orders(
        self,
        cursor: Any,
        owner_id: str,
    ) -> dict[str, list[TableColumnDisplayOrder]]:
        cursor.execute(
            """
            SELECT workspace_id, table_name, column_name, ordinal
            FROM schemii.workspace_table_column_orders
            WHERE owner_id = %s
            ORDER BY workspace_id, table_name, ordinal
            """,
            (owner_id,),
        )
        grouped: dict[str, dict[str, list[str]]] = defaultdict(
            lambda: defaultdict(list)
        )
        for row in cursor.fetchall():
            grouped[row["workspace_id"]][row["table_name"]].append(
                row["column_name"]
            )
        return {
            workspace_id: [
                TableColumnDisplayOrder(name=table_name, columns=columns)
                for table_name, columns in tables.items()
            ]
            for workspace_id, tables in grouped.items()
        }

    def _workspace_column_orders(
        self,
        cursor: Any,
        owner_id: str,
        workspace_id: str,
    ) -> list[TableColumnDisplayOrder]:
        cursor.execute(
            """
            SELECT table_name, column_name, ordinal
            FROM schemii.workspace_table_column_orders
            WHERE owner_id = %s AND workspace_id = %s
            ORDER BY table_name, ordinal
            """,
            (owner_id, workspace_id),
        )
        grouped: dict[str, list[str]] = defaultdict(list)
        for row in cursor.fetchall():
            grouped[row["table_name"]].append(row["column_name"])
        return [
            TableColumnDisplayOrder(name=table_name, columns=columns)
            for table_name, columns in grouped.items()
        ]

    def _owner_import_summaries(
        self,
        cursor: Any,
        owner_id: str,
    ) -> dict[str, WorkspaceImportSummary]:
        cursor.execute(
            """
            SELECT workspace_id, catalog_fingerprint, catalog_captured_at,
                   complete, imported_objects, issues,
                   safety_evidence_version, migration_guidance
            FROM schemii.workspace_design_imports
            WHERE owner_id = %s
            ORDER BY workspace_id
            """,
            (owner_id,),
        )
        return {
            row["workspace_id"]: self._import_summary(row)
            for row in cursor.fetchall()
        }

    def _workspace_import_summary(
        self,
        cursor: Any,
        owner_id: str,
        workspace_id: str,
    ) -> WorkspaceImportSummary | None:
        cursor.execute(
            """
            SELECT catalog_fingerprint, catalog_captured_at,
                   complete, imported_objects, issues,
                   safety_evidence_version, migration_guidance
            FROM schemii.workspace_design_imports
            WHERE owner_id = %s AND workspace_id = %s
            """,
            (owner_id, workspace_id),
        )
        row = cursor.fetchone()
        return self._import_summary(row) if row is not None else None

    @contextmanager
    def _transaction(self) -> Iterator[Any]:
        try:
            connection = self._connection_factory()
        except Exception as error:
            raise WorkspaceStorageUnavailableError(
                "Saved Schemii workspaces are temporarily unavailable"
            ) from error
        try:
            yield connection
            connection.commit()
        except (
            WorkspaceRepositoryError,
            WriteCancelledError,
            SessionEndedError,
            SnapshotReadError,
            BackendUnavailableError,
            ConnectionTargetForbiddenError,
            ConnectionNotFoundError,
        ):
            connection.rollback()
            raise
        except Exception as error:
            connection.rollback()
            raise WorkspaceStorageUnavailableError(
                "Saved Schemii workspaces are temporarily unavailable"
            ) from error
        finally:
            connection.close()

    @staticmethod
    def _position(row: dict[str, Any]) -> TablePosition:
        return TablePosition(
            name=row["table_name"],
            x=float(row["x"]),
            y=float(row["y"]),
        )

    @staticmethod
    def _workspace(
        row: dict[str, Any],
        positions: list[TablePosition],
        column_orders: list[TableColumnDisplayOrder],
        import_summary: WorkspaceImportSummary | None,
    ) -> SchemiiWorkspace:
        return SchemiiWorkspace(
            id=row["id"],
            revision=row["revision"],
            name=row["name"],
            connection_id=row["connection_id"],
            connection_owner_id=row.get("connection_owner_id"),
            database=row["database_name"],
            namespace=row["namespace"],
            tables=positions,
            column_orders=column_orders,
            import_summary=import_summary,
            portable_warnings=row["portable_warnings"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    @staticmethod
    def _import_summary(row: dict[str, Any]) -> WorkspaceImportSummary:
        imported_objects = row["imported_objects"]
        issues = row["issues"]
        if isinstance(imported_objects, str):
            imported_objects = json.loads(imported_objects)
        if isinstance(issues, str):
            issues = json.loads(issues)
        return WorkspaceImportSummary(
            catalog_fingerprint=row["catalog_fingerprint"],
            catalog_captured_at=row["catalog_captured_at"],
            complete=row["complete"],
            imported_objects=imported_objects,
            issues=[WorkspaceImportIssue.model_validate(issue) for issue in issues],
            safety_evidence_version=row["safety_evidence_version"],
            migration_guidance=row["migration_guidance"],
        )
