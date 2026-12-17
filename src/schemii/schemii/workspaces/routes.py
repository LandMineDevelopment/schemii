"""Schemii workspace lifecycle routes and retained prototype adapters."""

from fastapi import APIRouter, Depends, Query, Request, Response, status
from pydantic import Field

from schemii.common.api.errors import ApiProblem
from schemii.common.api.models import ApiModel
from schemii.common.connections.operations import TargetBinding, TargetOperation
from schemii.common.connections.routes import discovery_errors
from schemii.common.connections.service import LockedConnection, ProductConnectionAccess
from schemii.common.connections.store import WriteCheck
from schemii.common.metadata.models import Principal, get_current_principal
from schemii.common.metadata.limit_events import LimitEventNotice
from schemii.common.postgres.models import PostgresCatalog
from schemii.schemii.ai.source_decision import ApprovedSource, check_approved_sources
from schemii.schemii.designs.models import SchemiiDesign, SchemiiDesignLayout
from schemii.schemii.designs.store import DesignRepository
from schemii.schemii.migrations.service import MigrationServiceError

from .models import (
    SchemiiWorkspace,
    SchemiiWorkspaceCreate,
    SchemiiPostgresWorkspaceOpen,
    SchemiiWorkspaceLayoutUpdate,
    TableColumnDisplayOrder,
    TablePosition,
    WorkspaceCreateRecord,
    WorkspaceMetadataUpdate,
)
from .store import (
    WorkspaceConflictError,
    WorkspaceLayoutGuard,
    WorkspaceMutationGuard,
    WorkspaceLimitError,
    WorkspaceNotFoundError,
    WorkspaceRepository,
    WorkspaceMutationBlockedError,
    WorkspaceTarget,
    WorkspaceTargetExistsError,
)


router = APIRouter(prefix="/workspaces", tags=["schemii-workspaces"])
legacy_design_router = APIRouter(
    prefix="/workspaces",
    tags=["schemii-schema-design"],
)
legacy_database_browser_router = APIRouter(
    prefix="/workspaces",
    tags=["schemii-database-browser"],
)


class WorkspaceListResponse(ApiModel):
    """Owner-visible Schemii workspaces."""

    workspaces: list[SchemiiWorkspace]


class WorkspaceCatalogResponse(ApiModel):
    """Live PostgreSQL catalog paired with a workspace's usable positions."""

    workspace: SchemiiWorkspace
    catalog: PostgresCatalog
    positions: list[TablePosition]


class SchemiiPostgresWorkspaceResponse(ApiModel):
    """The one personal design for an exact saved PostgreSQL account and schema."""

    created: bool
    workspace: SchemiiWorkspace
    design: SchemiiDesign
    layout: SchemiiDesignLayout


class WorkspaceMutationPrincipal(Principal):
    """Server-only guard for approved workspace metadata changes."""

    guard: WorkspaceMutationGuard = Field(exclude=True, repr=False)


class AssistantWorkspacePrincipal(Principal):
    """Only server-side assistant dispatch supplies evidence of the approved target."""

    target: TargetBinding = Field(exclude=True, repr=False)
    sources: tuple[ApprovedSource, ...] = Field(default=(), exclude=True, repr=False)
    check_turn: WriteCheck | None = Field(default=None, exclude=True, repr=False)


def _assistant_target(principal: Principal) -> TargetBinding | None:
    return principal.target if isinstance(principal, AssistantWorkspacePrincipal) else None


def _workspaces(request: Request) -> WorkspaceRepository:
    return request.app.state.services.workspaces


def _connections(request: Request) -> ProductConnectionAccess:
    return request.app.state.services.connections.for_product("schemii")


def _check_assistant_access(
    request: Request, principal: Principal, *, locked: LockedConnection | None = None,
) -> None:
    """Recheck assistant permission after waiting for the target and before saving."""
    if isinstance(principal, AssistantWorkspacePrincipal):
        access = _connections(request)
        access.check_operation(
            principal.user_id, principal.target.identity.profile_id, TargetOperation.AI_READ,
            expected=principal.target, locked=locked,
        )
        check_approved_sources(access, principal.user_id, principal.sources, locked=locked)


def _catalog_admission(request: Request, principal: Principal):
    if isinstance(principal, AssistantWorkspacePrincipal):
        return lambda: _check_assistant_access(request, principal)
    return None


def _designs(request: Request) -> DesignRepository:
    return request.app.state.services.designs


def _workspace_not_found(error: WorkspaceNotFoundError) -> ApiProblem:
    return ApiProblem(404, "workspace_not_found", str(error))


