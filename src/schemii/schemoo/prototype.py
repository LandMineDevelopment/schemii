"""Catalog-validated prototype compiler; explicit FK roles, scopes and filters.

This is deliberately not a cost optimizer. ``today`` defaults use one UTC date
per compilation. Filter requirement and unmatched-row handling are independent.
"""

from sqlglot import exp

from .calculation_queries import calculation_query
from .catalog import ModelCatalog
from .measure_queries import measure_metadata
from .join_types import validate_join_types
from .joins import matching_branches, multiplying_relationships, refuse_repetition, resolve_edges, validate_summary_grain
from .query import GeneratedQuery, aggregate as aggregate_field, calculated, filter_values, predicate, uses_list_input, validate_scalar
from .models import Condition

from collections import deque
from collections.abc import Collection
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from functools import cached_property
import math
import re
from uuid import UUID
from .domain import domain_table
from . import derived


class ModelValidationError(ValueError):
    """Validation error with optional UI diagnostics, never executable SQL."""

    def __init__(self, message, **details):
        super().__init__(message)
        self.details = details


def _list(value, label, maximum):
    if not isinstance(value, list) or len(value) > maximum or any(not isinstance(item, dict) for item in value):
        raise ValueError(f"{label} must be a list of at most {maximum} objects.")
    return value


def _parameter_value(value, kind, label, today):
    if kind == "date":
        try:
            if isinstance(value, str):
                value = value.strip()
                relative = re.fullmatch(r"today(?:\s*([+-])\s*(\d{1,7})(?:\s+days?)?)?", value, re.IGNORECASE)
                if relative:
                    offset = int(relative[2] or 0) * (-1 if relative[1] == "-" else 1)
                    return (date.fromisoformat(today) + timedelta(days=offset)).isoformat()
            return date.fromisoformat(value).isoformat()
        except (TypeError, ValueError, OverflowError):
            raise ValueError(f"{label} requires YYYY-MM-DD, today, or today +/- a whole number of days (for example, today - 365), within years 1–9999.") from None
    if kind == "number":
        try:
            if type(value) not in (str, int, float):
                raise ValueError()
            # Keep the existing syntax and finite range checks before expanding
            # an exponent. Never use a rounded float to bind an integer.
            number = float(value)
            if not math.isfinite(number):
                raise ValueError()
            if not isinstance(value, str):
                return value
            exact = Decimal(value)
        except (InvalidOperation, ValueError, OverflowError):
            raise ValueError(f"{label} requires a finite number.") from None
        if exact.is_zero():
            return 0
        if exact == exact.to_integral_value():
            return int(exact)
        if Decimal(str(number)) != exact:
            raise ValueError(f"{label} cannot be represented without losing precision.")
        return number
    if kind == "integer":
        try:
            if isinstance(value, bool) or not str(value).strip().lstrip("+-").isdigit():
                raise ValueError()
            return int(value)
        except (TypeError, ValueError):
            raise ValueError(f"{label} requires a whole number.") from None
    if kind == "uuid":
        try:
            return str(UUID(str(value)))
        except (TypeError, ValueError, AttributeError):
            raise ValueError(f"{label} requires a valid UUID.") from None
    if kind == "boolean":
        if value is True or value == "true":
            return True
        if value is False or value == "false":
            return False
        raise ValueError(f"{label} requires true or false.")
    if kind == "source":
        # Domain lookups retain the source scalar type (including false and 0).
        # Use the same validation as fixed literals; never stringify selections.
        validate_scalar(value)
    elif kind != "text" or not isinstance(value, str):
        raise ValueError("Unsupported parameter type or value.")
    return value


def resolve_parameter(parameter, conditions, supplied, today):
    """Parse one model input without a query. None means a runtime value is still needed."""
    key = parameter["id"]
    kind, label = parameter.get("type", "text"), parameter.get("label") or key
    operators = {item.get("operator", "eq") for item in conditions if item.get("parameterId") == key}
    multiple = uses_list_input(operators - {"is_null", "not_null"}, kind, label)
    if (value := supplied.get(key)) in (None, "", []):
        value = parameter.get("defaultValue")
    if value in (None, []) or isinstance(value, str) and not value.strip():
        return None
    if multiple:
        return [_parameter_value(member, kind, label, today) for member in filter_values(value)]
    if isinstance(value, list):
        raise ValueError(f"{label} accepts one value; use IN to select multiple values.")
    return _parameter_value(value, kind, label, today)


def _id(value, label):
    if not isinstance(value, str) or not value or len(value) > 200:
        raise ValueError(f"{label} must be a nonempty identifier of at most 200 characters.")
    return value


def _path_length(parents, node, root):
    """Count edges in one BFS parent map without retaining another graph shape."""
    length = 0
    while node != root:
        node = parents[node][0]
        length += 1
    return length


