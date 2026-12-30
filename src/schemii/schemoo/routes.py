"""Owner-scoped semantic modeling API, composed into the unified server."""

from types import SimpleNamespace

from fastapi import APIRouter, BackgroundTasks, Depends, Query, Request, Response
from pydantic import Field, StrictBool

from schemii.common.api.errors import ApiProblem
from schemii.common.connections.models import ConnectionId, is_file_id
from schemii.common.connections.operations import TargetBinding, TargetChangedError, TargetOperation
from schemii.common.metadata.models import Principal, get_current_principal
from schemii.common.query_executions.cancellation import worker_session_check
from .api_errors import api_errors
from .catalog import initial_positions, source_token, source_token_prefix
from .domain import ParameterValuesRequest, domain_table
from .models import (
    Contract, DomainValues, ExploreState, ExploreUpdate, LayoutUpdate, ModelCreate, ModelDefinition,
    ModelDuplicate, ModelPatch, ModelSummary, ModelUpdate, PreviewCreate, PreviewUpdate,
    SavedPreview, SchemooModel,
)
from .semantic import discover, execute_measure
from .semantic_models import MeasureCatalog, MeasureExecution, MeasureQuery, SemanticManifest
from .service import (
    AssistantModelAccess, assistant_access, document, domain_query, domain_values_plan, execute_query,
    load_model, model_access, model_catalog, model_write_access, patch_model_definition, plan_explore,
    replace_model_definition, validate_draft_connections, with_source_contract,
)

router = APIRouter(prefix="/api/v1/schemoo", tags=["schemoo"])


def _services(request: Request):
    return authoring_services(request.app.state.services)


def authoring_services(services):
    scoped = SimpleNamespace(**vars(services))
    if hasattr(services.connections, "for_product"):
        scoped.connections = services.connections.for_product("schemoo")
        scoped.workspace_connections = services.connections.for_product("schemii")
    return scoped


class CreateRequest(ModelCreate):
    database: str = Field(default="", max_length=63)
    source_token: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")


class ModelList(Contract):
    models: list[ModelSummary]


class PreviewList(Contract):
    previews: list[SavedPreview]


class PlanRequest(Contract):
    expected_revision: int = Field(ge=1)
    explore: ExploreState


class ValidateRequest(PlanRequest):
    definition: ModelDefinition | None = None


class ExecutionRequest(PlanRequest):
    console_id: str = Field(pattern=r"^con_[0-9a-f]{32}$")


class ExplainRequest(ExecutionRequest):
    analyze: StrictBool = False


class AuthorDomainRequest(Contract):
    expected_revision: int = Field(ge=1)
    definition: ModelDefinition
    domain: DomainValues
    search: str = Field(default="", max_length=500)
    console_id: str = Field(pattern=r"^con_[0-9a-f]{32}$")


@router.get("/catalog")
def get_catalog(request: Request, connection_id: ConnectionId,
                namespace: str = Query(min_length=1, max_length=63),
                principal: Principal = Depends(get_current_principal)) -> dict:
    with api_errors():
        return inspect_model_source(_services(request), principal.user_id, connection_id, namespace)


def inspect_model_source(services, owner, connection_id, namespace, *, expected: TargetBinding | None = None):
    access = model_access(services)
    binding = access.check_operation(owner, connection_id, TargetOperation.MODEL_READ, expected=expected)
    catalog = services.model_catalogs.get(
        services, owner, connection_id, namespace, fresh=True, expected=binding).document
    if not assistant_access(services):
        initial_positions(services, owner, catalog, binding)
    access.check_operation(owner, connection_id, TargetOperation.MODEL_READ, expected=binding)
    return {**catalog, "sourceToken": source_token(binding, namespace, catalog)}


@router.get("/models", response_model=ModelList)
def list_models(request: Request, principal: Principal = Depends(get_current_principal)):
    with api_errors():
        return ModelList(models=request.app.state.services.models.list(principal.user_id))


@router.post("/models", response_model=SchemooModel, status_code=201)
def create_model(body: CreateRequest, request: Request, principal: Principal = Depends(get_current_principal)):
    with api_errors():
        return create_model_from_source(_services(request), principal.user_id, body)


