"""Read-only projections for shared dashboards. Execution uses the original saved documents."""

from contextlib import contextmanager
from dataclasses import asdict
import hmac
import json
import secrets

from schemii.common.api.errors import ApiProblem
from schemii.schemoo.catalog import source_issues, source_token
from schemii.schemoo.api_errors import api_errors
from schemii.schemoo.service import QueryPlanner, document, load_model, model_catalog
from .tile_measures import measure_fields, validation_selections
from .tile_queries import DashboardPlanning, plan_tile_output, tile_report_query


# A refresh hint, never an authorization token. A restart safely resets local choices.
_BINDING_KEY = secrets.token_bytes(32)


def viewer_scopes(model, dashboard, catalog):
    """New model revisions are unpublished until the author updates the dashboard."""
    if model.revision != dashboard.model_revision:
        return []
    return dashboard_prompts(model.definition, dashboard, catalog)


def dashboard_prompts(definition, dashboard, catalog):
    """Controls a viewer can answer if this definition is used for the dashboard."""
    columns = {
        table["name"]: {c["name"] for c in table["columns"]}
        for table in catalog.document["tables"]
    }
    sources = {
        node.id: node.table for node in definition.nodes if not node.derivation
    }

    def readable_domain(domain):
        if domain is None:
            return True
        # Like domain_query, resolve aliases before considering any saved table hint.
        table = (
            sources.get(domain.nodeId) if domain.nodeId is not None else domain.table
        )
        fields = columns.get(table, ())
        return domain.column in fields and (
            not domain.labelColumn or domain.labelColumn in fields
        )

    def readable_rule(condition):
        fields = columns.get(sources.get(condition.table), ())
        return (
            condition.column in fields
            and (not condition.compareColumn or condition.compareColumn in fields)
            and readable_domain(condition.domain)
        )

    def available(option):
        return all(readable_rule(c) for c in option.conditions) and all(
            readable_domain(item.domain) for item in option.inputs
        )

    # Dropping individual alternatives could silently change the default.
    return [
        scope
        for scope in definition.scopes
        if (
            (scope.requirement == "optional" and scope.id in dashboard.optional_filters)
            or (scope.requirement == "required" and scope.kind == "required")
        )
        and all(available(option) for option in scope.alternatives)
    ]


def _opaque_key(binding):
    return hmac.digest(
        _BINDING_KEY, json.dumps(binding, sort_keys=True).encode(), "sha256"
    ).hex()


def viewer_binding_key(access, model, catalog):
    """Compare authorized report snapshots without exposing either connection."""
    return _opaque_key([
        access.grant,
        asdict(access.source),
        access.dashboard.revision,
        model.id,
        model.revision,
        source_token(access.binding, model.namespace, catalog.document),
    ])


def _binding_key(model, scope):
    # Include alias targets as well as the saved conditions and domain definitions.
    # A keyed digest prevents testing guesses about hidden literal values offline.
    aliases = {c.table for option in scope.alternatives for c in option.conditions}
    aliases.update(
        item.domain.nodeId
        for option in scope.alternatives
        for item in [*option.conditions, *option.inputs]
        if item.domain
    )
    sources = {
        node.id: node.table for node in model.definition.nodes if node.id in aliases
    }
    binding = [
        model.id,
        model.connection_id,
        model.database,
        model.namespace,
        sources,
        document(scope),
    ]
    return _opaque_key(binding)


def _option(scope, selection):
    return next(
        (
            item
            for item in scope.alternatives
            if selection.alternativeId is None or item.id == selection.alternativeId
        ),
        None,
    )


def _public_inputs(option):
    bound = {condition.parameterId for condition in option.conditions}
    return {item.id for item in option.inputs if item.id in bound}


def viewer_control(model, scope):
    def control(item):
        result = item.model_dump(include={"id", "label", "type", "defaultValue"})
        if item.domain:
            label = item.domain.labelColumn
            result["domain"] = {"hasLabel": bool(label and label != item.domain.column)}
        return result

    alternatives = []
    for option in scope.alternatives:
        bindings = [
            {"parameterId": c.parameterId, "operator": c.operator}
            for c in option.conditions
            if c.parameterId is not None
        ]
        bound = _public_inputs(option)
        alternatives.append(
            {
                "id": option.id,
                "label": option.label,
                "inputs": [control(item) for item in option.inputs if item.id in bound],
                "conditions": bindings
                or ([{"fixed": True}] if option.conditions else []),
            }
        )
    return {
        "id": scope.id,
        "label": scope.label,
        "kind": scope.kind,
        "bindingKey": _binding_key(model, scope),
        "requirement": scope.requirement,
        "alternatives": alternatives,
    }