class _Model:
    def __init__(self, catalog, request):
        if not isinstance(request, dict):
            raise ValueError("Query request must be an object.")
        self.dialect = catalog.dialect
        self.column_details = catalog.columns
        self.tables = {name: set(columns) for name, columns in self.column_details.items()}
        self.table_details = {table["name"]: table for table in catalog.document["tables"]}
        self.nodes = {}
        nodes = request["nodes"] if "nodes" in request else [{"id": name, "table": name} for name in self.tables]
        for node in _list(nodes, "Nodes", 100):
            key = _id(node.get("id"), "Node ID")
            if key in self.nodes or not isinstance(node.get("table"), str) or node["table"] not in self.tables:
                raise ValueError("Model nodes need unique IDs and known physical tables.")
            # Older browser drafts did not persist alias labels. Their stable
            # node ID is the only unambiguous fallback; current drafts carry
            # the author-facing label explicitly.
            label = node.get("label", key)
            if not isinstance(label, str) or not label.strip() or len(label.strip()) > 100:
                raise ValueError("Model object labels must be nonempty text of at most 100 characters.")
            self.nodes[key] = {**node, "label": label.strip()}
        derived.configure(self)
        self.edges = resolve_edges(self, catalog, request)
        self.graph = {key: [] for key in self.nodes}
        for key, edge in self.edges.items():
            if edge.enabled:
                self.graph[edge.source].append((edge.target, key))
                self.graph[edge.target].append((edge.source, key))
        derived.attach(self)

    def validate(self, item):
        if not isinstance(item, dict):
            raise ValueError("Each field or condition must be an object.")
        node, column = item.get("table"), item.get("column")
        if node == "" or column == "":
            raise ValueError("Choose a source column for each field or filter condition.")
        if not isinstance(node, str) or node not in self.nodes or not isinstance(column, str) or column not in self.columns[node]:
            raise ValueError(f"Unknown model field: {node}.{column}.")
        if item.get("compareColumn") is not None:
            # Direct compiler callers use dictionaries; enforce the same operand
            # contract as API and persisted definitions before generating SQL.
            Condition.model_validate({key: value for key, value in item.items() if key != "valueSource"})
            if item.get("valueSource") == "today":
                raise ValueError("Choose either Today or a comparison column, not both.")
            compare = item["compareColumn"]
            if self.nodes[node].get("derivation") or compare not in self.tables[self.nodes[node]["table"]]:
                raise ValueError(f"Unknown physical comparison column on this source: {node}.{compare}.")
            details = self.column_details[self.nodes[node]["table"]]
            validate_join_types(self.dialect, details[column].data_type, details[compare].data_type, comparison=True)
        if item.get("operator") == "range_contains_date":
            details = self.column_details[self.nodes[node]["table"]].get(column)
            if node in self.derived or details is None or details.family != "date_range":
                raise ValueError("Contains date requires a date range source column.")
        return node

    def cycles(self):
        # TODO(schemoo-graph): Replace the per-edge BFS below with one Tarjan
        # bridge-finding DFS (tracking parent edge IDs so parallel FKs and self
        # loops remain correct). Keep model-wide cycle edges available for red
        # canvas diagnostics, but only let cycles in a compiled query's
        # participating subgraph block that preview.
        # An undirected edge belongs to a cycle exactly when its endpoints are
        # still connected after removing that edge. Handles aliases/self/parallel.
        cycles = []
        for key, edge in self.edges.items():
            if not edge.enabled:
                continue
            visited, queue = {edge.source}, deque([edge.source])
            while queue:
                for neighbor, candidate in self.graph[queue.popleft()]:
                    if candidate != key and neighbor not in visited:
                        visited.add(neighbor)
                        queue.append(neighbor)
            if edge.target in visited:
                cycles.append(key)
        return cycles


def validate_connections(catalog: ModelCatalog, graph: dict) -> None:
    """Drafts must bind their joins, but may still have cycles or incomplete filters."""
    _Model(catalog, graph)


def analyze_model(catalog: ModelCatalog, request: dict) -> dict:
    """Validate alias bindings and expose every enabled cycle edge before execution."""
    return {"cycleEdges": _Model(catalog, request).cycles()}


