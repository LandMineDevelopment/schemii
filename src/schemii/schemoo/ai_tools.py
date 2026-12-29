"""Typed assistant adapters for the existing, owner-authorized Schemoo API."""

from __future__ import annotations

from copy import deepcopy
from functools import lru_cache, partial, reduce
from operator import or_
import secrets
from types import MappingProxyType, SimpleNamespace
from typing import Annotated, Any, Literal

from fastapi import BackgroundTasks, Response
from pydantic import Field, TypeAdapter, create_model

from schemii.common.api.errors import ApiProblem
from schemii.common.ai.inventory import Inventory, covers, granted_operations, requirements
from schemii.common.ai.targets import check_source, check_target, fingerprint, list_namespaces
from schemii.common.connections.operations import TargetChangedError, TargetOperation
from schemii.common.connections.service import ProductConnectionAccess
from schemii.schemoo.ai_decision import delivery_inventory
from schemii.common.ai.tool_schema import action_tools, provider_schema
from schemii.common.ai.reviews import file_target
from schemii.common.ai.results import bounded_page as _bounded_page
from schemii.common.connections import routes as connection_routes
from schemii.common.metadata.models import Principal
from schemii.common.connections.models import ConnectionId, is_file_id
from schemii.common.query_executions import routes as query_routes
from . import routes
from .api_errors import api_errors
from .domain import ParameterValuesRequest
from .catalog import assistant_inspections
from .models import Contract, InlineExplore, ExploreUpdate, LayoutUpdate, ModelDuplicate, ModelGraph, ModelPatch, ModelUpdate, PreviewCreate, PreviewUpdate, SelectedField
from .service import AssistantModelAccess, model_catalog
from .store import ModelConflictError

from .ai_prompt import SYSTEM_PROMPT as SYSTEM_PROMPT


class ModelReference(Contract):
    model_id: str | None = Field(default=None, pattern=r"^model_[0-9a-f]{32}$",
        description="Omit to use the conversation's current model. Use an explicit owned model ID to select another model.")


class ConnectionArguments(Contract):
    connectionId: ConnectionId


class CatalogArguments(ConnectionArguments):
    namespace: str = Field(min_length=1, max_length=63)


class DeleteArguments(ModelReference):
    expected_revision: int = Field(ge=1)


class PreviewReference(ModelReference):
    preview_id: str = Field(pattern=r"^preview_[0-9a-f]{32}$")


class DeletePreviewArguments(PreviewReference):
    expected_revision: int = Field(ge=1)


class ExecutionReference(Contract):
    execution_id: str = Field(pattern=r"^cex_[0-9a-f]{32}$")


class ResultReference(ExecutionReference):
    result_id: str = Field(pattern=r"^res_[0-9a-f]{32}$")


class PageArguments(ResultReference):
    cursor: str | None = Field(default=None, min_length=1, max_length=512)


class AiQueryExplore(InlineExplore):
    fields: list[SelectedField] = Field(min_length=1, max_length=64,
        description="Include the user's chosen query outputs and aggregates for this action. Catalog and exposed fields are not chosen outputs. If none are chosen, ask the user before calling this action.")


def _bound(model):
    reference = ModelReference.model_fields["model_id"]
    fields: dict[str, tuple[Any, Any]] = {"model_id": (reference.annotation, deepcopy(reference))}
    if "definition" in model.model_fields:
        fields["definition"] = (ModelGraph | None, None) if model is routes.ValidateRequest else (ModelGraph, ...)
    if "explore" in model.model_fields:
        fields["explore"] = (AiQueryExplore if model in (routes.ValidateRequest, routes.PlanRequest) else InlineExplore, ...)
    if "console_id" in model.model_fields:
        field = deepcopy(model.model_fields["console_id"])
        field.default_factory = lambda: "con_" + secrets.token_hex(16)
        field.description = "Omit to allocate a new server-generated console identity."
        fields["console_id"] = (model.model_fields["console_id"].annotation, field)
    return create_model("Ai" + model.__name__, __base__=model, **fields)


def _descriptor(label, path, method, *, group="Models", mutates=False, rows=False, description=""):
    return {"label": label, "path": path, "method": method, "group": group,
            "mutates": mutates, "readsRows": rows,
            "description": description or label,
            "destructive": method == "DELETE" and group == "Models"}


