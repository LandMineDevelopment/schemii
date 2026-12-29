"""Read one owner's saved measure vocabulary or execute one exact selection."""

from functools import partial
from secrets import token_hex
from types import SimpleNamespace

from schemii.common.api.errors import ApiProblem
from schemii.common.connections.operations import (
    TargetBinding,
    TargetOperation,
    TargetPermissions,
)

from .api_errors import api_errors
from .calculations import MeasureGraph
from .measure_queries import measure_description, require_saved_inputs
from .measures import validate_measures
from .models import ExploreState, ScopeSelection, SelectedField
from .prototype import validate_definition
from .query import uses_list_input
from .semantic_models import MeasureCatalog, MeasureExecution, MeasureQuery
from .service import (
    QueryPlanner,
    assistant_access,
    execute_query,
    load_model,
    model_access,
    model_catalog,
    plan_explore,
)
from .store import ModelConflictError


def _check_revision(models, owner, model_id, revision):
    # This callback survives the request. Keep only repository and pin, never
    # the login, planner, model document, supplied parameters or target session.
    with api_errors():
        current = models.get(owner, model_id)
        if current.revision != revision:
            raise ModelConflictError(
                current.revision, "The model changed. Review and reselect the measure."
            )


class _PinnedRead:
    """Use Console's Schemoo source check at dispatch and on retained reads."""

    product = "schemoo"
    binding: TargetBinding
    permissions: TargetPermissions
    source_entries = None  # No assistant continuation for consumer results.

    def __init__(self, services, owner, model):
        access = model_access(services)
        if assistant_access(services):
            raise ApiProblem(403, "measure_unavailable", "Sign in to read saved measures.")
        self.binding, self.permissions = access.check_permissions(
            owner, model.connection_id, TargetOperation.MODEL_READ
        )
        self.check_sources = partial(
            _check_revision, services.models, owner, model.id, model.revision
        )
        self.get = access.get
        self.use_operation = access.use_operation
        self.check_operation = access.check_operation
        self._check = access.check_permissions

    def check_permissions(self, *args, **options):
        # Do not accept a replacement role between inspection and reservation.
        decision = self._check(*args, expected_permissions=self.permissions, **options)
        self.check_sources()
        return decision


def _filter_input(parameter, conditions):
    key = parameter["id"]
    operators = {item["operator"] for item in conditions if item.get("parameterId") == key}
    multiple = uses_list_input(operators - {"is_null", "not_null"}, parameter["type"], key)
    default = parameter.get("defaultValue")
    return {
        "id": key,
        "type": parameter["type"],
        "multiple": multiple,
        "required": default in (None, []) or isinstance(default, str) and not default.strip(),
    }


def _policy(scope):
    behavior = "require_matching" if scope["kind"] == "required" else "keep_unmatched"
    return {
        "id": scope["id"],
        "kind": scope["kind"],
        "requirement": scope["requirement"],
        "rowBehavior": scope.get("rowBehavior") or behavior,
        "alternatives": [
            {
                "id": option["id"],
                "inputs": [
                    _filter_input(parameter, option["conditions"]) for parameter in option["inputs"]
                ],
            }
            for option in scope["alternatives"]
        ],
    }


def _definitions(model_id: str, planner: QueryPlanner) -> MeasureCatalog:
    rules = planner.rules
    graph = MeasureGraph(rules)
    visible = [key for key, entry in graph.entries.items() if entry["visibility"] == "visible"]
    if not visible:
        return MeasureCatalog(
            model_id=model_id,
            model_revision=planner.model_revision,
            measures=[],
            scopes=[],
        )
    if (
        planner.catalog.assistant
        or not planner.catalog.readable
        or any(issue["severity"] == "breaking" for issue in planner.issues)
    ):
        raise ValueError("Unavailable source")

    # Prove visible inputs, key and paths together, with no preview query or
    # dependence on a particular set of runtime parameter values.
    selected = [graph.resolve(key) for key in visible]
    measures = [item.definition for item in selected if not item.calculations]
    checked = {
        **rules,
        "measures": measures,
        "calculations": [],
        "root": selected[0].fact["input"]["table"],
    }
    validate_definition(planner.catalog, checked)
    validate_measures(planner.catalog, checked, preview=planner.preview)
    entries = []
    for item in selected:
        info = measure_description(item)
        info["requiredScopeIds"] = item.fact["requiredScopeIds"]
        if not item.calculations:
            # The graph requires every calculation leaf to be visible too.
            require_saved_inputs(rules, item)
            info["additivity"] = item.fact["additivity"]
        entries.append(info)
    return MeasureCatalog.model_validate(
        {
            "modelId": model_id,
            "modelRevision": planner.model_revision,
            "measures": entries,
            "scopes": [_policy(scope) for scope in rules["scopes"]],
        }
    )


def discover(services, owner, model_id, revision, check_session) -> MeasureCatalog:
    model = load_model(services, owner, model_id, revision)
    read = _PinnedRead(services, owner, model)
    catalog = model_catalog(
        services, owner, model, fresh=True, expected=read.binding, require_readable=True
    )
    try:
        planner = QueryPlanner(catalog, model.definition, model_revision=model.revision)
        definitions = _definitions(model.id, planner)
    except ValueError as error:
        # Graph diagnostics can name private aliases, columns and defaults.
        raise ApiProblem(
            422,
            "model_source_drift",
            "Review the saved measures and their source in the model editor.",
        ) from error
    read.check_permissions(
        owner, model.connection_id, TargetOperation.MODEL_READ, expected=read.binding
    )
    if check_session:
        check_session()
    return definitions


def execute_measure(
    services, owner, model_id, body: MeasureQuery, tasks, check_session
) -> MeasureExecution:
    model = load_model(services, owner, model_id, body.measure.modelRevision)
    read = _PinnedRead(services, owner, model)
    explore = ExploreState(
        measure=body.measure,
        limit=body.limit,
        fields=[SelectedField(table=f.table, column=f.column) for f in body.dimensions],
        selections={
            key: ScopeSelection(
                active=True, alternativeId=choice.alternative_id, values=choice.values
            )
            for key, choice in body.selections.items()
        },
    )
    try:
        plan = plan_explore(services, owner, model, explore, expected=read.binding)
    except ApiProblem as error:
        if error.code != "invalid_model_query":
            raise
        raise ApiProblem(
            422,
            error.code,
            "Check the grouping fields, filter choices and required inputs.",
        ) from error

    measure = plan.document["measure"]
    effective = {scope["id"] for scope in measure["effectiveScopes"]}
    for key, choice in body.selections.items():
        # Explore tolerates stale form values and inactive conditional filters.
        # A consumer explicitly requested these filters, so never ignore them.
        if (
            key not in effective
            or choice.values.keys() - plan.document["parameterValues"][key].keys()
        ):
            raise ApiProblem(
                422,
                "invalid_measure_scope",
                "Choose an applicable filter and its current inputs.",
            )

    result = execute_query(
        SimpleNamespace(console=services.console, connections=read),
        owner,
        model,
        "con_" + token_hex(16),
        plan,
        tasks,
        expected=read.binding,
        check_session=check_session,
    )
    return MeasureExecution(
        model_id=model.id,
        measure=body.measure,
        effective_scopes=measure["effectiveScopes"],
        output_index=measure["outputIndex"],
        row_limit=body.limit,
        completeness="unknown_at_limit" if body.dimensions else "single_aggregate",
        execution_url=result["executionUrl"],
    )
