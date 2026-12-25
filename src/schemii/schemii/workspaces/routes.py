"""Schemii workspace lifecycle routes and retained prototype adapters."""

from collections.abc import Callable

from fastapi import APIRouter, Depends, Query, Request, Response, status
from pydantic import Field

from schemii.common.api.errors import ApiProblem
from schemii.common.api.models import ApiModel
from schemii.common.backends import TargetOperation
from schemii.common.backends.schema import SchemaModel
from schemii.common.connections.operations import TargetBinding
from schemii.common.connections.routes import discovery_errors
from schemii.common.connections.service import LockedConnection, ProductConnectionAccess
from schemii.common.connections.store import WriteCheck
from schemii.common.metadata.models import Principal, get_current_principal
from schemii.common.metadata.limit_events import LimitEventNotice
from schemii.schemii.ai.source_decision import ApprovedSource, check_approved_sources
from schemii.schemii.catalog.service import (
    inspect_readable_catalog, inspect_workspace_catalog, visible_catalog_document,
)
from schemii.schemii.designs.models import SchemiiDesign, SchemiiDesignLayout
from schemii.schemii.designs.store import DesignRepository
from schemii.schemii.migrations.service import MigrationServiceError

from .models import (
    MAX_LAYOUT_TABLES,
    SchemiiWorkspace,
    SchemiiWorkspaceCreate,
    SchemiiPostgresWorkspaceOpen,
    SchemiiWorkspaceLayoutUpdate,
    WorkspaceCatalogResponse,
    WorkspaceCreateRecord,
    WorkspaceMetadataUpdate,
    reconcile_column_orders,
    replace_visible,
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
legacy_design_router = APIRouter(prefix="/workspaces", tags=["schemii-schema-design"])
legacy_database_browser_router = APIRouter(prefix="/workspaces", tags=["schemii-database-browser"])


class WorkspaceListResponse(ApiModel):
    """Owner-visible Schemii workspaces."""

    workspaces: list[SchemiiWorkspace]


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
    check_session: Callable[[], None] | None = Field(default=None, exclude=True, repr=False)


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
        if locked is None and principal.check_session is not None:
            principal.check_session()


def _catalog_admission(request: Request, principal: Principal):
    if isinstance(principal, AssistantWorkspacePrincipal):
        return lambda: _check_assistant_access(request, principal)
    return None


def _designs(request: Request) -> DesignRepository:
    return request.app.state.services.designs


def _workspace_not_found(error: WorkspaceNotFoundError) -> ApiProblem:
    return ApiProblem(404, "workspace_not_found", str(error))


def _require_workspace_target(
    workspace: SchemiiWorkspace, binding: TargetBinding, database: str | None, namespace: str | None = None,
) -> str:
    if (
        workspace.connection_id != binding.identity.profile_id
        or (workspace.connection_owner_id or binding.actor_id) != binding.identity.owner_id
        or workspace.database != database
        or workspace.namespace is None
        or (namespace is not None and workspace.namespace != namespace)
    ):
        raise ApiProblem(409, "workspace_target_changed", "The workspace connection identity changed")
    return workspace.namespace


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


def _workspace_inspection(request: Request, principal: Principal, connection_id: str):
    expected = _assistant_target(principal)
    operation = TargetOperation.INSPECT_READABLE if expected else TargetOperation.INSPECT_CATALOG

    def approve() -> None:
        if expected is not None:
            _recheck_catalog_access(request, principal, expected)

    return _connections(request).use_operation(
        principal.user_id, connection_id, operation, expected=expected, check_access=approve,
    )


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


@router.get("", response_model=WorkspaceListResponse)
def list_workspaces(
    request: Request,
    principal: Principal = Depends(get_current_principal),
) -> WorkspaceListResponse:
    """List Schemii workspaces belonging to the current owner."""

    return WorkspaceListResponse(workspaces=_workspaces(request).list(principal.user_id))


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
            actor, body.connection_id, operation,
            expected=_assistant_target(principal),
            check_access=_catalog_admission(request, principal),
        ) as target:
            binding = target.binding
            database = target.adapter.database
            workspace = _workspaces(request).find_by_target(
                actor, body.connection_id, database, body.namespace
            )
            created = False
            if workspace is None:
                _recheck_catalog_access(request, principal, binding)
                catalog = inspect_workspace_catalog(target, body.namespace)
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
            result = SchemiiPostgresWorkspaceResponse(
                created=created, workspace=workspace, design=design, layout=layout
            )
            _recheck_catalog_access(request, principal, binding)
            return result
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