def validate_definition(catalog: ModelCatalog, definition: dict) -> dict:
    """Validate authored references without requiring report-time input values.

    Draft saves may be incomplete. Atomic edits and assistant saves use this
    stricter boundary so an unbound condition cannot silently break a saved model.
    Query compilation remains responsible for values and participating paths.
    """
    model = _Model(catalog, definition)
    root = definition.get("root")
    if root not in model.nodes or root in model.derived:
        raise ValueError("Choose a known physical model object as the starting object.")
    cycles = model.cycles()
    if cycles:
        raise ModelValidationError("Enabled relationships contain cycles or ambiguous paths. Disable cycle edges or create separate aliases.", cycleEdges=cycles)
    for field in definition.get("exposedFields") or []:
        try:
            model.validate(field)
        except ValueError as error:
            if catalog.assistant:
                raise ValueError("An exposed field is unavailable. Review field restrictions in the model editor.") from error
            raise
    for scope in definition.get("scopes", []):
        alternatives = scope.get("alternatives", [])
        if not alternatives or len({a["id"] for a in alternatives}) != len(alternatives):
            raise ModelValidationError("A model filter needs alternatives with unique IDs.", scopeId=scope["id"])
        for alternative in alternatives:
            inputs = alternative.get("inputs", [])
            input_ids = {p["id"] for p in inputs}
            if len(input_ids) != len(inputs):
                raise ModelValidationError("Parameter input IDs must be unique within an alternative.", scopeId=scope["id"], alternativeId=alternative["id"])
            for index, condition in enumerate(alternative.get("conditions", [])):
                try:
                    model.validate(condition)
                    if condition["table"] in model.derived:
                        raise ValueError("Filter calculated source fields, not calculated outputs.")
                    if condition.get("parameterId") is not None and condition["parameterId"] not in input_ids:
                        raise ValueError("The condition references an unknown parameter input.")
                except ValueError as error:
                    raise ModelValidationError(str(error), scopeId=scope["id"], alternativeId=alternative["id"], conditionIndex=index) from error
            for item in [*inputs, *alternative.get("conditions", [])]:
                domain = item.get("domain")
                if domain:
                    columns = model.tables.get(domain_table(domain, model.nodes.values()), set())
                    if domain.get("column") not in columns or domain.get("labelColumn") and domain["labelColumn"] not in columns:
                        raise ModelValidationError("The domain references an unknown source column or display label.", scopeId=scope["id"], alternativeId=alternative["id"])
    return {"cycleEdges": cycles}


@dataclass(frozen=True)
class _SelectedScope:
    scope: dict
    alternative: dict
    selection: dict
    conditions: list[dict]
    enabled: bool


class PreparedPreview:
    """Graph facts for one catalog and authored definition, never query inputs."""

    def __init__(self, catalog: ModelCatalog, rules: dict):
        self.catalog = catalog
        self.model = _Model(catalog, rules)
        self.cycle_edges = self.model.cycles()
        self._routes = {}
        self._relationships = {key: rules[key] for key in ("edges", "relationships") if key in rules}

    def paths_from(self, root):
        if root not in self._routes:
            self._routes[root] = _traverse_model(self.model, root)
        return self._routes[root]

    @cached_property
    def physical(self):
        # All ordinary edges were checked to have physical endpoints. Summary
        # subqueries must still exclude calculated nodes from field validation.
        nodes = [node for key, node in self.model.nodes.items() if key not in self.model.derived]
        return PreparedPreview(self.catalog, {"nodes": nodes, **self._relationships})

    def compile(self, request, *, summary=None, named_measure=None, bounded=True, today=None,
                participation_fields=None, scope_outer_nodes=None, parameters=None):
        if request.get("measure"):
            raise ValueError("Resolve the measure against a saved model before compiling.")
        validated = _validate_preview_request(
            self, request, today=today, participation_fields=participation_fields,
            scope_outer_nodes=scope_outer_nodes,
        )
        return _PreviewCompiler(
            _plan_preview(validated, summary=summary), parameters=parameters, bounded=bounded, named_measure=named_measure,
        ).compile()


@dataclass
class _ValidatedPreview:
    prepared: PreparedPreview
    request: dict
    root: str
    fields: list[dict]
    limit: int
    row_filters: list[dict]
    existence: list[tuple[str, list[dict]]]
    report_condition_nodes: set[str]
    selected_scopes: list[_SelectedScope]
    participation_fields: list[dict]
    scope_outer_nodes: Collection[str] | None
    today: str


@dataclass
class _PreviewPlan:
    validated: _ValidatedPreview
    summary: dict | None
    parents: dict[str, tuple[str, str] | None]
    participating: set[str]
    active_scopes: list[str]
    parameter_values: dict
    source_filters: dict[str, list[dict]]
    scope_joins: set[str]
    matching_joins: set[str]
    existence: list[tuple[str, list[dict]]]
    outer: set[str]
    aliases: dict[str, str]


@dataclass
class _ScopeParticipation:
    parameter_values: dict
    source_filters: dict[str, list[dict]]
    preserved_required_nodes: set[str]
    matching: list[dict]


@dataclass
class _OutputCompilation:
    expressions: list[exp.Expression]
    grouping: list[exp.Expression]
    aggregated: bool
    warnings: list[str]
    repetition_diagnostics: list[dict]


def _validated_conditions(model: _Model, value) -> list[dict]:
    result = _list(value, "Conditions", 32)
    for condition in result:
        model.validate(condition)
        if condition["table"] in model.derived:
            raise ValueError("Filtering calculated outputs is not supported yet. Filter their source fields instead.")
    return result


def _traverse_model(model: _Model, start: str) -> dict[str, tuple[str, str] | None]:
    parents: dict[str, tuple[str, str] | None] = {start: None}
    queue = deque([start])
    while queue:
        previous = queue.popleft()
        for node, key in model.graph[previous]:
            if node not in parents:
                parents[node] = (previous, key)
                queue.append(node)
    return parents