ACTIONS = {
    "list_connections": _descriptor("List available sources", "/connections", "GET", group="Sources",
        description="List visible source IDs, names and databases without credentials or network details."),
    "list_namespaces": _descriptor("List source schemas", "/connections/{connection_id}/namespaces", "GET", group="Sources",
        description="Share visible non-system schema names on the selected source. This does not read tables or rows."),
    "catalog": _descriptor("Inspect source catalog", "/catalog", "GET", group="Sources"),
    "list_models": _descriptor("List semantic models", "/models", "GET"),
    "export_model": _descriptor("Download model JSON", "/models/{model_id}", "GET", description="Prepare a browser download of this owned model; never exports database rows."),
    "export_result": _descriptor("Download result CSV", "/query-executions/{execution_id}/results/{result_id}/export.csv", "GET", group="Results", description="Prepare a browser CSV download of an existing owned result. Does not send row values to the AI."),
    "get_model": _descriptor("Read semantic model", "/models/{model_id}", "GET"),
    "model_dependencies": _descriptor("List dependent dashboards", "/models/{model_id}/dependencies", "GET",
        description="List owned dashboard IDs and names that prevent model deletion. Does not read source data."),
    "create_model": _descriptor("Create semantic model", "/models", "POST", mutates=True),
    "duplicate_model": _descriptor("Duplicate semantic model", "/models/{model_id}/duplicate", "POST", mutates=True,
        description="Copy the saved model definition, layout, working exploration and all saved previews into an independent model. Supply its current revision, layoutRevision and exploreRevision. Keeps the same source connection; copies no query results or conversation history."),
    "update_model": _descriptor("Update semantic model", "/models/{model_id}", "PUT", mutates=True,
        description="Replace the saved model definition and name at its current revision. Preserve unrelated model rules."),
    "patch_model": _descriptor("Edit model objects and filters", "/models/{model_id}", "PATCH", mutates=True,
        description="Preferred atomic model edit: upsert/remove only changed nodes, edges and scopes by stable ID, and expose/hide fields. Omitted records and the source schema baseline are preserved. Validates bindings before saving; returns compact revision receipt."),
    "delete_model": _descriptor("Delete semantic model", "/models/{model_id}", "DELETE", mutates=True),
    "update_layout": _descriptor("Save model layout", "/models/{model_id}/layout", "PUT", mutates=True,
        description="Save positions using the model's layoutRevision as expectedRevision."),
    "update_explore": _descriptor("Save exploration", "/models/{model_id}/explore", "PUT", mutates=True,
        description="Use exploreRevision as expectedRevision. Omit unchanged settings. An empty fields list clears outputs."),
    "list_previews": _descriptor("List saved previews", "/models/{model_id}/previews", "GET", group="Previews",
        description="Read this model's named test configurations and their own revisions. Includes exploration inputs, never query result rows."),
    "create_preview": _descriptor("Save a named preview", "/models/{model_id}/previews", "POST", group="Previews", mutates=True,
        description="Save a reusable named exploration test without changing model rules or the working exploration. Does not execute a query."),
    "update_preview": _descriptor("Update a saved preview", "/models/{model_id}/previews/{preview_id}", "PUT", group="Previews", mutates=True,
        description="Rename or replace one saved test configuration using its own current preview revision as expectedRevision, not the model revision."),
    "delete_preview": _descriptor("Delete a saved preview", "/models/{model_id}/previews/{preview_id}", "DELETE", group="Previews", mutates=True,
        description="Delete one saved test using its own current revision. Does not delete the model or change source data."),
    "validate_model": _descriptor("Validate model rules", "/models/{model_id}/validate", "POST",
        description="Validate the supplied definition and explore configuration. Include the user's chosen root, output fields, aggregates, and limit in explore. If no outputs were chosen, ask first; never fill them from catalog or exposed fields."),
    "plan_model": _descriptor("Plan model query", "/models/{model_id}/plan", "POST",
        description="Plan the supplied explore configuration. Include the user's chosen root, output fields, aggregates, and limit in this action's explore. If no outputs were chosen, ask first; never fill them from catalog or exposed fields."),
    "execute_model": _descriptor("Run model preview", "/models/{model_id}/executions", "POST", group="Queries",
        description="Execute the saved model's compiled read query. Returns a completed receipt; read rows separately."),
    "explain_model": _descriptor("Explain query plans", "/models/{model_id}/explain", "POST", group="Queries"),
    "analyze_model": _descriptor("Run & analyze query plans", "/models/{model_id}/explain", "POST", group="Queries"),
    "get_activity": _descriptor("Monitor live queries", "/query-executions/{execution_id}/activity", "GET", group="Results"),
    "parameter_values": _descriptor("Browse parameter values", "/models/{model_id}/parameter-values", "POST", group="Queries"),
    "domain_values": _descriptor("Browse draft domain values", "/models/{model_id}/domain-values", "POST", group="Queries"),
    "get_execution": _descriptor("Inspect query execution", "/query-executions/{execution_id}", "GET", group="Results"),
    "get_result_page": _descriptor("Analyze result rows", "/query-executions/{execution_id}/results/{result_id}", "GET", group="Results", rows=True,
        description="Send a bounded temporary result page to the model. Rows and answers using them must not be stored in conversation history."),
    "cancel_execution": _descriptor("Cancel query execution", "/query-executions/{execution_id}", "DELETE", group="Results", mutates=True),
    "close_result": _descriptor("Release query result", "/query-executions/{execution_id}/results/{result_id}", "DELETE", group="Results", mutates=True),
}
for _key, _value in ACTIONS.items():
    _value.update(id=_key, modes=["disabled", "ask", "automatic"],
                  apiPath=("/api/v1/common" if _value["group"] == "Results" else "/api/v1/schemoo") + _value["path"])
