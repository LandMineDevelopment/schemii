"""Typed, owner-bound adapters to existing public application operations.

The registry is explicit: it exposes no arbitrary URL, Python name, credential
reader, assistant policy setter, or approval endpoint. Route input models remain
responsible for validation, revisions and product-level ownership checks.
"""
from copy import deepcopy
from dataclasses import dataclass
from hashlib import sha256
import inspect
import json
from types import SimpleNamespace
from typing import Annotated, Literal, Union, get_type_hints

from fastapi import Response
from fastapi.params import Param
from pydantic import ConfigDict, Field, RootModel, create_model
from schemii.common.ai.reviews import file_target
from schemii.common.ai.targets import assistant_grants, check_source, check_target, fingerprint, list_namespaces, use_probe
from schemii.common.api.models import ApiModel
from schemii.common.connections.operations import TargetOperation
from schemii.common.connections.store import WriteCancelledError
from schemii.common.api.errors import ApiProblem
from schemii.common.metadata.models import Principal
from schemii.common.connections import routes as connections
from schemii.common.connections.models import PostgresConnectionCreate, PostgresConnectionUpdate, is_file_id
from schemii.schemii.workspaces import routes as workspaces
from schemii.schemii.catalog.service import inspect_workspace_catalog, visible_catalog_document
from schemii.schemii.designs import routes as designs
from schemii.schemii.console import routes as console
from schemii.common.query_executions.cancellation import check_query_authority
from schemii.common.query_executions.errors import ConsoleServiceError
from .source_decision import CATALOG_OPERATIONS, check_approved_sources, check_mutation_sources, current_targets


@dataclass(frozen=True)
class Operation:
    handler: object
    permission: str
    label: str
    group: str
    mutates: bool = False


OPERATIONS = {
    'list_workspaces': Operation(workspaces.list_workspaces, 'workspace.list', 'List workspaces', 'Workspaces'),
    'get_workspace': Operation(workspaces.get_workspace, 'workspace.read', 'Inspect workspace', 'Workspaces'),
    'create_workspace': Operation(workspaces.create_workspace, 'workspace.create', 'Create workspace', 'Workspaces', True),
    'open_postgres_workspace': Operation(workspaces.open_postgres_workspace, 'workspace.open', 'Open database workspace', 'Workspaces', True),
    'update_workspace': Operation(workspaces.update_workspace_metadata, 'workspace.update', 'Rename workspace', 'Workspaces', True),
    'delete_workspace': Operation(workspaces.delete_workspace, 'workspace.delete', 'Delete workspace', 'Workspaces', True),
    'get_catalog': Operation(workspaces.get_workspace_catalog, 'workspace.catalog', 'Refresh workspace catalog', 'Workspaces'),
    'get_layout': Operation(designs.get_workspace_design_layout, 'layout.read', 'Inspect design layout', 'Layout'),
    'update_layout': Operation(designs.replace_workspace_design_layout, 'layout.update', 'Save design layout', 'Layout', True),
    'update_browser_layout': Operation(workspaces.update_workspace_layout, 'layout.update', 'Save browser layout and column order', 'Layout', True),
    'get_design': Operation(designs.get_workspace_design, 'design.inspect', 'Inspect saved design', 'Design inspection'),
    'get_snapshot': Operation(designs.get_workspace_design_snapshot, 'design.inspect', 'Inspect design snapshot', 'Design inspection'),
    'get_history': Operation(designs.get_design_history, 'history.inspect', 'Inspect design history', 'History'),
    'deletion_impact': Operation(designs.get_design_deletion_impact, 'design.impact', 'Inspect deletion dependencies', 'Design inspection'),
    'export_design': Operation(designs.export_workspace_design, 'design.export', 'Export design SQL or JSON', 'Design inspection'),
    'analyze_column_type': Operation(designs.analyze_column_type, 'design.analyze', 'Analyze type and SQL definitions', 'Design inspection'),
    'analyze_type': Operation(designs.analyze_workspace_type, 'design.analyze', 'Analyze type and SQL definitions', 'Design inspection'),
    'analyze_view': Operation(designs.analyze_workspace_view, 'design.analyze', 'Analyze type and SQL definitions', 'Design inspection'),
    'analyze_routine': Operation(designs.analyze_workspace_routine, 'design.analyze', 'Analyze type and SQL definitions', 'Design inspection'),
    'analyze_trigger': Operation(designs.analyze_workspace_trigger, 'design.analyze', 'Analyze type and SQL definitions', 'Design inspection'),
    'list_connections': Operation(connections.list_connections, 'connection.inspect', 'Inspect connection profiles', 'Connections'),
    'get_connection': Operation(connections.get_connection, 'connection.inspect', 'Inspect connection profiles', 'Connections'),
    'create_connection': Operation(connections.create_connection, 'connection.create', 'Create connection profile', 'Connections', True),
    'update_connection': Operation(connections.update_connection, 'connection.update', 'Update connection profile', 'Connections', True),
    'test_connection': Operation(connections.test_connection, 'connection.test', 'Test database connection', 'Connections'),
    'list_namespaces': Operation(connections.list_connection_namespaces, 'connection.catalog', 'List database namespaces', 'Connections'),
    'connection_deletion_impact': Operation(connections.get_connection_deletion_impact, 'connection.inspect', 'Inspect connection profiles', 'Connections'),
    'delete_connection': Operation(connections.delete_connection, 'connection.delete', 'Delete connection profile', 'Connections', True),
    'get_console_settings': Operation(console.get_console_settings, 'console.settings.read', 'Inspect result preferences', 'Console library'),
    'update_console_settings': Operation(console.update_console_settings, 'console.settings.update', 'Set result page size', 'Console library', True),
    'query_history': Operation(console.list_console_history, 'query.history', 'Inspect SQL history', 'Console library'),
    'list_saved_queries': Operation(console.list_console_saved_queries, 'query.saved.read', 'Read saved queries', 'Console library'),
    'create_saved_query': Operation(console.create_console_saved_query, 'query.saved.create', 'Save a query', 'Console library', True),
    'update_saved_query': Operation(console.update_console_saved_query, 'query.saved.update', 'Edit saved query', 'Console library', True),
    'delete_saved_query': Operation(console.delete_console_saved_query, 'query.saved.delete', 'Delete saved query', 'Console library', True),
    'cancel_query': Operation(console.cancel_console_execution, 'query.cancel', 'Stop console query', 'Queries', True),
    'close_result': Operation(console.close_console_result, 'query.release', 'Release console result', 'Queries', True),
}

