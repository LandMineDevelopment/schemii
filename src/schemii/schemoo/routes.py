"""Owner-scoped semantic modeling API, composed into the unified server."""

from contextlib import contextmanager
from types import SimpleNamespace
from fastapi import APIRouter, BackgroundTasks, Depends, Query, Request, Response
from pydantic import Field, StrictBool
from schemii.common.api.errors import ApiProblem
from schemii.common.api.targets import target_api_problem
from schemii.common.backends import BackendUnavailableError
from schemii.common.backends.files import SnapshotError, SnapshotReadError, WorkingError
from schemii.common.connections.file_http import snapshot_problem, working_problem
from schemii.common.connections.operations import TargetBinding, TargetChangedError, TargetOperation
from schemii.common.connections.policy import ConnectionTargetForbiddenError
from schemii.common.connections.store import ConnectionNotFoundError
from schemii.common.metadata.models import Principal, get_current_principal
from schemii.common.metadata.limit_events import LimitEventNotice
from schemii.common.backends.errors import GatewayError
from schemii.common.connections.models import ConnectionId, is_file_id
from schemii.common.query_executions.cancellation import worker_session_check
from schemii.common.query_executions.errors import ConsoleServiceError
from .catalog import initial_positions, source_token, source_token_prefix
from .models import (Contract, ModelCreate, ModelDuplicate, ModelUpdate, ModelPatch, LayoutUpdate, ExploreUpdate,
                     ModelDefinition, ExploreState, SchemooModel, ModelSummary, DomainValues,
                     PreviewCreate, PreviewUpdate, SavedPreview)
from .store import (ModelInUseError, ModelNotFoundError, ModelConflictError, ModelStorageUnavailableError, ModelLimitError, ModelDocumentLimitError, PreviewNameConflictError)
from .service import (AssistantModelAccess, assistant_access, load_model, model_access, model_catalog, plan_query, execute_query, domain_query, domain_values_plan,
                      document, patch_model_definition, replace_model_definition, validate_draft_connections,
                      with_source_contract)
from .domain import domain_table

router = APIRouter(prefix="/api/v1/schemoo", tags=["schemoo"])


def _services(request: Request):
    return authoring_services(request.app.state.services)


def authoring_services(services):
    scoped = SimpleNamespace(**vars(services))
    if hasattr(services.connections, "for_product"):
        scoped.connections = services.connections.for_product("schemoo")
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


class ParameterValuesRequest(Contract):
    expected_revision: int = Field(ge=1)
    scope_id: str = Field(min_length=1, max_length=200)
    alternative_id: str = Field(min_length=1, max_length=200)
    parameter_id: str = Field(min_length=1, max_length=200)
    search: str = Field(default="", max_length=500)
    console_id: str = Field(pattern=r"^con_[0-9a-f]{32}$")


class AuthorDomainRequest(Contract):
    expected_revision: int = Field(ge=1)
    definition: ModelDefinition
    domain: DomainValues
    search: str = Field(default="", max_length=500)
    console_id: str = Field(pattern=r"^con_[0-9a-f]{32}$")


