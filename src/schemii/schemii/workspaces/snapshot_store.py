"""Snapshot operations on the workspace repository's current metadata cursor.

No file access, pool checkout or service callback is allowed in these functions.
The owner lock serializes both kinds of workspace against the same quotas.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from typing import Any, Literal

from schemii.common.auth.service import AuthService
from schemii.common.auth.sessions import WriteSession
from schemii.common.backends import TargetIdentity, TargetResource
from schemii.common.backends.files import WorkingError
from schemii.common.connections.operations import TargetBinding

from .snapshot_design import SnapshotDesignState
from .snapshot_models import (
    SnapshotLayoutUpdate,
    SnapshotWorkspace,
    SnapshotWorkspaceSummary,
    valid_diagram_binding,
)
from .store import (
    WorkspaceConflictError,
    WorkspaceNotFoundError,
    WorkspaceRepositoryError,
    WorkspaceStorageUnavailableError,
    require_snapshot_source,
    saved_snapshot_design,
    snapshot_source_names,
    validate_snapshot_layout,
)


# The private index is safe to resolve before authorizing the saved binding.
# Never select the document or the layout until the role check succeeds.
# The FK pins the immutable profile backend. Lock only the workspace here,
# especially on owner deletion where no profile lock is needed.
_INDEX = """
    SELECT w.id, w.owner_id, w.name, w.revision, w.created_at, w.updated_at, w.fingerprint,
           w.connection_owner_id, w.connection_id, w.connection_revision,
           w.snapshot_id, w.generation, w.writable_id, p.backend, p.profile_version
    FROM schemii.snapshot_workspaces AS w
    JOIN metadata.postgres_connections AS p
      ON (p.owner_id, p.id) = (w.connection_owner_id, w.connection_id)
    WHERE w.owner_id = %s