APP_PERMISSIONS = {item.permission: (item.label, item.group, 'app_actions', 'app_approval_required') for item in OPERATIONS.values()}
WORKSPACE_WRITES = {'open_postgres_workspace', 'update_browser_layout'}
_WORKSPACE_INSPECTIONS = WORKSPACE_WRITES | {'get_catalog'}
WORKSPACE_METADATA = {'get_workspace', 'update_workspace', 'delete_workspace'}
PROFILE_WRITES = {'create_connection', 'update_connection', 'delete_connection'}
METADATA_WRITES = PROFILE_WRITES | {'create_workspace', 'update_workspace', 'delete_workspace'}
_CONNECTION_PROBES = {'list_namespaces', 'test_connection'}
WORKING_ACTIONS = {"working_catalog": "workspace.catalog", "working_apply": "migration.apply"}
GUARDED_ACTIONS = METADATA_WRITES | _WORKSPACE_INSPECTIONS | _CONNECTION_PROBES | WORKING_ACTIONS.keys()
INVENTORIES = {'list_connections', 'list_workspaces'}


@dataclass(frozen=True)
class InventoryBinding:
    """Only an opaque digest of the exact visible selection survives delivery."""

    operation: str
    digest: str


def _inventories(services, owner, names):
    """Project both lists from one grant-scoped read, without resolving credentials."""
    spaces = services.workspaces.list(owner) if "list_workspaces" in names else ()
    needed = {item.connection_id for item in spaces if item.connection_id}
    profiles, sources = {}, {}
    if "list_connections" in names or needed:
        with connections.discovery_errors():
            access = services.connections.for_product("schemii")
            visible = access.list(owner)
            grants = assistant_grants(services.connections._auth, owner, "schemii", visible)
        for profile in visible:
            if "list_connections" not in names and profile.id not in needed:
                continue
            try:
                with connections.discovery_errors():
                    binding = services.connections.check_profile_operation(
                        owner, "schemii", profile, TargetOperation.AI_READ, grant=grants.get(profile.id)
                    )
            except ApiProblem:
                continue
            profiles[profile.id] = profile
            sources[profile.id] = binding

    def selection(name, value, selected):
        # Keep the durable review digest stable. Only the delivery decision
        # needs the per-profile evidence, including recreations under one ID.
        targets = {binding: profiles[key].created_at for key, binding in selected.items()}
        identities = {binding.identity.profile_id: (fingerprint(binding), created.isoformat())
                      for binding, created in targets.items()}
        summary = value.model_dump(mode="json", by_alias=True)
        encoded = json.dumps([owner, identities, summary], sort_keys=True, separators=(",", ":")).encode()
        return InventoryBinding(name, sha256(encoded).hexdigest()), summary, targets

    if "list_connections" in names:
        value = connections.ConnectionListResponse(connections=list(profiles.values()))
        yield selection("list_connections", value, sources)
    if "list_workspaces" in names:
        selected = []
        for space in spaces:
            if space.connection_id:
                profile = profiles.get(space.connection_id)
                if (profile is None or profile.owner_id != (space.connection_owner_id or owner)
                        or profile.database != space.database):
                    continue
            selected.append(space)
        identities = {space.connection_id: sources[space.connection_id] for space in selected if space.connection_id}
        yield selection("list_workspaces", workspaces.WorkspaceListResponse(workspaces=selected), identities)