for _key in ("explain_model", "analyze_model", "get_activity", "export_model", "export_result"):
    ACTIONS[_key]["defaultMode"] = "disabled"
ACTIONS["list_namespaces"]["defaultMode"] = "ask"
for _key in ("list_connections", "list_namespaces"):
    ACTIONS[_key]["apiPath"] = "/api/v1" + ACTIONS[_key]["path"]
ACTIONS["delete_preview"]["destructive"] = True


_BODIES = {
    "duplicate_model": ModelDuplicate,
    "update_model": ModelUpdate, "patch_model": ModelPatch,
    "update_layout": LayoutUpdate, "update_explore": ExploreUpdate,
    "create_preview": PreviewCreate, "update_preview": PreviewUpdate,
    "validate_model": routes.ValidateRequest, "plan_model": routes.PlanRequest,
    "explain_model": routes.ExecutionRequest, "analyze_model": routes.ExecutionRequest,
    "execute_model": routes.ExecutionRequest, "parameter_values": ParameterValuesRequest,
    "domain_values": routes.AuthorDomainRequest,
}
_ARGUMENTS = {
    **{name: _bound(model) for name, model in _BODIES.items()},
    "create_model": create_model("AiCreateRequest", __base__=routes.CreateRequest,
                                 explore=(InlineExplore, Field(default_factory=InlineExplore)),
                                 definition=(ModelGraph, Field(default_factory=ModelGraph))),
    "catalog": CatalogArguments,
    "list_models": Contract, "list_connections": Contract, "list_namespaces": ConnectionArguments,
    "get_model": ModelReference, "model_dependencies": ModelReference, "export_model": ModelReference, "export_result": ResultReference, "delete_model": DeleteArguments,
    "list_previews": ModelReference, "delete_preview": DeletePreviewArguments,
    "get_activity": ExecutionReference,
    "get_execution": ExecutionReference, "get_result_page": PageArguments,
    "cancel_execution": ExecutionReference, "close_result": ResultReference,
}
_ARGUMENTS["update_preview"] = create_model("AiPreviewUpdateReference", __base__=_ARGUMENTS["update_preview"],
    preview_id=(PreviewReference.model_fields["preview_id"].annotation,
                deepcopy(PreviewReference.model_fields["preview_id"])))
_ACTION_TYPES = [create_model("Schemoo" + "".join(part.title() for part in name.split("_")),
    __base__=Contract, operation=(Literal[name], ...), args=(model, ...))
    for name, model in _ARGUMENTS.items()]
Action = Annotated[reduce(or_, _ACTION_TYPES), Field(discriminator="operation")]
_ACTION = TypeAdapter(Action)


class ActionBatch(Contract):
    actions: list[Action] = Field(min_length=1, max_length=8)


@lru_cache(maxsize=1)
def _action_schema():
    # Only the static typed contract is shared. Each caller owns its copy.
    return provider_schema(ActionBatch.model_json_schema(by_alias=True))