def _path_nodes(
    model: _Model,
    parents: dict[str, tuple[str, str] | None],
    root: str,
    nodes: set[str],
) -> set[str]:
    unreachable = sorted(
        (node for node in nodes if node not in parents),
        key=lambda node: model.nodes[node]["label"].casefold(),
    )
    if unreachable:
        candidates = []
        for order, candidate in enumerate(model.nodes):
            if candidate in model.derived:
                continue
            routes = _traverse_model(model, candidate)
            if nodes.issubset(routes):
                score = sum(_path_length(routes, node, candidate) for node in nodes)
                candidates.append((score, order, candidate))
        suggestion = min(candidates, default=None)
        labels = [model.nodes[node]["label"] for node in unreachable]
        target = ", ".join(labels[:2]) + (f" and {len(labels) - 2} more" if len(labels) > 2 else "")
        details = {"unreachableNodes": unreachable}
        if suggestion:
            candidate = suggestion[2]
            details["suggestedRoot"] = {"id": candidate, "label": model.nodes[candidate]["label"]}
        root_label = model.nodes[root]["label"]
        raise ModelValidationError(
            f'Starting object "{root_label}" cannot reach {target}. '
            + ("Choose a connected starting object or enable the intended relationships."
               if suggestion else "Connect the sources or remove a disconnected output or filter."),
            **details,
        )
    result = {root}
    for node in nodes:
        while node != root:
            result.add(node)
            node = parents[node][0]
    return result


def _validate_preview_request(
    prepared: PreparedPreview,
    request: dict,
    *,
    today: str | None,
    participation_fields: list[dict] | None,
    scope_outer_nodes: Collection[str] | None,
) -> _ValidatedPreview:
    """Validate request shape and resolve authored scope alternatives."""
    model = prepared.model
    if prepared.cycle_edges:
        raise ModelValidationError(
            "Enabled relationships contain cycles or ambiguous paths. Disable cycle edges or create separate aliases.",
            cycleEdges=list(prepared.cycle_edges),
        )
    root = request.get("root")
    if not isinstance(root, str) or root not in model.nodes:
        raise ValueError("Choose a known root table.")
    if root in model.derived:
        raise ValueError("Choose a physical model object as the starting object; derived sources are fields attached to their owner.")
    fields = _list(request.get("fields", []), "Fields", 64)
    if not fields:
        raise ValueError("Select between 1 and 64 fields.")
    limit = request.get("limit", 100)
    if type(limit) is not int or not 1 <= limit <= 100:
        raise ValueError("Preview limit must be between 1 and 100 rows.")

    legacy_filters = _validated_conditions(model, request.get("filters", []))
    report_groups = _list(request.get("reportFilters", []), "Report filters", 32)
    row_filters = list(legacy_filters)
    existence: list[tuple[str, list[dict]]] = []
    report_condition_nodes: set[str] = set()
    for group in report_groups:
        mode = group.get("mode")
        conditions = _validated_conditions(model, group.get("conditions", []))
        if not conditions:
            raise ValueError("A report filter needs at least one condition.")
        if mode == "rows":
            row_filters.extend(conditions)
        elif mode in ("exists", "not_exists"):
            existence.append((mode, conditions))
        else:
            raise ValueError("Report filter mode must be rows, exists, or not_exists.")
        report_condition_nodes.update(item["table"] for item in conditions)
    for field in fields:
        model.validate(field)

    selections = request.get("selections", {})
    if not isinstance(selections, dict):
        raise ValueError("Parameter selections must be an object.")
    scopes = _list(request.get("scopes", []), "Model scopes", 32)
    selected_scopes: list[_SelectedScope] = []
    seen = set()
    for scope in scopes:
        scope_id = _id(scope.get("id"), "Scope ID")
        if scope_id in seen or scope.get("kind") not in ("required", "conditional"):
            raise ValueError("Scopes need unique IDs and an always-evaluated or source-conditional reach.")
        requirement = scope.get("requirement")
        if requirement is None:  # Compatibility with drafts saved by the earlier contract.
            requirement = {"automatic": "required", "optional": "optional"}.get(
                scope.get("activation", "automatic"), scope.get("activation"))
        if requirement not in ("required", "optional"):
            raise ValueError("Scope requirement must be required or optional.")
        if scope.get("rowBehavior") not in (None, "keep_unmatched", "require_matching"):
            raise ValueError("Filter row behavior must be keep_unmatched or require_matching.")
        seen.add(scope_id)
        alternatives = _list(scope.get("alternatives", []), "Alternatives", 12)
        if not alternatives:
            raise ValueError("A model scope needs at least one alternative.")
        alternative_ids = [_id(alternative.get("id"), "Alternative ID") for alternative in alternatives]
        if len(set(alternative_ids)) != len(alternative_ids):
            raise ValueError("Alternative IDs must be unique within a scope.")
        selection = selections.get(scope_id, {})
        if not isinstance(selection, dict):
            raise ValueError("Each parameter selection must be an object.")
        choice = selection.get("alternativeId", alternatives[0]["id"])
        alternative = next((item for item in alternatives if item["id"] == choice), None)
        if alternative is None:
            raise ValueError(f"Unknown alternative for {scope.get('label', scope_id)}.")
        conditions = _validated_conditions(model, alternative.get("conditions", []))
        enabled = requirement == "required" or selection.get("active") is True
        selected_scopes.append(_SelectedScope(scope, alternative, selection, conditions, enabled))

    return _ValidatedPreview(
        prepared=prepared,
        request=request,
        root=root,
        fields=fields,
        limit=limit,
        row_filters=row_filters,
        existence=existence,
        report_condition_nodes=report_condition_nodes,
        selected_scopes=selected_scopes,
        participation_fields=fields if participation_fields is None else participation_fields,
        scope_outer_nodes=scope_outer_nodes,
        today=today or datetime.now(timezone.utc).date().isoformat(),
    )