def _require_workspace_target(
    workspace: SchemiiWorkspace, binding: TargetBinding, database: str, namespace: str | None = None,
) -> None:
    if (
        workspace.connection_id != binding.identity.profile_id
        or (workspace.connection_owner_id or binding.actor_id) != binding.identity.owner_id
        or workspace.database != database
        or workspace.namespace is None
        or (namespace is not None and workspace.namespace != namespace)
    ):
        raise ApiProblem(409, "workspace_target_changed", "The workspace connection identity changed")


def _recheck_catalog_access(
    request: Request, principal: Principal, binding: TargetBinding,
    *, locked: LockedConnection | None = None,
) -> None:
    """Both the original catalog operation and assistant access must still be allowed."""
    _connections(request).check_operation(
        principal.user_id, binding.identity.profile_id, TargetOperation.INSPECT_CATALOG,
        expected=binding, locked=locked,
    )
    _check_assistant_access(request, principal, locked=locked)


def _workspace_limit(error: WorkspaceLimitError) -> ApiProblem:
    limit_name = {
        "workspace": "resources.maximum_workspaces_per_user",
        "table position": "workspace_layout.maximum_table_positions",
        "column display order": "workspace_layout.maximum_column_display_orders",
    }.get(error.category, f"workspace.{error.category}")
    return ApiProblem(
        409,
        "workspace_limit_reached",
        f"The {error.category} limit of {error.limit} has been reached. Remove unused {error.category} data or ask the administrator to raise {limit_name}.",
        details={"resource": error.category, "limitName": limit_name, "limit": error.limit, "observed": error.limit},
        limit_event=LimitEventNotice(
            resource=error.category.replace(" ", "_"),
            limit_name=limit_name,
            configured_limit=error.limit,
            observed_value=error.limit,
        ),
    )


def _workspace_conflict(error: WorkspaceConflictError) -> ApiProblem:
    return ApiProblem(
        409,
        "workspace_conflict",
        str(error),
        details={"currentRevision": error.current_revision},
    )


def _reconcile_column_orders(
    workspace: SchemiiWorkspace,
    catalog: PostgresCatalog,
) -> list[TableColumnDisplayOrder]:
    """Keep saved live names in preference order and append new columns by attnum."""

    saved = {order.name: order.columns for order in workspace.column_orders}
    reconciled: list[TableColumnDisplayOrder] = []
    for table in catalog.tables:
        preferred = saved.get(table.name)
        if preferred is None:
            continue
        physical = [
            column.name
            for column in sorted(table.columns, key=lambda item: item.ordinal)
        ]
        live = set(physical)
        ordered = [column for column in preferred if column in live]
        included = set(ordered)
        ordered.extend(column for column in physical if column not in included)
        reconciled.append(TableColumnDisplayOrder(name=table.name, columns=ordered))
    return reconciled


@router.get("", response_model=WorkspaceListResponse)
def list_workspaces(
    request: Request,
    principal: Principal = Depends(get_current_principal),
) -> WorkspaceListResponse:
    """List Schemii workspaces belonging to the current owner."""

    return WorkspaceListResponse(
        workspaces=_workspaces(request).list(principal.user_id)
    )


@router.post("", response_model=SchemiiWorkspace, status_code=status.HTTP_201_CREATED)
def create_workspace(
    body: SchemiiWorkspaceCreate,
    request: Request,
    principal: Principal = Depends(get_current_principal),
) -> SchemiiWorkspace:
    """Create a database-independent editable design."""

    try:
        with discovery_errors():
            return _workspaces(request).create(
                principal.user_id,
                WorkspaceCreateRecord(name=body.name),
                guard=principal.guard if isinstance(principal, WorkspaceMutationPrincipal) else None,
            )
    except WorkspaceLimitError as error:
        raise _workspace_limit(error) from error