def check_viewer_parameter(scopes, body):
    if not any(
        scope.id == body.scope_id
        and option.id == body.alternative_id
        and body.parameter_id in _public_inputs(option)
        for scope in scopes
        for option in scope.alternatives
    ):
        raise ApiProblem(
            403,
            "report_parameter_forbidden",
            "This filter is not available on the dashboard.",
        )


def readable_fields(definition, catalog):
    columns = {
        table["name"]: {c["name"] for c in table["columns"]}
        for table in catalog.document["tables"]
    }
    fields = {
        node.id: columns.get(node.table, set())
        for node in definition.nodes
        if not node.derivation
    }
    derived = [node for node in definition.nodes if node.derivation]
    if not derived:
        return fields
    # Check derived inputs, operands, grouping, connections and conditions against
    # the live catalog without treating unrelated author baselines as dependencies.
    issues = source_issues(
        catalog.document, {"nodes": [document(node) for node in definition.nodes]}
    )
    unavailable = {issue.get("location") or issue.get("nodeId") for issue in issues}
    for node in derived:
        if node.id not in unavailable:
            fields[node.id] = set(node.derivation.groupBy) | {
                output.id for output in node.derivation.outputs
            }
    return fields


def viewer_dashboard(services, actor, dashboard):
    """Use one current grant-scoped catalog for both the dashboard and assistant controls."""
    model = load_model(services, actor, dashboard.model_id)
    catalog = model_catalog(services, actor, model, fresh=True,
                            require_readable=dashboard.has_named_measures or dashboard.has_comparisons)
    return project_viewer_dashboard(model, dashboard, catalog)


def project_viewer_dashboard(model, dashboard, catalog):
    """Project the report and its controls against the same authorized catalog."""
    scopes = viewer_scopes(model, dashboard, catalog)
    fields = readable_fields(model.definition, catalog)
    exposed = model.definition.exposedFields
    allowed = (
        {(field.table, field.column) for field in exposed}
        if exposed is not None
        else None
    )

    def readable(field):
        return field.column in fields.get(field.table, ()) and (
            allowed is None or (field.table, field.column) in allowed
        )

    # A reference is report content. Prove its KPI against this viewer's
    # catalog, including hidden saved-measure inputs, before exposing it.
    planner = None
    if dashboard.has_comparisons and model.revision == dashboard.model_revision:
        planner = QueryPlanner(catalog, model.definition, model.catalog_fingerprint, model_revision=model.revision)

    def comparison(tile):
        if not tile.comparison or not planner:
            return None
        try:
            selections = validation_selections(scopes, dashboard, tile)
            explore = tile_report_query(dashboard, tile, selections).explore
            plan = plan_tile_output(planner, tile, explore, bounded=True)
            measure_fields(plan, tile, catalog, model.definition)
        except ApiProblem as error:
            if error.status_code != 422:
                raise
            return None  # Leave per-tile diagnostics to the authorized execution.
        return tile.comparison

    # Keep tile IDs and titles for per-tile errors even when all fields are unavailable.
    tiles = [
        tile.model_copy(
            update={
                "report_filters": [],
                "selections": {},
                "dimensions": [field for field in tile.dimensions if readable(field)],
                "measure": None,
                "comparison": comparison(tile),
                "measures": [field for field in tile.measures if readable(field)],
                "detail_fields": [
                    field for field in tile.detail_fields if readable(field)
                ]
                if tile.kind == "detail"
                else [],
                "time_analysis": tile.time_analysis
                if tile.time_analysis and readable(tile.time_analysis)
                else None,
            }
        )
        for tile in dashboard.tiles
    ]
    optional = {scope.id for scope in scopes if scope.requirement == "optional"}
    selections = {}
    for scope in scopes:
        selected = dashboard.selections.get(scope.id)
        if selected is None:
            continue
        option = _option(scope, selected)
        if option is None:
            continue
        bound = _public_inputs(option)
        values = {key: value for key, value in selected.values.items() if key in bound}
        selections[scope.id] = selected.model_copy(update={"values": values})
    return dashboard.model_copy(
        update={
            "tiles": tiles,
            "selections": selections,
            "optional_filters": [
                key for key in dashboard.optional_filters if key in optional
            ],
        }
    ), scopes