def _workspace_metadata(workspace):
    # A metadata lookup has no live column mask. Discovery via get_catalog
    # returns the visible layout and columns in the same authorized inspection.
    if workspace.get("connectionId"):
        return {**workspace, "tables": [], "columnOrders": [], "importSummary": None}
    return workspace


def historical_workspace_result(name, summary):
    """An old receipt proves the profile, not current column visibility."""
    if name not in {"open_postgres_workspace", "get_catalog"} or not summary:
        return summary
    workspace = summary.get("workspace")
    if not isinstance(workspace, dict) or not workspace.get("connectionId"):
        return None
    metadata = _workspace_metadata(workspace)
    if name == "open_postgres_workspace":
        return {"created": summary.get("created"), "workspace": metadata}
    catalog = summary.get("catalog") or {}
    public = {key: catalog[key] for key in ("database", "namespace", "fingerprint", "capturedAt") if key in catalog}
    public.update(tables=[], views=[], materializedViews=[])
    return {"workspace": metadata, "catalog": public, "positions": []}


def inventory(services, owner, name, *, expected=None):
    if name not in INVENTORIES:
        raise ValueError("Unknown inventory")
    current, summary, targets = next(_inventories(services, owner, {name}))
    if ((expected is not None and expected != current)
            or not targets.items() <= current_targets(services.connections, owner, targets).items()):
        raise ApiProblem(409, "target_changed", "The visible inventory changed. Request a fresh list.")
    if name == "list_workspaces":
        summary["workspaces"] = [_workspace_metadata(item) for item in summary["workspaces"]]
    return current, summary


def inventory_targets(services, owner, bindings):
    """Defer the final decision until all other sources on the page are known."""
    try:
        names = {item.operation for item in bindings}
        return {binding: targets for binding, _, targets in _inventories(services, owner, names)
                if binding in bindings}
    except ApiProblem:
        return {}


def _public_connection_body(model):
    # Passwords must use the dedicated credential form, never proposal/history
    # storage. Missing password on update preserves the existing encrypted value.
    fields = {name: (field.annotation, deepcopy(field)) for name, field in model.model_fields.items() if name != 'password'}
    return create_model('AiPublic' + model.__name__, __base__=ApiModel, **fields)


_PUBLIC_CONNECTIONS = {model: _public_connection_body(model) for model in (PostgresConnectionCreate, PostgresConnectionUpdate)}
_INPUTS = {}
_VARIANTS = {}
for name, operation in OPERATIONS.items():
    hints = get_type_hints(operation.handler, include_extras=True)
    fields = {}
    for key, parameter in inspect.signature(operation.handler).parameters.items():
        if key in {'request', 'principal', 'response'}:
            continue
        annotation = hints[key]
        default = parameter.default
        if isinstance(default, Param):
            default = deepcopy(default)
        elif default is inspect.Parameter.empty:
            default = ...
        if key == 'product':
            # An application action cannot borrow a different product's grants.
            annotation = Literal['schemii']
        if key == 'body' and annotation in _PUBLIC_CONNECTIONS:
            annotation = _PUBLIC_CONNECTIONS[annotation]
        if key == 'workspace_id':
            annotation = Annotated[str | None, Field(pattern=r'^ws_[0-9a-f]{32}$')]
            default = None
        fields[key] = (annotation, default)
    arguments = create_model('AiApp' + ''.join(part.title() for part in name.split('_')), __base__=ApiModel, **fields)
    _INPUTS[name] = arguments
    _VARIANTS[name] = create_model('AiAppAction' + ''.join(part.title() for part in name.split('_')), __base__=ApiModel,
        operation=(Literal[name], ...), args=(arguments, ...))