def _resolve_scope_participation(
    validated: _ValidatedPreview,
    participating: set[str],
    active_scope_ids: list[str],
) -> _ScopeParticipation:
    """Resolve active scope values and split row predicates from existence predicates."""
    parameter_values: dict = {}
    source_filters = {node: [] for node in participating}
    preserved_required_nodes: set[str] = set()
    matching: list[dict] = []
    for selected in validated.selected_scopes:
        if not selected.enabled:
            continue
        scope, alternative, items = selected.scope, selected.alternative, selected.conditions
        applicable = items if scope["kind"] == "required" else [
            item for item in items if item["table"] in participating
        ]
        if scope["kind"] == "conditional" and not applicable:
            continue
        scope_id = scope["id"]
        supplied = selected.selection.get("values", {})
        if not isinstance(supplied, dict):
            raise ValueError("Parameter values must be an object.")
        values, input_ids = {}, set()
        for parameter in _list(alternative.get("inputs", []), "Parameters", 16):
            key = _id(parameter.get("id"), "Parameter ID")
            if key in input_ids:
                raise ValueError("Parameter IDs must be unique within an alternative.")
            input_ids.add(key)
            domain = parameter.get("domain")
            if domain is not None:
                if not isinstance(domain, dict) or not isinstance(domain.get("table"), str) or not isinstance(domain.get("column"), str):
                    raise ValueError("Choose a domain value column in the parameter setup.")
                model = validated.prepared.model
                domain_columns = model.tables.get(domain_table(domain, model.nodes.values()), set())
                label_column = domain.get("labelColumn", "")
                if not isinstance(label_column, str) or domain["column"] not in domain_columns or (label_column and label_column not in domain_columns):
                    raise ValueError("The parameter domain references an unknown source column or display label.")
            values[key] = resolve_parameter(parameter, items, supplied, validated.today)
            if values[key] is None:
                raise ModelValidationError(
                    f"{scope.get('label', scope_id)} requires {parameter.get('label', key)}.",
                    activeScopes=active_scope_ids,
                    requiredNodes=sorted(participating),
                    scopeId=scope_id,
                    parameterId=key,
                )
        resolved = []
        for condition in applicable:
            parameter_id = condition.get("parameterId")
            if parameter_id is not None and (not isinstance(parameter_id, str) or parameter_id not in values):
                raise ValueError("A condition references an undefined parameter.")
            resolved.append({
                **condition,
                "_scope_id": scope_id,
                "value": values[parameter_id] if parameter_id is not None else condition.get("value"),
            })
        parameter_values[scope_id] = values
        row_behavior = scope.get("rowBehavior") or (
            "require_matching" if scope["kind"] == "required" else "keep_unmatched"
        )
        if row_behavior == "require_matching" and resolved:
            matching.extend(resolved)
        else:
            for item in resolved:
                source_filters[item["table"]].append(item)
                if scope["kind"] == "required":
                    preserved_required_nodes.add(item["table"])
    return _ScopeParticipation(parameter_values, source_filters, preserved_required_nodes, matching)


def _plan_preview(validated: _ValidatedPreview, *, summary) -> _PreviewPlan:
    """Plan relation participation, active scopes, and stable aliases."""
    model, root = validated.prepared.model, validated.root
    parents = validated.prepared.paths_from(root)
    # _path_nodes adds the starting object. Require it after a switch only if a field or filter uses it.
    participating = {model.validate(field) for field in validated.participation_fields}
    participating.update(validated.report_condition_nodes)
    participating.update(item["table"] for item in validated.row_filters)
    for selected in validated.selected_scopes:
        if selected.enabled and selected.scope["kind"] == "required":
            participating.update(item["table"] for item in selected.conditions)
    participating = _path_nodes(model, parents, root, participating)
    active_scope_ids = [
        selected.scope["id"]
        for selected in validated.selected_scopes
        if selected.enabled and (
            selected.scope["kind"] == "required"
            or any(item["table"] in participating for item in selected.conditions)
        )
    ]
    scope_participation = _resolve_scope_participation(validated, participating, active_scope_ids)
    selected = _path_nodes(model, parents, root, {
        item["table"] for item in (*validated.fields, *validated.row_filters)
    })
    scope_joins = _path_nodes(model, parents, root, scope_participation.preserved_required_nodes) - selected
    matching = _path_nodes(model, parents, root, {item["table"] for item in scope_participation.matching})
    # A drill uses the original measures for participation plus the selected details.
    if scope_joins and (summary or any(
        field.get("aggregate", "none") != "none"
        or model.derived.get(field["table"], {}).get("kind") == "aggregate"
        for field in validated.participation_fields
    )):
        # Retain paths only to prefiltered sources used by a matching rule.
        # An unselected ancestor shared by two paths can still use EXISTS.
        shared = scope_participation.preserved_required_nodes & matching
        retained = _path_nodes(model, parents, root, shared) - selected
        for node in scope_joins - retained:
            for item in scope_participation.source_filters[node]:
                predicate(item, None, [], model.dialect)  # Validate without adding unused binds.
        scope_joins = retained
    outer = selected | scope_joins
    visible = outer if validated.scope_outer_nodes is None else outer.intersection(validated.scope_outer_nodes)
    # Explicit report EXISTS groups remain independent, even on the same alias.
    branches = matching_branches(scope_participation.matching, parents, visible)
    existence = list(validated.existence)
    existence.extend(("required", conditions) for conditions in branches)
    aliases = {node: f"t{index}" for index, node in enumerate(node for node in parents if node in outer)}
    for node in outer:
        if node in model.derived and model.derived[node]["kind"] == "row":
            aliases[node] = aliases[model.derived[node]["source"]]
    return _PreviewPlan(
        validated=validated,
        summary=summary,
        parents=parents,
        participating=participating,
        active_scopes=active_scope_ids,
        parameter_values=scope_participation.parameter_values,
        source_filters=scope_participation.source_filters,
        scope_joins=scope_joins,
        matching_joins=visible & matching,
        existence=existence,
        outer=outer,
        aliases=aliases,
    )