def create_model_from_source(services, owner, body: CreateRequest):
    access = model_access(services)
    if body.explore.measure:
        raise ApiProblem(422, "measure_unavailable", "Save the model before selecting a named measure.")
    if isinstance(access, AssistantModelAccess) and body.definition.named_measures:
        raise ApiProblem(422, "invalid_model_definition", "Assistant actions cannot author named measures.")
    binding = access.check_operation(owner, body.connection_id, TargetOperation.MODEL_READ)
    resource = binding.identity.resource
    # Legacy live-server requests may omit the token. Managed files and
    # inspected generations must carry both pieces of evidence.
    if "source_token" in body.model_fields_set or is_file_id(binding.identity.profile_id) or resource.generation is not None:
        if (not body.source_token or not body.catalog_fingerprint
                or not body.source_token.startswith(source_token_prefix(binding, body.namespace))):
            raise TargetChangedError()
    catalog = services.model_catalogs.get(
        services, owner, body.connection_id, body.namespace, fresh=True, expected=binding,
        require_readable=bool(body.definition.named_measures))
    if ((body.database and body.database != catalog.document["database"])
            or (body.source_token is not None and body.source_token != source_token(binding, body.namespace, catalog.document))
            or ("catalog_fingerprint" in body.model_fields_set and body.catalog_fingerprint != catalog.document["fingerprint"])):
        raise ApiProblem(409, "model_source_changed", "The source schema changed. Inspect it again before creating the model.")
    validate_draft_connections(catalog, body.definition)
    record = ModelCreate(name=body.name, connection_id=body.connection_id, namespace=body.namespace,
                         database=catalog.document["database"], catalog_fingerprint=body.catalog_fingerprint or catalog.document["fingerprint"],
                         definition=with_source_contract(catalog, body.definition),
                         layout=body.layout, explore=body.explore)

    if isinstance(access, AssistantModelAccess):
        # Approval checks the same lock plus all assistant source decisions.
        return services.models.create(
            owner, record, connection_owner_id=binding.identity.owner_id,
            require_account=access.requires_account, approval=access)

    def check_source(*, locked=None):
        return access.check_operation(owner, body.connection_id, TargetOperation.MODEL_READ, expected=binding, locked=locked)

    return services.models.create(
        owner, record, connection_owner_id=binding.identity.owner_id,
        check_source=check_source, require_account=access.requires_account)


@router.get("/models/{model_id}", response_model=SchemooModel)
def get_model(model_id: str, request: Request, principal: Principal = Depends(get_current_principal)):
    with api_errors():
        return load_model(_services(request), principal.user_id, model_id)


@router.get("/models/{model_id}/measures")
def list_measures(model_id: str, request: Request, expected_revision: int | None = Query(None, ge=1),
                  principal: Principal = Depends(get_current_principal)) -> MeasureCatalog:
    """Discover visible named measures and calculations on one owned model."""
    with api_errors():
        owner = principal.user_id
        return discover(_services(request), owner, model_id, expected_revision,
                        worker_session_check(request, owner))


@router.get("/models/{model_id}/measures/manifest")
def measure_manifest(model_id: str, request: Request, expected_revision: int = Query(ge=1),
                     principal: Principal = Depends(get_current_principal)) -> SemanticManifest:
    """Transfer public semantics without a live model handle or source credentials."""
    with api_errors():
        owner = principal.user_id
        definitions = discover(_services(request), owner, model_id, expected_revision,
                               worker_session_check(request, owner))
        return SemanticManifest(model_revision=definitions.model_revision, measures=definitions.measures,
                                scopes=definitions.scopes)


@router.post("/models/{model_id}/duplicate", response_model=SchemooModel, status_code=201)
def duplicate_model(model_id: str, body: ModelDuplicate, request: Request,
                    principal: Principal = Depends(get_current_principal)):
    with api_errors():
        services = _services(request)
        source = load_model(services, principal.user_id, model_id, body.expected_revision)
        connection = services.connections.get(principal.user_id, source.connection_id)
        if connection.database != source.database:
            raise ApiProblem(409, "model_source_changed", "The model's connection now targets a different database.")
        measured = bool(source.definition.named_measures)
        approval = model_write_access(services, principal.user_id, source, measured=measured)
        if measured:
            catalog = model_catalog(services, principal.user_id, source, fresh=True, require_readable=True,
                                    expected=approval.binding)
            with_source_contract(catalog, source.definition, source.definition)
        return services.models.duplicate(principal.user_id, model_id, body,
                                         require_account=services.connections.requires_account,
                                         approval=approval)