"""


def _missing() -> WorkspaceNotFoundError:
    return WorkspaceNotFoundError("Snapshot workspace was not found")


class _QuarantinedWorkspace(WorkingError, WorkspaceRepositoryError):
    """Preserve the working-copy refusal through workspace transaction rollback."""

    def __init__(self) -> None:
        super().__init__("working_quarantined")


def _quarantined(cursor: Any, binding: TargetBinding) -> bool:
    if binding.identity.role != "working":
        return False
    cursor.execute(
        "SELECT schemii.working_resource_quarantined(%s) AS blocked",
        (binding.identity.resource.parts[0],),
    )
    return cursor.fetchone()["blocked"]


def _summary(row: dict[str, Any]) -> SnapshotWorkspaceSummary:
    actor = row["owner_id"]
    working = row["writable_id"] is not None
    if row["profile_version"] != 1 or working == (row["snapshot_id"] is not None):
        raise WorkspaceStorageUnavailableError("Invalid saved diagram source")
    resource_id = row["writable_id"] if working else row["snapshot_id"]
    identity = TargetIdentity(
        resource=TargetResource(row["backend"], (resource_id,), row["generation"]),
        owner_id=row["connection_owner_id"],
        profile_id=row["connection_id"],
        revision=row["connection_revision"],
        role="working" if working else "read_only",
    )
    binding = TargetBinding(actor, "schemii", identity)
    if not valid_diagram_binding(actor, binding):
        raise WorkspaceStorageUnavailableError("Invalid saved snapshot binding")
    return SnapshotWorkspaceSummary(
        id=row["id"],
        revision=row["revision"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
        name=row["name"],
        binding=binding,
        fingerprint=row["fingerprint"],
    )


def summaries(cursor: Any, owner_id: str) -> list[SnapshotWorkspaceSummary]:
    cursor.execute(_INDEX + " ORDER BY w.created_at, w.id", (owner_id,))
    return [_summary(row) for row in cursor.fetchall()]


def summary(
    cursor: Any,
    owner_id: str,
    workspace_id: str,
    *,
    lock: Literal["share", "update"] | None = None,
) -> SnapshotWorkspaceSummary:
    clause = {None: "", "share": " FOR SHARE OF w", "update": " FOR UPDATE OF w"}[lock]
    cursor.execute(
        _INDEX + " AND w.id = %s" + clause,
        (owner_id, workspace_id),
    )
    row = cursor.fetchone()
    if row is None:
        raise _missing()
    return _summary(row)


def lock_profile(cursor: Any, binding: TargetBinding) -> None:
    """Pin the source, including snapshot generation, against mutation and deletion."""
    identity = binding.identity
    cursor.execute(
        """
        SELECT id FROM metadata.postgres_connections
        WHERE owner_id = %s AND id = %s AND revision = %s
          AND ownership = 'schemii' AND backend = %s AND profile_version = 1
          AND coalesce(snapshot_id, writable_id, resource_id) = %s
          AND generation IS NOT DISTINCT FROM %s
        FOR SHARE
        """,
        (
            identity.owner_id,
            identity.profile_id,
            identity.revision,
            identity.resource.backend,
            identity.resource.parts[0],
            identity.resource.generation,
        ),
    )
    if cursor.fetchone() is None:
        raise _missing()


def _lock_grant(cursor: Any, binding: TargetBinding) -> None:
    """Recheck the enabled account and same-role grant after all other waits."""
    if not AuthService.lock_authoring_grant(
        cursor, binding.actor_id, binding.identity.profile_id, "schemii"
    ):
        raise _missing()


def _document(
    cursor: Any,
    current: SnapshotWorkspaceSummary,
    request: SnapshotLayoutUpdate | None = None,
) -> SnapshotWorkspace:
    cursor.execute(
        """
        SELECT catalog::text AS catalog_json, tables FROM schemii.snapshot_workspaces
        WHERE owner_id = %s AND id = %s AND revision = %s
        """,
        (current.binding.actor_id, current.id, current.revision),
    )
    return _workspace(current, cursor.fetchone(), request)


def _workspace(
    current: SnapshotWorkspaceSummary,
    row: dict[str, Any] | None,
    request: SnapshotLayoutUpdate | None = None,
) -> SnapshotWorkspace:
    if row is None:
        raise _missing()
    names = snapshot_source_names(current, row["catalog_json"])
    layout = SnapshotLayoutUpdate(
        expected_revision=current.revision, tables=row["tables"]
    )
    if any(p.name not in names for p in layout.tables):
        raise WorkspaceStorageUnavailableError("Invalid saved snapshot document")
    if request is not None:
        validate_snapshot_layout(current.revision, request, names)
    return SnapshotWorkspace(
        id=current.id,
        revision=current.revision,
        name=current.name,
        created_at=current.created_at,
        updated_at=current.updated_at,
        binding=current.binding,
        fingerprint=current.fingerprint,
        catalog_json=row["catalog_json"],
        tables=layout.tables,
    )


def _locked_summary(
    cursor: Any,
    workspace_id: str,
    binding: TargetBinding,
    source_fingerprint: str,
    *,
    write: bool,
    check: Callable[[], None],
) -> SnapshotWorkspaceSummary:
    # All writers use the same profile -> quota owner -> workspace order as
    # import. An existing workspace always has an owner, never recreate one.
    lock_profile(cursor, binding)
    check()
    if write:
        cursor.execute(
            "SELECT id FROM metadata.users WHERE id = %s FOR UPDATE",
            (binding.actor_id,),
        )
        check()
        if cursor.fetchone() is None:
            raise _missing()
    current = summary(
        cursor,
        binding.actor_id,
        workspace_id,
        lock="update" if write else "share",
    )
    check()
    require_snapshot_source(current, binding, source_fingerprint)
    _lock_grant(cursor, current.binding)
    check()
    return current


def load(
    cursor: Any,
    expected: SnapshotWorkspaceSummary,
    request: SnapshotLayoutUpdate | None = None,
) -> SnapshotWorkspace:
    current = _locked_summary(
        cursor,
        expected.id,
        expected.binding,
        expected.fingerprint,
        write=request is not None,
        check=lambda: None,
    )
    return _document(cursor, current, request)


def load_design(
    cursor: Any, expected: SnapshotWorkspaceSummary, *, check: Callable[[], None]
) -> SnapshotDesignState:
    current = _locked_summary(
        cursor,
        expected.id,
        expected.binding,
        expected.fingerprint,
        write=False,
        check=check,
    )
    cursor.execute(
        """
        SELECT catalog::text AS catalog_json, tables, desired_design::text AS design_json
        FROM schemii.snapshot_workspaces
        WHERE owner_id = %s AND id = %s AND revision = %s
        """,
        (current.binding.actor_id, current.id, current.revision),
    )
    row = cursor.fetchone()
    check()
    workspace = _workspace(current, row)
    check()
    return saved_snapshot_design(workspace, row["design_json"])


def save_design(
    cursor: Any,
    workspace_id: str,
    *,
    expected_revision: int,
    binding: TargetBinding,
    source_fingerprint: str,
    design_json: str,
    session: WriteSession,
    check: Callable[[], None],
) -> SnapshotDesignState:
    current = _locked_summary(
        cursor,
        workspace_id,
        binding,
        source_fingerprint,
        write=True,
        check=check,
    )
    # Skip private document parsing for a stale edit, but never expose a
    # revision to a session lost while waiting for the workspace or grant.
    workspace = (
        _document(cursor, current) if current.revision == expected_revision else None
    )
    check()
    blocked = workspace is not None and _quarantined(cursor, current.binding)
    session.require_on_cursor(cursor, binding.actor_id, pin=False)
    check()
    if workspace is None:
        raise WorkspaceConflictError(current.revision)
    if blocked:
        raise _QuarantinedWorkspace()
    cursor.execute(
        """
        UPDATE schemii.snapshot_workspaces
        SET desired_design = %s::json, revision = revision + 1, updated_at = clock_timestamp()
        WHERE owner_id = %s AND id = %s AND revision = %s
        RETURNING revision, updated_at
        """,
        (design_json, binding.actor_id, workspace_id, expected_revision),
    )
    row = cursor.fetchone()
    check()
    if row is None:
        raise _missing()
    session.require_on_cursor(cursor, binding.actor_id, pin=True)
    check()
    return SnapshotDesignState(
        replace(workspace, revision=row["revision"], updated_at=row["updated_at"]),
        design_json,
    )


def find(
    cursor: Any, binding: TargetBinding, fingerprint: str, *, check: Callable[[], None]
) -> SnapshotWorkspace | None:
    """Called with the profile and quota owner locked, before consuming capacity."""
    identity = binding.identity
    cursor.execute(
        _INDEX
        + """
        AND w.connection_id = %s AND w.connection_revision = %s AND w.fingerprint = %s
        FOR SHARE OF w
        """,
        (binding.actor_id, identity.profile_id, identity.revision, fingerprint),
    )
    row = cursor.fetchone()
    check()
    _lock_grant(cursor, binding)
    check()
    if row is None:
        return None
    current = _summary(row)
    if current.binding != binding:
        raise _missing()
    return _document(cursor, current)


def insert(
    cursor: Any,
    workspace_id: str,
    name: str,
    binding: TargetBinding,
    fingerprint: str,
    catalog_json: str,
) -> SnapshotWorkspace:
    identity = binding.identity
    working = identity.role == "working"
    cursor.execute(
        """
        INSERT INTO schemii.snapshot_workspaces (
            id, owner_id, name, connection_owner_id, connection_id, connection_revision,
            snapshot_id, generation, writable_id, fingerprint, catalog
        ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s::json)
        RETURNING created_at, updated_at, revision
        """,
        (
            workspace_id,
            binding.actor_id,
            name,
            identity.owner_id,
            identity.profile_id,
            identity.revision,
            None if working else identity.resource.parts[0],
            identity.resource.generation,
            identity.resource.parts[0] if working else None,
            fingerprint,
            catalog_json,
        ),
    )
    row = cursor.fetchone()
    return SnapshotWorkspace(
        id=workspace_id,
        revision=row["revision"],
        name=name,
        created_at=row["created_at"],
        updated_at=row["updated_at"],
        binding=binding,
        fingerprint=fingerprint,
        catalog_json=catalog_json,
        tables=(),
    )


def update_layout(
    cursor: Any, current: SnapshotWorkspace, request: SnapshotLayoutUpdate
) -> SnapshotWorkspace:
    if _quarantined(cursor, current.binding):
        raise _QuarantinedWorkspace()
    cursor.execute(
        """
        UPDATE schemii.snapshot_workspaces
        SET tables = %s::jsonb, revision = revision + 1, updated_at = clock_timestamp()
        WHERE owner_id = %s AND id = %s AND revision = %s
        RETURNING revision, updated_at
        """,
        (
            request.tables_json(),
            current.binding.actor_id,
            current.id,
            request.expected_revision,
        ),
    )
    row = cursor.fetchone()
    return replace(
        current,
        revision=row["revision"],
        updated_at=row["updated_at"],
        tables=request.tables,
    )


def delete(
    cursor: Any, owner_id: str, workspace_id: str, expected_revision: int
) -> None:
    current = summary(cursor, owner_id, workspace_id, lock="update")
    if current.revision != expected_revision:
        raise WorkspaceConflictError(current.revision)
    if _quarantined(cursor, current.binding):
        # Owners may remove unprotected diagrams after revocation. Only a
        # current author may learn why a protected working copy is locked.
        _lock_grant(cursor, current.binding)
        raise _QuarantinedWorkspace()
    cursor.execute(
        "DELETE FROM schemii.snapshot_workspaces WHERE owner_id = %s AND id = %s",
        (owner_id, workspace_id),
    )