@router.post(
    "/postgres",
    response_model=SchemiiPostgresWorkspaceResponse,
    responses={201: {"description": "A new personal target design was imported."}},
)
def open_postgres_workspace(
    body: SchemiiPostgresWorkspaceOpen,
    request: Request,
    response: Response,
    principal: Principal = Depends(get_current_principal),
) -> SchemiiPostgresWorkspaceResponse:
    """Open an existing personal target design or import it exactly once."""

    actor = principal.user_id
    access = _connections(request)
    operation = TargetOperation.INSPECT_CATALOG
    try:
        with discovery_errors(), access.use_operation(
            actor, body.connection_id, operation, request.app.state.services.postgres,
            expected=_assistant_target(principal),
            check_access=_catalog_admission(request, principal),
        ) as target:
            binding = target.binding
            database = target.connection.database
            workspace = _workspaces(request).find_by_target(
                actor, body.connection_id, database, body.namespace
            )
            created = False
            if workspace is None:
                _recheck_catalog_access(request, principal, binding)
                catalog = request.app.state.services.postgres.introspect(
                    target.connection, body.namespace
                )
                _check_assistant_access(request, principal)
                migrations = request.app.state.services.migrations
                assert migrations is not None
                try:
                    workspace = migrations.create_import_workspace(
                        actor,
                        WorkspaceCreateRecord(
                            name=f"{database}.{body.namespace}",
                            connection_id=body.connection_id,
                            connection_owner_id=binding.identity.owner_id,
                            database=database,
                            namespace=body.namespace,
                        ),
                        binding,
                        catalog,
                        expected=_assistant_target(principal),
                        sources=principal.sources if isinstance(principal, AssistantWorkspacePrincipal) else (),
                        check_turn=principal.check_turn if isinstance(principal, AssistantWorkspacePrincipal) else None,
                    )
                    created = True
                    response.status_code = status.HTTP_201_CREATED
                except WorkspaceTargetExistsError as error:
                    workspace = error.workspace
            # A concurrent import must agree on the profile owner too.
            _require_workspace_target(workspace, binding, database, body.namespace)
            design = _designs(request).get(actor, workspace.id)
            layout = _designs(request).get_layout(actor, workspace.id)
            _recheck_catalog_access(request, principal, binding)
            return SchemiiPostgresWorkspaceResponse(
                created=created, workspace=workspace, design=design, layout=layout
            )
    except WorkspaceLimitError as error:
        raise _workspace_limit(error) from error
    except MigrationServiceError as error:
        raise ApiProblem(
            error.status,
            error.code,
            str(error),
            details=error.details,
            retryable=error.retryable,
        ) from error


@router.patch("/{workspace_id}", response_model=SchemiiWorkspace)
def update_workspace_metadata(
    workspace_id: str,
    body: WorkspaceMetadataUpdate,
    request: Request,
    principal: Principal = Depends(get_current_principal),
) -> SchemiiWorkspace:
    """Rename an owner-scoped workspace without altering its database identity."""
    try:
        with discovery_errors():
            return _workspaces(request).rename(
                principal.user_id, workspace_id, body,
                guard=principal.guard if isinstance(principal, WorkspaceMutationPrincipal) else None,
            )
    except WorkspaceNotFoundError as error:
        raise _workspace_not_found(error) from error
    except WorkspaceConflictError as error:
        raise _workspace_conflict(error) from error


@router.get("/{workspace_id}", response_model=SchemiiWorkspace)
def get_workspace(
    workspace_id: str,
    request: Request,
    principal: Principal = Depends(get_current_principal),
) -> SchemiiWorkspace:
    """Return one workspace and the target identity fixed when it was created."""

    try:
        return _workspaces(request).get(principal.user_id, workspace_id)
    except WorkspaceNotFoundError as error:
        raise _workspace_not_found(error) from error


def _validate_layout_tables(
    body: SchemiiWorkspaceLayoutUpdate, catalog: PostgresCatalog,
) -> None:
    """Check positions and display orders against the same live tables."""
    live_tables = {table.name: table for table in catalog.tables}
    unknown_tables = sorted(
        table.name for table in body.tables if table.name not in live_tables
    )
    if unknown_tables:
        raise ApiProblem(
            422,
            "table_not_found",
            "Layout positions may reference only live PostgreSQL tables",
            details={"tables": unknown_tables},
        )

    mismatches = []
    for order in body.column_orders or ():
        table = live_tables.get(order.name)
        if table is None:
            missing = []
            unknown = order.columns
        else:
            expected = {column.name for column in table.columns}
            supplied = set(order.columns)
            missing = sorted(expected - supplied)
            unknown = sorted(supplied - expected)
            if not missing and not unknown:
                continue
        mismatches.append(
            {
                "table": order.name,
                "missingColumns": missing,
                "unknownColumns": unknown,
            }
        )
    if mismatches:
        raise ApiProblem(
            422,
            "column_order_mismatch",
            "Custom display order must contain every live table column exactly once",
            details={"tables": mismatches},
        )