def tool_definitions(allowed=None):
    return action_tools({"name": "schemoo_actions",
             "description": "Use the existing Schemoo API through typed actions. Actions execute in order, each under its own permission. Independent actions may share a batch; dependent mutations need the preceding receipt's actual revision. Model writes update semantic metadata, never the source schema. Query actions use saved rules, never raw SQL. Use existing object IDs; omit consoleId to allocate it on the server.",
             "parameters": deepcopy(_action_schema())}, allowed)


def validate_action(action):
    """Reject invented operations, extra fields and invalid product payloads."""
    parsed = _ACTION.validate_python(action)
    if parsed.operation in {"create_model", "update_explore"}:
        # Keep omission distinct from an explicit clear through approval and replay.
        return parsed.model_dump(mode="json", by_alias=True, exclude_unset=True)
    return parsed.model_dump(mode="json", by_alias=True, exclude_none=True)


def permission_id(action):
    return validate_action(action)["operation"]


def _json(value):
    if isinstance(value, Response):
        return {"status": "succeeded"}
    if hasattr(value, "model_dump"):
        return value.model_dump(mode="json", by_alias=True)
    return value


def _inventory(services, owner, *, models=True, keys=None, cursor=None):
    library, visible = delivery_inventory(services, owner, keys, models=models, cursor=cursor)
    connections = Inventory()
    sources = {}
    for item, grant in visible:
        try:
            with connection_routes.discovery_errors():
                binding = services.connections.check_profile_operation(owner, "schemoo", item, TargetOperation.AI_READ, grant=grant)
                identity = fingerprint(binding)
                if keys is None or item.id in keys:
                    connections.add({"id": item.id, "name": item.name, "database": item.database,
                                     "revision": item.revision}, identity,
                                    granted_operations(services.connections, item, binding, keys[item.id], grant=grant) if keys else ())
                if library:
                    services.connections.check_profile_operation(
                        owner, "schemoo", item, TargetOperation.MODEL_READ, expected=binding, grant=grant)
                    sources[item.owner_id or owner, item.id, item.database] = identity
        except ApiProblem:
            continue
    result = {"connections": connections}
    if models:
        result["models"] = Inventory()
        for item in library:
            source = sources.get((item.connection_owner_id or owner, item.connection_id, item.database))
            if source is not None:
                result["models"].add(_json(item), source)
    return result


def inventory_evidence(services, owner, scope, keys, *, cursor=None):
    # Batch both projections through the same picker and ownership rules, even
    # when a model list was shown without permission to list connections.
    inventory = _inventory(services, owner, models=any(key.startswith("model_") for key in keys),
                           keys=keys, cursor=cursor)
    return {key: entry for listing in inventory.values() for key, entry in listing.evidence.items()}


def _check_sources(metadata, owner, sources, *, cursor=None):
    current = inventory_evidence(metadata, owner, None, requirements(sources), cursor=cursor)
    if not covers(current, sources):
        raise TargetChangedError()


_NAMESPACE_LIMIT = 100


def _source_metadata(services, owner, current_model_id, args, binding, sources):
    if current_model_id:
        with api_errors():
            _, _, connection_id = zen_scope(services, owner, current_model_id)
        if args.connectionId != connection_id:
            raise ApiProblem(403, "ai_source_mismatch", "Use the current model's source connection.")

    if isinstance(args, CatalogArguments):
        catalog = routes.inspect_model_source(_approved_services(services, binding, "catalog", sources), owner,
                                              args.connectionId, args.namespace, expected=binding)
        for table in catalog["tables"]:
            table["columns"] = [{key: column[key] for key in ("name", "ordinal", "dataType", "nullable")}
                                for column in table["columns"]]
        return {key: value for key, value in catalog.items() if key not in {"workspaceId", "positions"}}

    check = partial(_check_sources, services, owner, sources) if sources else None
    result = list_namespaces(services.connections.for_product("schemoo"), binding,
                             check_sources=check)
    names = [item.name for item in result.namespaces if not item.system]
    return {"connectionId": result.connection_id, "connectionRevision": result.connection_revision,
            "namespaces": names[:_NAMESPACE_LIMIT], "truncated": len(names) > _NAMESPACE_LIMIT}