@contextmanager
def api_errors():
    try:
        yield
    except TargetChangedError as error:
        raise ApiProblem(409, "model_source_changed", "The database connection changed. Reload its source.") from error
    except ConnectionTargetForbiddenError as error:
        raise ApiProblem(403, error.code, str(error)) from error
    except BackendUnavailableError as error:
        raise ApiProblem(503, error.code, str(error)) from error
    except (ModelNotFoundError, ConnectionNotFoundError) as error:
        raise ApiProblem(404, "model_source_not_found", str(error)) from error
    except ModelInUseError as error:
        raise ApiProblem(409, "model_in_use", str(error), details={"dashboards": error.dashboards}) from error
    except ModelConflictError as error:
        raise ApiProblem(409, "model_revision_conflict", str(error), details={"currentRevision": error.current_revision}) from error
    except PreviewNameConflictError as error:
        raise ApiProblem(409, "preview_name_conflict", str(error)) from error
    except ModelLimitError as error:
        raise ApiProblem(409, "model_limit_reached", str(error), limit_event=LimitEventNotice(
            resource="semantic_models", limit_name="resources.maximum_models_per_user", configured_limit=error.limit)) from error
    except ModelDocumentLimitError as error:
        raise ApiProblem(413, "model_document_limit_reached", str(error), limit_event=LimitEventNotice(
            resource="semantic_model_document", limit_name="resources.maximum_model_document_bytes", configured_limit=error.limit)) from error
    except ModelStorageUnavailableError as error:
        raise ApiProblem(503, "model_storage_unavailable", str(error), retryable=True) from error
    except (SnapshotError, SnapshotReadError) as error:
        raise snapshot_problem(error) from error
    except WorkingError as error:
        raise working_problem(error) from error
    except GatewayError as error:
        raise target_api_problem(error) from error
    except ConsoleServiceError as error:
        raise ApiProblem(error.status, error.code, str(error), details=error.details,
                         retryable=error.retryable, limit_event=error.limit_event) from error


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
        initial_positions(services, owner, catalog)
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
    binding = access.check_operation(owner, body.connection_id, TargetOperation.MODEL_READ)
    resource = binding.identity.resource
    # Legacy live-server requests may omit the token. Managed files and
    # inspected generations must carry both pieces of evidence.
    if "source_token" in body.model_fields_set or is_file_id(binding.identity.profile_id) or resource.generation is not None:
        if (not body.source_token or not body.catalog_fingerprint
                or not body.source_token.startswith(source_token_prefix(binding, body.namespace))):
            raise TargetChangedError()
    catalog = services.model_catalogs.get(
        services, owner, body.connection_id, body.namespace, fresh=True, expected=binding)
    if ((body.database and body.database != catalog.document["database"])
            or (body.source_token is not None and body.source_token != source_token(binding, body.namespace, catalog.document))
            or ("catalog_fingerprint" in body.model_fields_set and body.catalog_fingerprint != catalog.document["fingerprint"])):
        raise ApiProblem(409, "model_source_changed", "The source schema changed. Inspect it again before creating the model.")
    if any(edge.kind == "logical" for edge in body.definition.edges):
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


@router.post("/models/{model_id}/duplicate", response_model=SchemooModel, status_code=201)
def duplicate_model(model_id: str, body: ModelDuplicate, request: Request,
                    principal: Principal = Depends(get_current_principal)):
    with api_errors():
        services = _services(request)
        source = load_model(services, principal.user_id, model_id)
        connection = services.connections.get(principal.user_id, source.connection_id)
        if connection.database != source.database:
            raise ApiProblem(409, "model_source_changed", "The model's connection now targets a different database.")
        return services.models.duplicate(principal.user_id, model_id, body,
                                         require_account=services.connections.requires_account,
                                         approval=assistant_access(services))


@router.put("/models/{model_id}", response_model=SchemooModel)
def update_model(model_id: str, body: ModelUpdate, request: Request, principal: Principal = Depends(get_current_principal)):
    with api_errors():
        return replace_model_definition(_services(request), principal.user_id, model_id, body)


@router.put("/models/{model_id}/layout", response_model=SchemooModel)
def update_layout(model_id: str, body: LayoutUpdate, request: Request, principal: Principal = Depends(get_current_principal)):
    with api_errors():
        services = request.app.state.services
        return services.models.update_layout(principal.user_id, model_id, body, approval=assistant_access(services))


@router.patch("/models/{model_id}", response_model=SchemooModel)
def patch_model(model_id: str, body: ModelPatch, request: Request, principal: Principal = Depends(get_current_principal)):
    with api_errors():
        return patch_model_definition(_services(request), principal.user_id, model_id, body)


@router.put("/models/{model_id}/explore", response_model=SchemooModel)
def update_explore(model_id: str, body: ExploreUpdate, request: Request, principal: Principal = Depends(get_current_principal)):
    with api_errors():
        services = request.app.state.services
        return services.models.update_explore(principal.user_id, model_id, body, approval=assistant_access(services))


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
        services = request.app.state.services
        return services.models.create_preview(principal.user_id, model_id, body, approval=assistant_access(services))