def _layout_replacement(
    workspace: SchemiiWorkspace, body: SchemiiWorkspaceLayoutUpdate,
    catalog: SchemaModel, *, full: SchemaModel | None,
) -> SchemiiWorkspaceLayoutUpdate:
    """Validate the visible update and retain hidden entries from the guarded revision."""
    live_tables = {table.name: table for table in catalog.tables}
    unknown_tables = sorted(table.name for table in body.tables if table.name not in live_tables)
    if unknown_tables:
        raise ApiProblem(
            422,
            "table_not_found",
            "Layout positions may reference only live PostgreSQL tables",
            details={"tables": unknown_tables},
        )

    # A position needs a visible table. Replacing its column order requires
    # every column. An unchanged projection can round-trip as a no-op.
    editable = set(live_tables)
    echoes: dict[str, list[str]] = {}
    if full is not None and body.column_orders is not None:
        editable = {
            table.name for table in full.tables
            if table.namespace == catalog.namespace and table.name in live_tables
            and len(table.columns) == len(live_tables[table.name].columns)
        }
        if body.column_orders and len(editable) != len(live_tables):
            echoes = {order.name: order.columns for order in reconcile_column_orders(workspace, catalog)}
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
            if not missing and not unknown and (
                order.name in editable or order.columns == echoes.get(order.name)
            ):
                continue
        mismatches.append({"table": order.name, "missingColumns": missing, "unknownColumns": unknown})
    if mismatches:
        raise ApiProblem(
            422,
            "column_order_mismatch",
            "Custom display order must contain every live table column exactly once",
            details={"tables": mismatches},
        )
    if full is None:
        return body
    positions = replace_visible(workspace.tables, body.tables, set(live_tables))
    if len(positions) > MAX_LAYOUT_TABLES:
        raise WorkspaceLimitError("table position", MAX_LAYOUT_TABLES)
    orders = body.column_orders
    if orders is not None:
        orders = replace_visible(workspace.column_orders, orders, editable)
        if len(orders) > MAX_LAYOUT_TABLES:
            raise WorkspaceLimitError("column display order entry", MAX_LAYOUT_TABLES)
    return body.model_copy(update={"tables": positions, "column_orders": orders})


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
        with discovery_errors(), _workspace_inspection(request, principal, workspace.connection_id) as target:
            revision = target.binding.identity.revision
            namespace = _require_workspace_target(workspace, target.binding, target.adapter.database)
            if revision != body.expected_connection_revision:
                raise ApiProblem(
                    409,
                    "connection_conflict",
                    "The workspace connection changed before the layout could be saved",
                    details={"currentRevision": revision},
                )
            readable = target.operation is TargetOperation.INSPECT_READABLE

            def authorize(locked: LockedConnection | None = None) -> None:
                _recheck_catalog_access(request, principal, target.binding, locked=locked)
                if readable:
                    _connections(request).check_operation(
                        principal.user_id, target.binding.identity.profile_id, TargetOperation.INSPECT_READABLE,
                        expected=target.binding, locked=locked,
                    )

            full = None
            if readable:
                inspection = inspect_readable_catalog(target, namespace)
                catalog, full = inspection.visible(), inspection.schema
            else:
                catalog = inspect_workspace_catalog(target, namespace)
            authorize()
            _require_workspace_target(workspace, target.binding, catalog.database, catalog.namespace)
            replacement = _layout_replacement(workspace, body, catalog, full=full)
            saved = _workspaces(request).update_layout(
                principal.user_id, workspace_id, replacement,
                guard=WorkspaceLayoutGuard(
                    target=WorkspaceTarget.from_workspace(workspace),
                    check_turn=principal.check_turn if isinstance(principal, AssistantWorkspacePrincipal) else None,
                    authorize=authorize,
                ),
            )
            if readable:
                saved, _ = saved.project_layout(catalog, readable_only=True)
            authorize()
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
    """Read the authorized catalog and pair it with valid saved positions."""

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
    with discovery_errors(), _workspace_inspection(request, principal, workspace.connection_id) as target:
        binding = target.binding
        namespace = _require_workspace_target(workspace, binding, target.adapter.database)
        catalog = inspect_workspace_catalog(target, namespace)
        _require_workspace_target(workspace, binding, catalog.database, catalog.namespace)
        readable = target.operation is TargetOperation.INSPECT_READABLE
        payload = (
            visible_catalog_document(catalog)
            if readable else target.adapter.dialect.schema_document(catalog)
        )
        workspace, positions = workspace.project_layout(catalog, readable_only=readable)
        return WorkspaceCatalogResponse(workspace=workspace, catalog=payload, positions=positions)