def _model_context(model):
    """Offline reads cannot prove visibility of lists seeded by the editor's catalog."""
    if is_file_id(model.connection_id):
        return model.model_dump(mode="json", by_alias=True, include={
            "id", "name", "revision", "layout_revision", "explore_revision", "namespace", "connection_id"})
    result = model.model_dump(mode="json", by_alias=True,
        exclude={"definition": {"sourceContract", "exposedFields", "measures", "calculations"}, "explore": True if model.explore.measure else {"fields"}})
    result["fieldExposureRestricted"] = model.definition.exposedFields is not None
    result["exploreFieldCount"] = len(model.explore.fields)
    return result


def _model_receipt(result):
    """Writes acknowledge actual revisions without echoing the saved documents."""
    return {"status": "succeeded", **result.model_dump(mode="json", by_alias=True, include={
        "id", "name", "revision", "layout_revision", "explore_revision", "catalog_fingerprint"})}


def _preview_receipt(result):
    return {"status": "succeeded", "previewId": result["id"],
            **{key: result[key] for key in ("modelId", "name", "revision")}}


COMPILED_READS = {"execute_model", "explain_model", "analyze_model", "parameter_values", "domain_values"}
RETAINED_READS = {"get_execution", "get_activity", "get_result_page", "export_result"}


FILE_READS = {"list_models", "list_connections", "list_namespaces", "catalog", "get_model",
              "plan_model", "execute_model", "parameter_values", "get_execution", "get_result_page"}


def actions_for_binding(binding):
    return FILE_READS if file_target(binding) else ACTIONS.keys()


def action_operations(name, binding, *, args=None):
    if name not in actions_for_binding(binding):
        raise ApiProblem(403, "ai_action_forbidden", "This source does not allow the action.")
    if name in COMPILED_READS or (name == "get_model" and file_target(binding)) or name in {"catalog", "create_model", "update_model", "patch_model",
                                    "validate_model", "plan_model"}:
        operations = (TargetOperation.MODEL_READ, *assistant_inspections(binding))
        return (*operations, TargetOperation.EXPLAIN) if name in {"explain_model", "analyze_model"} else operations
    if name == "list_namespaces":
        return (TargetOperation.LIST_NAMESPACES,)
    if name == "export_result":
        return (TargetOperation.MODEL_READ, TargetOperation.CSV_EXPORT)
    return (TargetOperation.MODEL_READ,)


def _approved_services(services, binding, name, sources=None):
    check_sources = None
    if sources:
        # Console leases can outlive this turn. Keep only the metadata readers
        # and original comparison evidence, never a conversation or prompt.
        sources = MappingProxyType(dict(sources))
        metadata = SimpleNamespace(connections=services.connections, models=services.models)
        check_sources = partial(_check_sources, metadata, binding.actor_id, sources)
    access = AssistantModelAccess(services.connections, binding, action_operations(name, binding),
                                  check_sources=check_sources, source_entries=sources)
    return SimpleNamespace(**{**vars(services), "connections": access})


class _ResultAccess(ProductConnectionAccess):
    """The Console supplies its retained binding, including after fetch waits."""

    def for_product(self, product):
        # Reject a different product before Console interprets that mismatch
        # as revocation and retires the original user's result.
        if product != self.product:
            raise ApiProblem(403, "ai_source_mismatch", "Use a Schemoo query result.")
        return self

    def check_permissions(self, actor_id, connection_id, operation, *, also=(), **options):
        return super().check_permissions(actor_id, connection_id, operation,
            also=(*also, TargetOperation.AI_READ, TargetOperation.MODEL_READ), **options)

    def use_operation(self, actor_id, connection_id, operation, *, also=(), **options):
        return super().use_operation(actor_id, connection_id, operation,
            also=(*also, TargetOperation.AI_READ, TargetOperation.MODEL_READ), **options)