class _PreviewCompiler:
    """Compile a planned query into SQL and its user-facing diagnostics."""

    def __init__(self, plan: _PreviewPlan, *, parameters, bounded=True, named_measure=None):
        self.plan = plan
        self.named_measure = named_measure
        self.effective_scopes: set[str] = set()
        self.scope_inputs: set[tuple[str, str]] = set()
        self.parameters = [] if parameters is None else parameters
        self.validated = plan.validated
        self.model = self.validated.prepared.model
        self.bounded = bounded
        self.aggregate_relations = {}
        self.aggregate_plans = []
        self.outer_graph = {node: [] for node in plan.outer}
        for node in plan.parents:
            if node == self.validated.root or node not in plan.outer:
                continue
            previous, key = plan.parents[node]
            self.outer_graph[node].append((previous, key))
            self.outer_graph[previous].append((node, key))

    def compile_predicate(self, item: dict, aliases: dict | None):
        if item.get("operator") == "range_contains_date":
            self.model.validate(item)
        if "_scope_id" in item:
            self.effective_scopes.add(item["_scope_id"])
        return predicate(item, aliases, self.parameters, self.model.dialect, scope_inputs=self.scope_inputs)

    def compile_output_predicates(self, output: dict, names: dict):
        conditions = output.get("conditions", [])
        if not conditions:
            return None
        return exp.and_(*(
            self.compile_predicate(
                {**condition, "value": self.validated.today} if condition.get("valueSource") == "today" else condition,
                names,
            ) for condition in conditions
        ))

    def compile_aggregate_relation(self, node: str) -> exp.Select:
        if node in self.aggregate_relations:
            return self.aggregate_relations[node]
        model, request = self.model, self.validated.request
        definition = model.derived[node]
        owner = definition["source"]
        needed = {field["column"] for field in self.validated.fields if field["table"] == node}
        outputs = [output for output in definition["outputs"] if output["id"] in needed]
        inner_fields = [{"table": owner, "column": name} for name in definition["groupBy"]]
        inner_fields.extend({"table": output.get("nodeId", owner), "column": output["column"]} for output in outputs)
        inner_request = {**request, "root": owner, "fields": inner_fields, "filters": [], "reportFilters": []}
        inner = self.validated.prepared.physical.compile(
            inner_request, summary={**definition, "outputs": outputs},
            bounded=False, today=self.validated.today, parameters=self.parameters,
        )
        self.effective_scopes.update(inner.effective_scopes)
        self.scope_inputs.update(inner.scope_inputs)
        self.aggregate_plans.append(inner.metadata)
        self.aggregate_relations[node] = inner.select
        return inner.select

    def relation(self, node: str, alias: str):
        if node in self.model.derived:
            return self.compile_aggregate_relation(node).subquery(alias)
        namespace = self.validated.prepared.catalog.document["namespace"]
        physical = exp.table_(self.model.nodes[node]["table"], db=namespace, quoted=True)
        clauses = self.plan.source_filters.get(node, [])
        if not clauses:
            return physical.as_(alias, table=True)
        # A column grant is sufficient. SELECT * would also request hidden fields.
        columns = [exp.column(name, quoted=True) for name in self.model.column_details[self.model.nodes[node]["table"]]]
        return exp.select(*columns).from_(physical).where(*(
            self.compile_predicate(item, None) for item in clauses
        )).subquery(alias)

    def measure_relationships(self, node, operation, label):
        relationships = multiplying_relationships(self.model, self.outer_graph, node)
        for relationship in relationships:
            if self.named_measure or relationship["toNode"] in self.plan.scope_joins:
                refuse_repetition(operation, label, relationship)
        return relationships

    def compile_outputs(self) -> _OutputCompilation:
        expressions: list[exp.Expression] = []
        grouping: list[exp.Expression] = []
        labels: set[str] = set()
        summary = self.plan.summary
        aggregated = summary is not None or any(f.get("aggregate", "none") != "none" for f in self.validated.fields)
        operations = {}
        if summary:
            validate_summary_grain(self.model, self.outer_graph, self.plan.parents, summary)
            operations = dict(enumerate(summary["outputs"], start=len(summary["groupBy"])))
        warnings, repetition_diagnostics = [], []
        for field_index, field in enumerate(self.validated.fields):
            node, name = field["table"], field["column"]
            alias = self.plan.aliases[node]
            expression: exp.Expression = exp.column(name, table=alias, quoted=True)
            aggregate = field.get("aggregate", "none")
            # Use the author-facing label, since internal node IDs can be generated aliases.
            label = f"{self.model.nodes[node]['label']}.{name}"
            definition = self.model.derived.get(node)
            if definition:
                output = next((item for item in definition["outputs"] if item["id"] == name), None)
                if output:
                    label = f"{self.model.nodes[node]['label']}.{output['label']}"
                    if definition.get("connection") and output["operation"] in {"count", "count_distinct"}:
                        # A grouped child relation has no row for missing children.
                        expression = exp.Coalesce(this=expression, expressions=[exp.Literal.number(0)])
                    if definition["kind"] == "row":
                        expression = calculated(
                            output,
                            exp.column(output["column"], table=alias, quoted=True),
                            exp.column(output["operand"], table=alias, quoted=True),
                            self.model.dialect, self.parameters,
                        )
                        clause = self.compile_output_predicates(output, self.plan.aliases)
                        if clause is not None:
                            expression = exp.Case(ifs=[exp.If(this=clause, true=expression)])
            if field_index in operations:
                operation = operations[field_index]
                expression = calculated(operation, expression, None, self.model.dialect, self.parameters)
                clause = self.compile_output_predicates(operation, self.plan.aliases)
                if clause is not None:
                    expression = exp.Filter(this=expression, expression=exp.Where(this=clause))
                aggregate = "derived"
                label = operation["id"]
            elif summary:
                label = name
            if aggregate == "none":
                if not aggregated and self.plan.scope_joins and definition and definition["kind"] == "aggregate":
                    self.measure_relationships(node, None, label)
                if expression not in grouping:
                    grouping.append(expression)
            elif isinstance(aggregate, str) and aggregate in {"count", "count_distinct", "sum", "avg", "min", "max"}:
                relationships = []
                if self.named_measure or aggregate in {"count", "sum", "avg"}:
                    relationships = self.measure_relationships(node, aggregate, label)
                if relationships:
                    message = (
                        f"{aggregate.upper()} of {label} may be affected by repeated rows from joins. "
                        "The selected aggregation runs as configured. Consider a separate aggregate source "
                        "grouped at this measure's grain; use COUNT DISTINCT only when you intend to count distinct values."
                    )
                    repetition_diagnostics.append({
                        "code": "measure_repetition",
                        "message": message,
                        "outputIndex": field_index,
                        "measure": {"table": node, "column": name, "aggregate": aggregate, "label": f"{aggregate.upper()} of {label}"},
                        "relationships": relationships,
                    })
                    warnings.append(message)
                label = self.named_measure.definition["label"] if self.named_measure else f"{aggregate}({label})"
                expression = aggregate_field(expression, aggregate)
            elif aggregate != "derived" or not summary:
                raise ValueError("Unsupported aggregation.")
            if label in labels:
                raise ValueError(f"Field selected twice: {label}.")
            labels.add(label)
            expressions.append(expression.as_(label, quoted=True))
        return _OutputCompilation(expressions, grouping, aggregated, warnings, repetition_diagnostics)

    def compile_joins(self, query: exp.Select) -> list[str]:
        warnings, names = [], self.plan.aliases
        for node in self.plan.parents:
            if node == self.validated.root or node not in self.plan.outer:
                continue
            previous, key = self.plan.parents[node]
            edge = self.model.edges[key]
            if edge.kind == "derived":
                definition = self.model.derived[node]
                if definition["kind"] == "row":
                    continue
                equalities = []
                connection = definition.get("connection")
                for column, target_column in edge.pairs:
                    details = self.model.column_details[self.model.nodes[previous]["table"]][target_column]
                    operator = exp.EQ if connection or details.nullable is False else exp.NullSafeEQ
                    equalities.append(operator(
                        this=exp.column(column, table=names[node], quoted=True),
                        expression=exp.column(target_column, table=names[previous], quoted=True),
                    ))
                condition = exp.and_(*equalities)
            else:
                condition = edge.equality(names)
                if node not in edge.unique:
                    warnings.append(f"Joining {previous} to {node} can repeat {previous} rows and multiply totals.")
            # A required match may accept a real NULL, never an absent row.
            join_type = "INNER" if node in self.plan.matching_joins else "LEFT"
            query.join(self.relation(node, names[node]), on=condition, join_type=join_type, copy=False)
        return warnings

    def compile_existence_predicates(self) -> list[exp.Expression]:
        where = [self.compile_predicate(item, self.plan.aliases) for item in self.validated.row_filters]
        for index, (mode, items) in enumerate(self.plan.existence):
            nodes = _path_nodes(
                self.model,
                self.plan.parents,
                self.validated.root,
                {item["table"] for item in items},
            )
            names = {
                node: f"e{index}_{position}"
                for position, node in enumerate(node for node in self.plan.parents if node in nodes)
            }
            names[self.validated.root] = "t0"
            if mode == "required":
                # Mandatory scope constrains the actual returned detail, not merely
                # some other matching child of the root. Reuse every shared outer alias,
                # and introduce only scope-only branches inside EXISTS.
                names.update({node: self.plan.aliases[node] for node in nodes & self.plan.matching_joins})
                nodes = nodes - self.plan.matching_joins
                if not nodes:
                    where.extend(self.compile_predicate(item, names) for item in items)
                    continue
            # Keep outer references in WHERE so PostgreSQL can pull up EXISTS into
            # a semi/anti join. An outer reference in JOIN ON prevents that rewrite
            # and can force a separate subtree traversal for every outer row.
            local_nodes = nodes if mode == "required" else nodes - {self.validated.root}
            body = exp.select(exp.Literal.number(1))
            correlations: list[exp.Expression] = []
            for node in self.plan.parents:
                if node not in local_nodes:
                    continue
                previous, edge_id = self.plan.parents[node]
                equality = self.model.edges[edge_id].equality(names)
                source = self.relation(node, names[node])
                if previous in local_nodes:
                    body.join(source, on=equality, join_type="INNER", copy=False)
                else:
                    if not correlations:
                        body.from_(source, copy=False)
                    else:
                        body.join(source, join_type="CROSS", copy=False)
                    correlations.append(equality)
            body.where(*correlations, *(self.compile_predicate(item, names) for item in items), copy=False)
            exists = exp.Exists(this=body)
            where.append(exp.not_(exists) if mode == "not_exists" else exists)
        return where

    def compile(self) -> GeneratedQuery:
        output = self.compile_outputs()
        where = self.compile_existence_predicates()
        query = exp.select(*output.expressions).from_(self.relation(self.validated.root, "t0"))
        join_warnings = self.compile_joins(query)
        if where:
            query.where(*where, copy=False)
        if self.named_measure and self.named_measure.calculations:
            query = calculation_query(query, self.named_measure, self.model.dialect, self.plan.aliases[self.validated.root])
        elif output.aggregated and output.grouping:
            query.group_by(*output.grouping, copy=False)
        if self.bounded:
            query.limit(exp.Literal.number(self.validated.limit), copy=False)
        warnings = [*output.warnings, *join_warnings]
        if any(item["table"] != self.validated.root for item in self.validated.row_filters):
            warnings.append("Filters apply to joined results; a filter on a related table may remove unmatched root rows.")
        if self.bounded:
            warnings.append(f"Preview is limited to {self.validated.limit} rows; row order is not guaranteed.")
        fields = self.validated.fields
        if output.aggregated:
            groups = [f"{f['table']}.{f['column']}" for f in fields if f.get("aggregate", "none") == "none"]
            grain = "Grouped by " + ", ".join(groups) if output.grouping else "One summary row"
        elif query.args.get("joins"):
            grain = "Joined detail rows" + (" (related records can repeat root rows)" if join_warnings else "")
        else:
            grain = f"Detail rows from {self.model.nodes[self.validated.root]['label']}"
        used_nodes = self.plan.participating | self.plan.outer
        used_relationships = [
            link[1] for node, link in self.plan.parents.items()
            if node != self.validated.root and node in used_nodes
        ]
        required_nodes = [node for node in self.plan.parents if node in self.plan.participating]
        active_scopes = list(self.plan.active_scopes)
        parameter_values = dict(self.plan.parameter_values)
        for plan in self.aggregate_plans:
            used_relationships.extend(plan["usedRelationships"])
            required_nodes.extend(plan["requiredNodes"])
            active_scopes.extend(plan["activeScopes"])
            parameter_values.update(plan["parameterValues"])
        metadata = {}
        if self.named_measure:
            metadata["measure"] = measure_metadata(self.named_measure, self.validated.selected_scopes, self.effective_scopes, len(fields) - 1)
        return GeneratedQuery(query, self.model.dialect, self.parameters, {
            **metadata,
            "outerNodes": [node for node in self.plan.parents if node in self.plan.outer],
            "usedRelationships": list(dict.fromkeys(used_relationships)),
            "requiredNodes": list(dict.fromkeys(required_nodes)),
            "activeScopes": list(dict.fromkeys(active_scopes)),
            "parameterValues": parameter_values,
            "warnings": warnings, "grain": grain, "repetitionDiagnostics": output.repetition_diagnostics,
        }, scalar=output.aggregated and not output.grouping and len(fields) == 1,
            named_measure=self.named_measure, effective_scopes=frozenset(self.effective_scopes),
            scope_inputs=frozenset(self.scope_inputs))