@router.put("/models/{model_id}/previews/{preview_id}", response_model=SavedPreview)
def update_preview(model_id: str, preview_id: str, body: PreviewUpdate, request: Request,
                   principal: Principal = Depends(get_current_principal)):
    with api_errors():
        services = request.app.state.services
        return services.models.update_preview(principal.user_id, model_id, preview_id, body, approval=assistant_access(services))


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
        return plan_query(model_catalog(services, principal.user_id, model), body.definition or model.definition,
                          body.explore, model.catalog_fingerprint).document


@router.post("/models/{model_id}/plan")
def plan_model(model_id: str, body: PlanRequest, request: Request, principal: Principal = Depends(get_current_principal)) -> dict:
    with api_errors():
        services = _services(request)
        model = load_model(services, principal.user_id, model_id, body.expected_revision)
        return plan_query(model_catalog(services, principal.user_id, model), model.definition, body.explore, model.catalog_fingerprint).document


def _execution_source(services, request, owner, model_id, body):
    # In-process assistant calls have an approved turn instead of a browser login.
    check = None if assistant_access(services) else worker_session_check(request, owner)
    model = load_model(services, owner, model_id, body.expected_revision)
    binding = model_access(services).check_operation(
        owner, model.connection_id, TargetOperation.MODEL_READ,
        also=(TargetOperation.EXPLAIN,) if isinstance(body, ExplainRequest) else (),
    )
    catalog = model_catalog(services, owner, model, fresh=True, expected=binding)
    return model, catalog, binding, check


@router.post("/models/{model_id}/executions", status_code=201)
def execute_model(model_id: str, body: ExecutionRequest, request: Request, background_tasks: BackgroundTasks,
                  principal: Principal = Depends(get_current_principal)) -> dict:
    with api_errors():
        services = _services(request)
        model, catalog, binding, check = _execution_source(services, request, principal.user_id, model_id, body)
        plan = plan_query(catalog, model.definition, body.explore, model.catalog_fingerprint)
        return execute_query(services, principal.user_id, model, body.console_id, plan, background_tasks,
                             expected=binding, check_session=check)


@router.post("/models/{model_id}/explain", status_code=201)
def explain_model(model_id: str, body: ExplainRequest, request: Request, background_tasks: BackgroundTasks,
                  principal: Principal = Depends(get_current_principal)) -> dict:
    """Explain an owned saved model on a fresh read-only snapshot."""
    with api_errors():
        services = _services(request)
        model, catalog, binding, check = _execution_source(services, request, principal.user_id, model_id, body)
        plan = plan_query(catalog, model.definition, body.explore, model.catalog_fingerprint)
        return execute_query(services, principal.user_id, model, body.console_id, plan, background_tasks,
                             expected=binding, explain=body.analyze, check_session=check)


@router.post("/models/{model_id}/parameter-values", status_code=201)
def parameter_values(model_id: str, body: ParameterValuesRequest, request: Request, background_tasks: BackgroundTasks,
                     principal: Principal = Depends(get_current_principal)) -> dict:
    with api_errors():
        services = _services(request)
        model, catalog, binding, check = _execution_source(services, request, principal.user_id, model_id, body)
        return execute_query(services, principal.user_id, model, body.console_id,
                             domain_query(catalog, model, body), background_tasks,
                             expected=binding, check_session=check)


@router.post("/models/{model_id}/domain-values", status_code=201)
def author_domain_values(model_id: str, body: AuthorDomainRequest, request: Request, background_tasks: BackgroundTasks,
                         principal: Principal = Depends(get_current_principal)) -> dict:
    """Browse draft bindings using the owned model's live source, without saving the draft."""
    with api_errors():
        services = _services(request)
        model, catalog, binding, check = _execution_source(services, request, principal.user_id, model_id, body)
        domain = document(body.domain)
        try:
            table = domain_table(domain, document(body.definition)["nodes"])
        except ValueError as error:
            raise ApiProblem(422, "parameter_unbound", str(error)) from error
        plan = domain_values_plan(catalog, table, domain["column"], domain.get("labelColumn") or domain["column"], body.search)
        return execute_query(services, principal.user_id, model, body.console_id, plan, background_tasks,
                             expected=binding, check_session=check)