class AppAction(RootModel[Annotated[Union[tuple(_VARIANTS.values())], Field(discriminator='operation')]]):
    model_config = ConfigDict(json_schema_extra={'type': 'object'})


def file_tools(modes):
    if modes["workspace.catalog"] == "disabled":
        return []
    return [{"name": "schemii_app_action",
             "description": "Read the visible catalog for the selected managed workspace.",
             "parameters": _VARIANTS["get_catalog"].model_json_schema()}]


def check_file_action(workspace_id, kind, action):
    args = action.get("args", {})
    selected = args.get("workspaceId") or args.get("workspace_id") or workspace_id
    if kind != "app_action" or action.get("operation") != "get_catalog" or selected != workspace_id:
        raise ApiProblem(403, "ai_action_forbidden", "Only catalog inspection is available for this source.")


def permission_id(action):
    if action.get("operation") in WORKING_ACTIONS:
        return WORKING_ACTIONS[action["operation"]]
    return OPERATIONS[AppAction.model_validate(action).root.operation].permission


def targets_database(name):
    return (name in _WORKSPACE_INSPECTIONS or name in WORKSPACE_METADATA
            or name not in _INPUTS or "connection_id" in _INPUTS[name].model_fields)


def target_operations(name):
    if name == "working_apply":
        from schemii.schemii.migrations.working_service import AssistantApproval
        return AssistantApproval.operations
    if name == "working_catalog":
        return CATALOG_OPERATIONS
    if name in {'get_catalog', 'update_browser_layout'}:
        return CATALOG_OPERATIONS
    if name in _WORKSPACE_INSPECTIONS:
        return (TargetOperation.INSPECT_CATALOG,)
    return {
        "test_connection": (TargetOperation.TEST_CONNECTION,),
        "list_namespaces": (TargetOperation.LIST_NAMESPACES,),
        "update_connection": (TargetOperation.AI_WRITE,),
        "delete_connection": (TargetOperation.AI_WRITE,),
    }.get(name, ())


def action_target(services, owner, workspace_id, action, *, expected=None, selected=None):
    """Resolve the destination named by the action, which can differ from the chat."""
    parsed = AppAction.model_validate(action).root
    name, args = parsed.operation, parsed.args
    if name in INVENTORIES:
        return inventory(services, owner, name, expected=expected)[0]
    if hasattr(args, "workspace_id"):
        selected = selected or services.workspaces.get_target(owner, args.workspace_id or workspace_id)
        if is_file_id(selected.connection_id or ""):
            check_file_action(workspace_id, "app_action", action)
    if name in WORKSPACE_METADATA:
        workspace = selected or services.workspaces.get(owner, args.workspace_id or workspace_id)
        if not workspace.connection_id and expected is None:
            return None
        return check_source(services.connections.for_product("schemii"), owner, workspace, expected=expected)
    if name in _WORKSPACE_INSPECTIONS:
        access = services.connections.for_product("schemii")
        if name == 'open_postgres_workspace':
            if is_file_id(args.body.connection_id):
                raise ApiProblem(403, "ai_action_forbidden", "Open this managed workspace directly.")
            return check_target(access, owner, args.body.connection_id,
                                *target_operations(name), expected=expected)
        return check_source(access, owner, selected, *target_operations(name), expected=expected)
    if hasattr(args, 'connection_id'):
        if is_file_id(args.connection_id):
            raise ApiProblem(403, "ai_action_forbidden", "Use the selected managed workspace.")
        return check_target(services.connections.for_product("schemii"), owner,
                            args.connection_id, *target_operations(name), expected=expected)
    return None


def read_catalog(access, binding, workspace, check):
    with use_probe(access, binding, TargetOperation.INSPECT_READABLE, check_sources=check,
                   also=(TargetOperation.INSPECT_CATALOG,)) as target:
        catalog = inspect_workspace_catalog(target, workspace.namespace)
        if catalog.database != workspace.database or catalog.namespace != workspace.namespace:
            raise ApiProblem(409, "target_changed", "The workspace target changed.")
        return visible_catalog_document(catalog)