def _saved_selections(model, dashboard):
    selections = {}
    for scope in model.definition.scopes:
        saved = dashboard.selections.get(scope.id)
        if saved is None:
            continue
        option = _option(scope, saved)
        if option is None:
            if scope.requirement == "optional" and not saved.active:
                continue
            # A broken active rule must not silently switch to another predicate.
            raise ApiProblem(
                422,
                "invalid_model_query",
                "Ask the report owner to review the saved filters.",
            )
        values = {
            item.id: saved.values[item.id]
            for item in option.inputs
            if item.id in saved.values
        }
        selections[scope.id] = saved.model_copy(update={"values": values})
    return selections


def viewer_planning(services, actor, dashboard, submitted):
    """Validate edits against the same request-local catalog used to compile the tiles."""
    planning = DashboardPlanning(services, actor, dashboard)
    model = planning.load_model()
    selections = _saved_selections(model, dashboard)
    scopes = (
        {
            scope.id: scope
            for scope in viewer_scopes(model, dashboard, planning.model_catalog())
        }
        if submitted
        else {}
    )
    for key, choice in (submitted or {}).items():
        scope = scopes.get(key)
        option = _option(scope, choice) if scope else None
        public = _public_inputs(option) if option else set()
        if (
            option is None
            or (choice.active and scope.requirement != "optional")
            or choice.values.keys() - public
        ):
            raise ApiProblem(
                403,
                "report_filter_forbidden",
                "This filter is not available on the dashboard.",
            )
        # The compiler validates even legacy unbound inputs. Only the saved
        # dashboard can supply those values, never a browser or assistant.
        saved = selections.get(key)
        hidden = {}
        if saved and _option(scope, saved) is option:
            hidden = {
                name: value
                for name, value in saved.values.items()
                if name not in public
            }
        selections[key] = choice.model_copy(
            update={"values": {**hidden, **choice.values}}
        )
    planning.dashboard = dashboard.model_copy(update={"selections": selections})
    return planning


@contextmanager
def report_planning(permissions):
    """Keep author diagnostics, including source drift and bindings, out of viewer errors."""
    try:
        yield
    except ValueError as error:
        if permissions["edit"]:
            raise
        raise ApiProblem(422, "invalid_dashboard", "Ask the report owner to review this tile.") from error
    except ApiProblem as error:
        if not permissions["edit"] and (error.code.startswith(("measure_", "invalid_measure_"))
                                        or error.code == "invalid_dashboard"):
            raise ApiProblem(error.status_code, "invalid_dashboard", "Ask the report owner to review this tile.") from error
        if permissions["edit"] or error.code not in {
            "model_source_drift", "field_not_exposed", "invalid_model_query", "parameter_unbound",
        }:
            raise
        message = ("Check the report filters and try again. If the problem persists, contact the report owner."
                   if error.code == "invalid_model_query" else
                   "This report uses unavailable fields. Ask the report owner to review it.")
        raise ApiProblem(error.status_code, error.code, message) from error


@contextmanager
def parameter_lookup_errors(permissions):
    """Database execution codes, messages and details may all contain private information."""
    if permissions["edit"]:
        yield
        return
    try:
        with api_errors():
            yield
    except (ApiProblem, ValueError) as error:
        code = "report_parameter_lookup_failed"
        status = getattr(error, "status_code", 422)
        if (
            isinstance(error, ApiProblem)
            and status in (403, 409)
            and error.code
            in {
                "report_access_revoked",
                "report_source_forbidden",
                "report_parameter_forbidden",
                "dashboard_revision_conflict",
                "report_connection_changed",
            }
        ):
            code = error.code
        message = (
            "This filter is not available on the dashboard."
            if status == 403
            else "Could not load filter values. Refresh the report and try again."
        )
        raise ApiProblem(
            status, code, message, retryable=getattr(error, "retryable", False)
        ) from error