def _resolve(services, owner, model_id, parsed):
    """Resolve the action's actual source, including an explicitly selected model."""
    access = services.connections.for_product("schemoo")
    name, args = parsed.operation, parsed.args
    if name in {"list_connections", "list_models", "close_result", "cancel_execution"}:
        return None, None
    read = None
    if isinstance(args, ExecutionReference):
        read = services.console.read_owned(owner, args.execution_id, _ResultAccess(services.connections, "schemoo"))
        binding = read.binding
        if file_target(binding):
            entries, original = services.console.schemoo_sources(owner, args.execution_id, binding)
            if not entries or TargetOperation.EXPLAIN in original:
                raise ApiProblem(403, "ai_source_mismatch", "Use an assistant model preview.")
        if binding.product != "schemoo":
            raise ApiProblem(403, "ai_source_mismatch", "Use a Schemoo query result.")
    elif isinstance(args, ConnectionArguments):
        binding = check_target(access, owner, args.connectionId)
    elif name == "create_model":
        binding = check_target(access, owner, args.connection_id)
    else:
        selected = args.model_id or model_id
        if not selected:
            raise ApiProblem(422, "ai_model_required", "Choose a semantic model or provide modelId.")
        read = services.models.get(owner, selected)
        binding = check_source(access, owner, read)
    operations = action_operations(name, binding)
    binding = check_target(access, owner, binding.identity.profile_id, *operations, expected=binding)
    return binding, read


def target_binding(services, owner, model_id, source_connection_id, action=None):
    with api_errors():
        if action is not None:
            return _resolve(services, owner, model_id, _ACTION.validate_python(action))[0]
        access = services.connections.for_product("schemoo")
        if model_id:
            return check_source(access, owner, services.models.get(owner, model_id))
        if source_connection_id:
            return check_target(access, owner, source_connection_id)
        return None


def execute_action(services, owner, current_model_id, action, *, expected=None, sources=None):
    """Keep target checks separate from model, report and result permissions."""
    parsed = _ACTION.validate_python(action)
    name = parsed.operation
    if name == "list_connections":
        return _inventory(services, owner, models=False)
    if name == "list_models":
        return {"models": _inventory(services, owner)["models"]}
    with api_errors():
        binding, read = _resolve(services, owner, current_model_id, parsed)
        if expected is not None:
            with connection_routes.discovery_errors():
                expected.require_current(binding)
        result = _execute(services, owner, current_model_id, parsed, binding, read, sources)
        if binding is not None and not ACTIONS[name]["mutates"] and name not in COMPILED_READS:
            check_target(services.connections.for_product("schemoo"), owner,
                         binding.identity.profile_id, *action_operations(name, binding), expected=binding)
        if file_target(binding):
            if name == "plan_model":
                result.pop("sql", None)
            if name in COMPILED_READS:
                result.pop("plan", None)
            result.get("execution", result).pop("errorMessage", None)
        return result


def _execute(services, owner, current_model_id, parsed, binding, read, sources):
    name, args = parsed.operation, parsed.args
    if isinstance(args, ConnectionArguments):
        return _source_metadata(services, owner, current_model_id, args, binding, sources)
    if name == "create_model":
        create = routes.CreateRequest.model_validate(args.model_dump(exclude_unset=True))
        return _model_receipt(routes.create_model_from_source(_approved_services(services, binding, name, sources), owner, create))
    if name == "cancel_execution":
        if services.console is None:
            raise ApiProblem(503, "query_execution_unavailable", "Query execution is unavailable")
        result = services.console.cancel_owned(owner, args.execution_id, None)
        return {"id": result.id, "status": result.status}
    if name == "get_execution":
        return _json(read.execution)
    if name == "get_activity":
        return read.activity()
    if name == "get_result_page":
        return _bounded_page(services, _json(read.page(args.result_id, args.cursor, page_size=None)))
    if name == "export_model":
        return {"effect": "browser_download", "url": f"/api/v1/schemoo/models/{read.id}", "filename": "semantic-model.json"}
    if name == "export_result":
        execution = read.execution
        if not any(item.id == args.result_id for item in execution.results):
            raise ApiProblem(404, "console_result_not_found", "The result does not belong to this execution.")
        return {"effect": "browser_download", "url": f"/api/v1/common/query-executions/{args.execution_id}/results/{args.result_id}/export.csv", "filename": "query-result.csv"}
    if binding is not None:
        services = _approved_services(services, binding, name, sources)
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(services=services)))
    principal = Principal(user_id=owner, authentication_source="local_prototype")
    kwargs = {"request": request, "principal": principal}
    if "model_id" in type(args).model_fields:
        kwargs["model_id"] = read.id
    if name in _BODIES:
        body = args.model_dump(exclude={"model_id", "preview_id"}, exclude_unset=name == "update_explore")
        if name == "update_explore":
            # Merge the approved revision only. The store rechecks it when saving.
            if read.explore_revision != args.expected_revision:
                raise ModelConflictError(read.explore_revision)
            body["explore"] = {**read.explore.model_dump(exclude={"measure"}), **body["explore"]}
        kwargs["body"] = _BODIES[name].model_validate(body)
    elif name in {"delete_model", "delete_preview"}:
        kwargs["expected_revision"] = args.expected_revision
    elif name == "close_result":
        kwargs.update(args.model_dump())
    if name in {"update_preview", "delete_preview"}:
        kwargs["preview_id"] = args.preview_id
    if name in {"explain_model", "analyze_model"}:
        kwargs["body"] = routes.ExplainRequest(**kwargs["body"].model_dump(), analyze=name == "analyze_model")
    handler = {"analyze_model": routes.explain_model, "domain_values": routes.author_domain_values}.get(name)
    if handler is None:
        handler = getattr(query_routes if ACTIONS[name]["group"] == "Results" else routes, name)
    if name in COMPILED_READS:
        tasks = BackgroundTasks()
        result = handler(background_tasks=tasks, **kwargs)
        return _run_query(services, owner, binding, tasks, result)
    result = handler(**kwargs)
    if name in {"duplicate_model", "update_model", "patch_model", "update_layout", "update_explore"}:
        return _model_receipt(result)
    if name in {"create_preview", "update_preview"}:
        return _preview_receipt(_json(result))
    if name == "list_previews":
        return {"previews": [_json(p) for p in result.previews if not p.explore.measure]}
    if name == "get_model":
        context = _model_context(result)
        if file_target(binding):
            catalog = model_catalog(services, owner, result, fresh=True, expected=binding)
            exposed = result.definition.exposedFields
            context["nodes"] = [
                {"id": node.id, "table": node.table, "columns": [
                    column for column in catalog.columns[node.table]
                    if exposed is None or any(field.table == node.id and field.column == column for field in exposed)
                ]}
                for node in result.definition.nodes if not node.derivation and node.table in catalog.columns
            ]
        return context
    return _json(result)