def execute_action(services, owner, workspace_id, action, *, expected=None, sources=(), check_turn=None):
    parsed = AppAction.model_validate(action).root
    operation = OPERATIONS[parsed.operation]
    if parsed.operation in INVENTORIES:
        return inventory(services, owner, parsed.operation, expected=expected)[1]
    if parsed.operation == 'delete_workspace' and (parsed.args.workspace_id or workspace_id) == workspace_id:
        # PostgreSQL cascades workspace deletion through this conversation's
        # proposals and operation receipts. Keep the approved action auditable;
        # another workspace's assistant can delete this workspace normally.
        raise ApiProblem(409, 'ai_current_workspace_delete',
                         'Delete this workspace from the workspace manager or from another workspace assistant. Deleting it here would also delete this conversation and its approval receipt.')
    selected = None
    if parsed.operation in {'update_workspace', 'delete_workspace'}:
        selected = services.workspaces.get_target(owner, parsed.args.workspace_id or workspace_id)
    binding = action_target(services, owner, workspace_id, action, expected=expected, selected=selected)
    if parsed.operation in _CONNECTION_PROBES or file_target(binding):
        access = services.connections.for_product("schemii")

        def check_sources():
            check_approved_sources(access, owner, sources)
            check_query_authority()

        if file_target(binding):
            check_file_action(workspace_id, "app_action", action)
            workspace = services.workspaces.get_target(owner, workspace_id)
            check_source(access, owner, workspace, *CATALOG_OPERATIONS, expected=binding)
            return {"catalog": read_catalog(access, binding, workspace, check_sources)}
        if parsed.operation == 'list_namespaces':
            result = list_namespaces(access, binding, check_sources=check_sources)
        else:
            with use_probe(access, binding, TargetOperation.TEST_CONNECTION,
                           check_sources=check_sources) as target:
                result = connections.connection_test_result(target)
        return result.model_dump(mode='json', by_alias=True)
    kwargs = {key: getattr(parsed.args, key) for key in type(parsed.args).model_fields}
    if 'workspace_id' in kwargs:
        kwargs['workspace_id'] = kwargs['workspace_id'] or workspace_id
    if parsed.operation == 'cancel_query':
        try:
            result = services.console.cancel(
                owner, kwargs['workspace_id'], parsed.args.execution_id, check_session=check_query_authority,
            )
        except ConsoleServiceError as error:
            raise error.as_problem() from error
        return {'id': result.id, 'status': result.status}
    if 'body' in kwargs:
        body_type = get_type_hints(operation.handler)['body']
        # Preserve omitted update fields; explicit null is never synthesized.
        kwargs['body'] = body_type.model_validate(kwargs['body'].model_dump(exclude_unset=True))
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(services=services)))
    if 'response' in inspect.signature(operation.handler).parameters:
        kwargs['response'] = Response()
    if parsed.operation in METADATA_WRITES:
        required = target_operations(parsed.operation)

        def authorize(cursor):
            check_mutation_sources(services.connections, owner, sources, cursor=cursor,
                                   target=binding, operations=required)
            if check_turn is not None:
                check_turn(cursor)

        if parsed.operation in PROFILE_WRITES:
            principal = connections.MutationPrincipal(
                user_id=owner, authentication_source='local_prototype', authorize=authorize,
            )
        else:
            principal = workspaces.WorkspaceMutationPrincipal(
                user_id=owner, authentication_source='local_prototype',
                guard=workspaces.WorkspaceMutationGuard(selected, authorize),
            )
    elif parsed.operation in _WORKSPACE_INSPECTIONS:
        principal = workspaces.AssistantWorkspacePrincipal(
            user_id=owner, authentication_source='local_prototype', target=binding, sources=sources,
            check_turn=check_turn, check_session=check_query_authority,
        )
    else:
        principal = Principal(user_id=owner, authentication_source='local_prototype')
    try:
        value = operation.handler(request=request, principal=principal, **kwargs)
    except WriteCancelledError as error:
        raise ApiProblem(409, "ai_request_cancelled", "The request was stopped or its permissions changed.") from error
    # A committed change must keep its real outcome. The assistant checks
    # delivery separately and can withhold details after access changes.
    if binding is not None and parsed.operation not in METADATA_WRITES:
        action_target(services, owner, workspace_id, action, expected=binding)
    if isinstance(value, Response):
        return {'status': 'succeeded', 'operation': parsed.operation, 'httpStatus': value.status_code}
    if parsed.operation == 'open_postgres_workspace':
        # Opening imports a design for its owner. This tool reports the opened
        # workspace only, without disclosing the underlying catalog or design.
        return {"created": value.created, "workspace": _workspace_metadata(value.workspace.model_dump(mode="json", by_alias=True))}
    if hasattr(value, 'model_dump'):
        result = value.model_dump(mode='json', by_alias=True)
        if parsed.operation in WORKSPACE_METADATA:
            return _workspace_metadata(result)
        return result
    return value