@router.put("/models/{model_id}", response_model=SchemooModel)
def update_model(model_id: str, body: ModelUpdate, request: Request, principal: Principal = Depends(get_current_principal)):
    with api_errors():
        return replace_model_definition(_services(request), principal.user_id, model_id, body)


@router.put("/models/{model_id}/layout", response_model=SchemooModel)
def update_layout(model_id: str, body: LayoutUpdate, request: Request, principal: Principal = Depends(get_current_principal)):
    with api_errors():
        services = _services(request)
        model = load_model(services, principal.user_id, model_id)
        approval = model_write_access(services, principal.user_id, model)
        return services.models.update_layout(principal.user_id, model_id, body, approval=approval)


@router.patch("/models/{model_id}", response_model=SchemooModel)
def patch_model(model_id: str, body: ModelPatch, request: Request, principal: Principal = Depends(get_current_principal)):
    with api_errors():
        return patch_model_definition(_services(request), principal.user_id, model_id, body)


def _preview_access(services, owner, model_id, explore, *, working=False):
    if not working and not explore.measure:
        return assistant_access(services)
    model = load_model(services, owner, model_id)
    if working and model.explore.measure and "measure" not in explore.model_fields_set:
        raise ApiProblem(409, "measure_selection_required", "Reload Explore and explicitly select or clear the measure.")
    approval = model_write_access(services, owner, model, measured=bool(explore.measure))
    if explore.measure:
        plan_explore(services, owner, model, explore, expected=approval.binding)
    return approval


@router.put("/models/{model_id}/explore", response_model=SchemooModel)
def update_explore(model_id: str, body: ExploreUpdate, request: Request, principal: Principal = Depends(get_current_principal)):
    with api_errors():
        services = _services(request)
        approval = _preview_access(services, principal.user_id, model_id, body.explore, working=True)
        return services.models.update_explore(principal.user_id, model_id, body, approval=approval)


@router.get("/models/{model_id}/dependencies")
def model_dependencies(model_id: str, request: Request,
                       principal: Principal = Depends(get_current_principal)):
    with api_errors():
        return {"dashboards": request.app.state.services.models.dashboard_dependencies(principal.user_id, model_id)}


@router.delete("/models/{model_id}", status_code=204)
def delete_model(model_id: str, request: Request, expected_revision: int = Query(ge=1),
                 principal: Principal = Depends(get_current_principal)):
    with api_errors():
        services = request.app.state.services
        services.models.delete(principal.user_id, model_id, expected_revision, approval=assistant_access(services))
        return Response(status_code=204)


@router.get("/models/{model_id}/previews", response_model=PreviewList)
def list_previews(model_id: str, request: Request, principal: Principal = Depends(get_current_principal)):
    with api_errors():
        return PreviewList(previews=request.app.state.services.models.list_previews(principal.user_id, model_id))


@router.post("/models/{model_id}/previews", response_model=SavedPreview, status_code=201)
def create_preview(model_id: str, body: PreviewCreate, request: Request, principal: Principal = Depends(get_current_principal)):
    with api_errors():
        services = _services(request)
        approval = _preview_access(services, principal.user_id, model_id, body.explore)
        return services.models.create_preview(principal.user_id, model_id, body, approval=approval)


@router.put("/models/{model_id}/previews/{preview_id}", response_model=SavedPreview)
def update_preview(model_id: str, preview_id: str, body: PreviewUpdate, request: Request,
                   principal: Principal = Depends(get_current_principal)):
    with api_errors():
        services = _services(request)
        approval = _preview_access(services, principal.user_id, model_id, body.explore)
        return services.models.update_preview(principal.user_id, model_id, preview_id, body, approval=approval)


@router.delete("/models/{model_id}/previews/{preview_id}", status_code=204)
def delete_preview(model_id: str, preview_id: str, request: Request, expected_revision: int = Query(ge=1),
                   principal: Principal = Depends(get_current_principal)):
    with api_errors():
        services = request.app.state.services
        services.models.delete_preview(principal.user_id, model_id, preview_id, expected_revision,
                                       approval=assistant_access(services))
        return Response(status_code=204)