@legacy_design_router.put(
    "/{workspace_id}/layout",
    response_model=SchemiiWorkspace,
    deprecated=True,
)
def update_workspace_layout(
    workspace_id: str,
    body: SchemiiWorkspaceLayoutUpdate,
    request: Request,
    principal: Principal = Depends(get_current_principal),
) -> SchemiiWorkspace:
    """Validate revisions and live table names before saving layout positions."""

    try:
        workspace = _workspaces(request).get(principal.user_id, workspace_id)
        if workspace.revision != body.expected_revision:
            raise WorkspaceConflictError(workspace.revision)
        if workspace.connection_id is None:
            # TODO(schemii-local-layout): Validate positions against persisted
            # desired-design object IDs once the design repository is implemented.
            raise ApiProblem(
                501,
                "planned_capability",
                "Local workspace layout requires the planned design repository",
                details={"capability": "schemii.local-layout", "status": "planned"},
            )
        with discovery_errors(), _connections(request).use_operation(
            principal.user_id,
            workspace.connection_id,
            TargetOperation.INSPECT_CATALOG,
            request.app.state.services.postgres,
            expected=_assistant_target(principal),
            check_access=_catalog_admission(request, principal),
        ) as target:
            connection = target.connection
            _require_workspace_target(workspace, target.binding, connection.database)
            if connection.revision != body.expected_connection_revision:
                raise ApiProblem(
                    409,
                    "connection_conflict",
                    "The workspace connection changed before the layout could be saved",
                    details={"currentRevision": connection.revision},
                )
            _check_assistant_access(request, principal)
            catalog = request.app.state.services.postgres.introspect(
                connection,
                workspace.namespace,
            )
            _recheck_catalog_access(request, principal, target.binding)
            _require_workspace_target(workspace, target.binding, catalog.database, catalog.namespace)
            _validate_layout_tables(body, catalog)
            saved = _workspaces(request).update_layout(
                principal.user_id, workspace_id, body,
                guard=WorkspaceLayoutGuard(
                    target=WorkspaceTarget.from_workspace(workspace),
                    check_turn=principal.check_turn if isinstance(principal, AssistantWorkspacePrincipal) else None,
                    authorize=lambda locked: _recheck_catalog_access(
                        request, principal, target.binding, locked=locked,
                    ),
                ),
            )
            _recheck_catalog_access(request, principal, target.binding)
            return saved
    except WorkspaceNotFoundError as error:
        raise _workspace_not_found(error) from error
    except WorkspaceConflictError as error:
        raise _workspace_conflict(error) from error
    except WorkspaceLimitError as error:
        raise _workspace_limit(error) from error


@router.delete("/{workspace_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_workspace(
    workspace_id: str,
    request: Request,
    expected_revision: int = Query(alias="expectedRevision", ge=1),
    principal: Principal = Depends(get_current_principal),
) -> Response:
    """Delete a workspace when its expected revision still matches."""

    try:
        with discovery_errors():
            _workspaces(request).delete(
                principal.user_id, workspace_id, expected_revision,
                guard=principal.guard if isinstance(principal, WorkspaceMutationPrincipal) else None,
            )
    except WorkspaceNotFoundError as error:
        raise _workspace_not_found(error) from error
    except WorkspaceConflictError as error:
        raise _workspace_conflict(error) from error
    except WorkspaceMutationBlockedError as error:
        raise ApiProblem(
            409,
            "workspace_mutation_blocked",
            str(error),
            details={"operation": error.operation},
        ) from error
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@legacy_database_browser_router.get(
    "/{workspace_id}/catalog",
    response_model=WorkspaceCatalogResponse,
)
def get_workspace_catalog(
    workspace_id: str,
    request: Request,
    principal: Principal = Depends(get_current_principal),
) -> WorkspaceCatalogResponse:
    """Read the live PostgreSQL catalog and pair it with valid saved positions."""

    try:
        workspace = _workspaces(request).get(principal.user_id, workspace_id)
    except WorkspaceNotFoundError as error:
        raise _workspace_not_found(error) from error
    if workspace.connection_id is None:
        raise ApiProblem(
            409,
            "workspace_target_required",
            "Database catalogs are available only in PostgreSQL-backed workspaces",
        )
    with discovery_errors(), _connections(request).use_operation(
        principal.user_id,
        workspace.connection_id,
        TargetOperation.INSPECT_CATALOG,
        request.app.state.services.postgres,
        expected=_assistant_target(principal),
        check_access=_catalog_admission(request, principal),
    ) as target:
        connection = target.connection
        _require_workspace_target(workspace, target.binding, connection.database)
        _check_assistant_access(request, principal)
        catalog = request.app.state.services.postgres.introspect(
            connection,
            workspace.namespace,
        )
        _require_workspace_target(workspace, target.binding, catalog.database, catalog.namespace)
        binding = target.binding
    live_tables = {table.name for table in catalog.tables}
    positions = [
        position
        for position in workspace.tables
        if position.name in live_tables
    ]
    workspace = workspace.model_copy(
        update={"column_orders": _reconcile_column_orders(workspace, catalog)},
        deep=True,
    )
    with discovery_errors():
        _recheck_catalog_access(request, principal, binding)
    return WorkspaceCatalogResponse(
        workspace=workspace,
        catalog=catalog,
        positions=positions,
    )