def _run_query(services, owner, binding, tasks, result):
    """Join this tool's reservation once. Only deliver a still-authorized receipt."""
    execution_id = result["execution"]["id"]

    def check():
        check_target(services.connections, owner, binding.identity.profile_id, expected=binding)
        if services.connections.check_sources is not None:
            services.connections.check_sources()

    try:
        task, = tasks.tasks
        if task.is_async:
            raise RuntimeError("Schemoo execution requires a synchronous query runner")
        check()
    except Exception:
        services.console.cancel(owner, None, execution_id)
        raise
    try:
        task.func(*task.args, **task.kwargs)
        result["execution"] = _json(services.console.get_owned(owner, execution_id))
        check()
        return result
    except Exception:
        # A completed run may own a cursor even if receipt lookup failed.
        services.console.retire_read_target(owner, execution_id)
        raise


def check_subject(services, owner, model_id):
    """Opening a chat needs ownership, not the entire provider context."""
    if model_id:
        check_source(services.connections.for_product("schemoo"), owner, services.models.get(owner, model_id))


def context(services, owner, model_id):
    """Saved metadata only. Live catalog and row access require explicit tools."""
    return {**_inventory(services, owner), **selected_context(services, owner, model_id)}


def selected_context(services, owner, model_id):
    """A resumed review must not enumerate a new library or connection picker."""
    if not model_id:
        return {}
    model = services.models.get(owner, model_id)
    check_source(services.connections.for_product("schemoo"), owner, model)
    return {"model": _model_context(model)}


def zen_scope(services, owner, model_id, request=None):
    """Resolve the selected model's current product-visible database identity."""
    from schemii.common.ai.pi import PiError

    model = services.models.get(owner, model_id)
    try:
        binding = check_source(services.connections.for_product("schemoo"), owner, model)
    except ApiProblem as error:
        raise PiError("permission_changed", status=409) from error
    return ("schemoo", binding.identity.owner_id, binding.identity.profile_id)


def bootstrap_scope(services, owner, connection_id):
    """Use only a connection currently visible to this Schemoo actor."""
    from schemii.common.ai.pi import PiError

    if not connection_id:
        raise PiError("instance_access_denied", status=403)
    try:
        binding = check_target(services.connections.for_product("schemoo"), owner, connection_id)
    except Exception as error:
        raise PiError("instance_access_denied", status=403) from error
    return ("schemoo", binding.identity.owner_id, binding.identity.profile_id)