@router.post("/models/{model_id}/validate")
def validate_model(model_id: str, body: ValidateRequest, request: Request, principal: Principal = Depends(get_current_principal)) -> dict:
    with api_errors():
        services = _services(request)
        model = load_model(services, principal.user_id, model_id, body.expected_revision)
        return plan_explore(services, principal.user_id, model, body.explore, draft=body.definition).document


@router.post("/models/{model_id}/plan")
def plan_model(model_id: str, body: PlanRequest, request: Request, principal: Principal = Depends(get_current_principal)) -> dict:
    with api_errors():
        services = _services(request)
        model = load_model(services, principal.user_id, model_id, body.expected_revision)
        return plan_explore(services, principal.user_id, model, body.explore).document


def _execution_source(services, request, owner, model_id, body):
    # In-process assistant calls have an approved turn instead of a browser login.
    check = None if assistant_access(services) else worker_session_check(request, owner)
    model = load_model(services, owner, model_id, body.expected_revision)
    binding = model_access(services).check_operation(
        owner, model.connection_id, TargetOperation.MODEL_READ,
        also=(TargetOperation.EXPLAIN,) if isinstance(body, ExplainRequest) else (),
    )
    return model, binding, check


@router.post("/models/{model_id}/executions", status_code=201)
def execute_model(model_id: str, body: ExecutionRequest | MeasureQuery, request: Request, background_tasks: BackgroundTasks,
                  principal: Principal = Depends(get_current_principal)) -> MeasureExecution | dict:
    """Reserve an Explore preview or a pinned consumer query on the same Stop-enabled route."""
    with api_errors():
        services = _services(request)
        if isinstance(body, MeasureQuery):
            return execute_measure(services, principal.user_id, model_id, body, background_tasks,
                                   worker_session_check(request, principal.user_id))
        model, binding, check = _execution_source(services, request, principal.user_id, model_id, body)
        plan = plan_explore(services, principal.user_id, model, body.explore, expected=binding)
        return execute_query(services, principal.user_id, model, body.console_id, plan, background_tasks,
                             expected=binding, check_session=check)


@router.post("/models/{model_id}/explain", status_code=201)
def explain_model(model_id: str, body: ExplainRequest, request: Request, background_tasks: BackgroundTasks,
                  principal: Principal = Depends(get_current_principal)) -> dict:
    """Explain an owned saved model on a fresh read-only snapshot."""
    with api_errors():
        services = _services(request)
        model, binding, check = _execution_source(services, request, principal.user_id, model_id, body)
        plan = plan_explore(services, principal.user_id, model, body.explore, expected=binding)
        return execute_query(services, principal.user_id, model, body.console_id, plan, background_tasks,
                             expected=binding, explain=body.analyze, check_session=check)


@router.post("/models/{model_id}/parameter-values", status_code=201)
def parameter_values(model_id: str, body: ParameterValuesRequest, request: Request, background_tasks: BackgroundTasks,
                     principal: Principal = Depends(get_current_principal)) -> dict:
    with api_errors():
        services = _services(request)
        model, binding, check = _execution_source(services, request, principal.user_id, model_id, body)
        catalog = model_catalog(services, principal.user_id, model, fresh=True, expected=binding)
        return execute_query(services, principal.user_id, model, body.console_id,
                             domain_query(catalog, model, body), background_tasks,
                             expected=binding, check_session=check)


@router.post("/models/{model_id}/domain-values", status_code=201)
def author_domain_values(model_id: str, body: AuthorDomainRequest, request: Request, background_tasks: BackgroundTasks,
                         principal: Principal = Depends(get_current_principal)) -> dict:
    """Browse draft bindings using the owned model's live source, without saving the draft."""
    with api_errors():
        services = _services(request)
        model, binding, check = _execution_source(services, request, principal.user_id, model_id, body)
        catalog = model_catalog(services, principal.user_id, model, fresh=True, expected=binding)
        domain = document(body.domain)
        try:
            table = domain_table(domain, document(body.definition)["nodes"])
        except ValueError as error:
            raise ApiProblem(422, "parameter_unbound", str(error)) from error
        plan = domain_values_plan(catalog, table, domain["column"], domain.get("labelColumn") or domain["column"], body.search)
        return execute_query(services, principal.user_id, model, body.console_id, plan, background_tasks,
                             expected=binding, check_session=check)
