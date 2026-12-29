"""Saved semantic rules are authoritative; exploration supplies only query inputs."""

from contextlib import contextmanager
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime, timezone
from functools import cached_property

from schemii.common.api.errors import ApiProblem
from schemii.common.connections.models import is_file_id
from schemii.common.connections.operations import TargetBinding, TargetChangedError, TargetOperation, TargetPermissions
from schemii.common.connections.service import LockedConnection, ProductConnectionAccess
from pydantic import ValidationError
from sqlglot import exp
from .query import GeneratedQuery, QueryPlan, bind, contains
from .catalog import source_issues
from .measure_queries import resolve_measure
from .measures import preserve_omitted_measures, validate_measures
from .source_contract import model_contract
from .models import ModelDefinition, ModelNode, ModelUpdate, ExploreState, SelectedField, SourceContract
from .store import ModelConflictError
from .prototype import PreparedPreview, validate_connections, validate_definition
from .domain import domain_table, parameter_domains


def document(value):
    return value.model_dump(mode="json", by_alias=True, exclude_none=True)


class AssistantModelAccess:
    """One approved action, including catalog reads, Console callbacks and writes."""

    product = "schemoo"
    assistant = True

    def __init__(self, connections, binding: TargetBinding, operations, *, check_sources=None, source_entries=None):
        self._connections = connections
        self._access = connections.for_product(self.product)
        self.binding = binding
        self.check_sources = check_sources
        self.source_entries = source_entries
        self._required = (TargetOperation.AI_READ, *operations)

    @property
    def requires_account(self):
        return self._access.requires_account

    def get(self, actor, connection_id):
        profile = self._access.get(actor, connection_id)
        self.binding.reference.require_current(self._access.saved_binding(actor, profile))
        self._access.check_operation(actor, connection_id, TargetOperation.AI_READ,
                                     also=self._required, expected=self.binding)
        return profile

    def check_operation(self, actor, connection_id, operation, **options):
        return self.check_permissions(actor, connection_id, operation, **options)[0]

    def check_permissions(self, actor, connection_id, operation, *, expected=None, also=(),
                          expected_permissions=None):
        if expected is not None:
            expected.require_current(self.binding)
        evidence = self._access.check_permissions(
            actor, connection_id, operation, also=(*self._required, *also),
            expected=self.binding, expected_permissions=expected_permissions,
        )
        if self.check_sources is not None:
            self.check_sources()
        return evidence

    @contextmanager
    def use_operation(self, actor, connection_id, operation, *, expected=None, check_access=None,
                      deadline=None, cancel=None, also=(), expected_permissions=None):
        if expected is not None:
            expected.require_current(self.binding)

        def check():
            if self.check_sources is not None:
                self.check_sources()
            if check_access is not None:
                check_access()

        with self._access.use_operation(
            actor, connection_id, operation, expected=self.binding, also=(*self._required, *also),
            check_access=check, deadline=deadline, cancel=cancel, expected_permissions=expected_permissions,
        ) as target:
            yield target

    def check_write(self, actor, model, locked: LockedConnection | None = None):
        if locked is None:
            profile = self.get(actor, model.connection_id)
        else:
            self._access.check_operation(actor, model.connection_id, TargetOperation.AI_READ,
                                         also=self._required, expected=self.binding, locked=locked)
            profile = locked.profile
        if (model.database != profile.database or
                (getattr(model, "connection_owner_id", profile.owner_id) or actor) != profile.owner_id):
            raise TargetChangedError()
        if self.check_sources is not None:
            self.check_sources(cursor=locked.cursor if locked is not None else None)


def assistant_access(services) -> AssistantModelAccess | None:
    access = services.connections
    return access if isinstance(access, AssistantModelAccess) else None


def model_access(services) -> ProductConnectionAccess | AssistantModelAccess:
    """Schemoo model authoring must not run with a report or console grant."""
    access = services.connections
    if access.product != "schemoo":
        raise ApiProblem(403, "model_source_forbidden", "This connection cannot be used to author a model.")
    return access


@dataclass(frozen=True)
class _ModelWrite:
    """Recheck the inspected binding and grant under the repository's write lock."""

    access: ProductConnectionAccess
    binding: TargetBinding
    permissions: TargetPermissions
    model_revision: int | None

    def check_write(self, actor, model, locked: LockedConnection | None = None):
        if self.model_revision is not None and model.revision != self.model_revision:
            raise ModelConflictError(model.revision)
        identity = self.binding.identity
        if ((model.connection_owner_id or actor) != identity.owner_id
                or (is_file_id(model.connection_id) and identity.resource.parts != (model.database,))):
            raise TargetChangedError()
        self.access.check_operation(
            actor, model.connection_id, TargetOperation.MODEL_READ,
            expected=self.binding, expected_permissions=self.permissions, locked=locked,
        )


def model_write_access(services, owner, model, *, measured=False):
    if not measured and not is_file_id(model.connection_id):
        return assistant_access(services)
    access = model_access(services)
    if isinstance(access, AssistantModelAccess):
        return access
    binding, permissions = access.check_permissions(owner, model.connection_id, TargetOperation.MODEL_READ)
    return _ModelWrite(access, binding, permissions, model.revision if measured else None)


def _source_profile(services, owner, model):
    profile = services.connections.get(owner, model.connection_id)
    if (getattr(profile, "owner_id", None) or owner) != (model.connection_owner_id or owner):
        raise ApiProblem(409, "model_source_changed", "The model's database identity changed. Reload its source.")
    if is_file_id(model.connection_id):
        _check_database(model, profile.database)
    return profile


def load_model_with_profile(services, owner, model_id, expected_revision=None):
    model = services.models.get(owner, model_id)
    profile = _source_profile(services, owner, model)
    if expected_revision is not None and model.revision != expected_revision:
        raise ModelConflictError(model.revision)
    return model, profile


def load_model(services, owner, model_id, expected_revision=None):
    return load_model_with_profile(services, owner, model_id, expected_revision)[0]


def _check_database(model, database):
    if database != model.database:
        raise ApiProblem(409, "model_source_changed", "The model's connection now targets a different database.")


def model_catalog(services, owner, model, *, fresh=False, expected=None, require_readable=False):
    options = {}
    if services.connections.product == "schemoo":
        binding = model_access(services).check_operation(
            owner, model.connection_id, TargetOperation.MODEL_READ, expected=expected)
        if binding.identity.owner_id != (model.connection_owner_id or owner):
            raise ApiProblem(409, "model_source_changed", "The model's database identity changed. Reload its source.")
        options = {"expected": binding, "require_readable": require_readable}
    elif require_readable:
        options["require_readable"] = True
    catalog = services.model_catalogs.get(
        services, owner, model.connection_id, model.namespace, fresh=fresh, **options)
    _check_database(model, catalog.document["database"])
    return catalog


def with_source_contract(catalog, definition, previous=None):
    """Save the dependencies of the draft, including hidden inputs, without running it."""
    if definition.root and not any(n.id == definition.root and not n.derivation for n in definition.nodes):
        raise ApiProblem(422, "invalid_model_source", "Choose an available physical starting object.")
    try:
        # Defaults complete draft rules, but omitted evidence cannot approve
        # a dropped key or a column that became nullable.
        rules = definition.model_dump(mode="json", by_alias=True, exclude_none=True, exclude={"sourceContract"})
        if definition.sourceContract:
            rules["sourceContract"] = definition.sourceContract.model_dump(
                mode="json", by_alias=True, exclude_unset=True, exclude_none=True)
        validate_measures(catalog, rules)
        contract = model_contract(catalog.document, rules, document(previous) if previous else {})
    except ValidationError as error:
        raise ApiProblem(422, "model_source_limit",
                         "The selection and its required keys and lookups exceed the model limits. "
                         "Choose fewer tables or fields.") from error
    except ValueError as error:
        message = "Review unavailable sources in the model editor." if catalog.assistant else str(error)
        raise ApiProblem(422, "invalid_model_source", message) from error
    saved = definition.model_copy(update={"sourceContract": contract})
    for key in ("measures", "calculations"):
        if not getattr(saved, key):
            saved.model_fields_set.discard(key)
    return saved


def validate_draft_connections(catalog, definition):
    if not any(edge.kind == "logical" for edge in definition.edges) and not any(n.derivation for n in definition.nodes):
        return
    try:
        graph = definition.model_dump(mode="json", by_alias=True, exclude_none=True, include={"nodes", "edges"})
        validate_connections(catalog, graph)
    except ValueError as error:
        raise ApiProblem(422, "invalid_model_connection", str(error)) from error


def validate_model_definition(catalog, definition):
    try:
        rules = definition.model_dump(mode="json", by_alias=True, exclude_none=True, exclude={"sourceContract"})
        return validate_definition(catalog, rules)
    except ValueError as error:
        raise ApiProblem(422, "invalid_model_definition", str(error), details=getattr(error, "details", {})) from error


def replace_model_definition(services, owner, model_id, body: ModelUpdate):
    """Bind one full replacement to its source and the caller's original revision."""
    assistant = assistant_access(services)
    current, profile = load_model_with_profile(services, owner, model_id, body.expected_revision)
    _check_database(current, profile.database)
    if assistant and body.definition.model_fields_set & {"measures", "calculations"}:
        raise ApiProblem(422, "invalid_model_definition", "Assistant actions cannot author named measures.")
    definition = preserve_omitted_measures(body.definition, current.definition)
    # Offline assistant reads cannot disclose the original catalog projection.
    # Preserve both the baseline and any field restrictions across a rebuild.
    if assistant and current.definition.exposedFields is not None:
        restricted = current.definition.exposedFields
        if definition.exposedFields is not None and definition.exposedFields != restricted:
            raise ApiProblem(422, "invalid_model_definition",
                             "Use a targeted model patch to change field restrictions.")
        definition = definition.model_copy(update={"exposedFields": restricted})
    measured = bool(definition.named_measures)
    approval = model_write_access(services, owner, current, measured=measured)
    catalog = services.model_catalogs.get(
        services, owner, current.connection_id, current.namespace, fresh=True, expected_profile=profile,
        expected=approval.binding if approval else None, require_readable=measured)
    _check_database(current, catalog.document["database"])
    if assistant:
        validate_model_definition(catalog, definition)
        # Assistant edits cannot acknowledge any change to the author's evidence.
        definition = definition.model_copy(update={"sourceContract": None})
    else:
        validate_draft_connections(catalog, definition)
    definition = with_source_contract(catalog, definition, current.definition)
    # Recheck the profile after target I/O. The repository still compares the
    # original model revision under its lock.
    latest = _source_profile(services, owner, current)
    _check_database(current, latest.database)
    if latest.revision != catalog.document["connectionRevision"]:
        raise ApiProblem(409, "model_source_changed", "The database connection changed. Reload its source.")
    return services.models.update(owner, model_id, ModelUpdate(
        expected_revision=body.expected_revision, name=body.name, definition=definition,
        catalog_fingerprint=catalog.document["fingerprint"]),
        approval=approval)


def patch_model_definition(services, owner, model_id, body):
    """Merge typed edits once, validate them, then save with the original CAS revision.

    The repository performs the final revision check atomically. Layout, explore,
    schema baseline and untouched authored records are never sent back by callers.
    """
    current = load_model(services, owner, model_id, body.expected_revision)
    definition = document(current.definition)
    for label in ("nodes", "edges", "scopes"):
        changes = getattr(body, label)
        items = {item["id"]: item for item in definition[label]}
        unknown = set(changes.remove) - items.keys()
        if unknown:
            raise ApiProblem(422, "unknown_model_patch_id", f"Cannot remove unknown {label}: {', '.join(sorted(unknown))}.")
        for key in changes.remove:
            del items[key]
        items.update((item.id, document(item)) for item in changes.upsert)
        definition[label] = list(items.values())
    if body.root is not None:
        definition["root"] = body.root
    measured = bool(current.definition.named_measures)
    approval = model_write_access(services, owner, current, measured=measured)
    catalog = model_catalog(services, owner, current, fresh=True, require_readable=measured,
                            expected=approval.binding if approval else None)
    exposed = definition.get("exposedFields")
    if exposed is None and body.hide:
        # Unrestricted exposure becomes an explicit list only when something is
        # hidden. Merely exposing an already available field stays unrestricted.
        tables = {table["name"]: table["columns"] for table in catalog.document["tables"]}
        exposed = [{"table": node["id"], "column": column}
                   for node in definition["nodes"]
                   for column in ([output["id"] for output in node["derivation"]["outputs"]]
                                  if node.get("derivation") else [c["name"] for c in tables.get(node["table"], [])])]
    if exposed is not None:
        hidden = {(field.table, field.column) for field in body.hide}
        selected = {(field["table"], field["column"]): field for field in exposed}
        selected.update(((field.table, field.column), {"table": field.table, "column": field.column}) for field in body.expose)
        definition["exposedFields"] = [field for key, field in selected.items() if key not in hidden]
    try:
        definition = ModelDefinition.model_validate(definition)
    except ValidationError as error:
        raise ApiProblem(422, "invalid_model_definition", "The combined model exceeds its bounds or contains invalid records.") from error
    # Even unrestricted models must reject invented fields in explicit expose
    # requests rather than acknowledging a no-op as a successful edit.
    validation = definition.model_copy(update={"exposedFields": [*(definition.exposedFields or []), *body.expose]})
    validate_model_definition(catalog, validation)
    definition = with_source_contract(catalog, definition, current.definition)
    return services.models.update(owner, model_id, ModelUpdate(
        expected_revision=body.expected_revision, name=body.name if body.name is not None else current.name,
        definition=definition, catalog_fingerprint=catalog.document["fingerprint"]), approval=approval)


class QueryPlanner:
    """One authorized catalog and definition snapshot for a single request."""

    def __init__(self, catalog, definition, fingerprint="", *, model_revision=None):
        self.catalog = catalog
        self.rules = document(definition)
        self.model_revision = model_revision
        self.fingerprint = fingerprint
        exposed = self.rules.get("exposedFields")
        self.allowed = None if exposed is None else {(f["table"], f["column"]) for f in exposed}

    @cached_property
    def issues(self):
        issues = source_issues(self.catalog.document, self.rules)
        if (self.catalog.assistant or self.model_revision is not None) and issues:
            # The saved baseline can name columns and keys absent from the
            # readable projection. Preserve blocking validation and warn once.
            blocked = any(issue.get("severity", "breaking") == "breaking" for issue in issues)
            return [{"kind": "source_changed", "severity": "breaking" if blocked else "warning",
                     "message": "The saved schema differs from the readable source. Review it in the model editor."}]
        return issues

    @cached_property
    def preview(self):
        return PreparedPreview(self.catalog, self.rules)

    def _check_exposure(self, query):
        if self.allowed is None:
            return
        requested = query["fields"] + [c for group in query["reportFilters"] for c in group["conditions"]]
        requested += [{"table": condition["table"], "column": condition["compareColumn"]}
                      for group in query["reportFilters"] for condition in group["conditions"]
                      if condition.get("compareColumn") is not None]
        hidden = list(dict.fromkeys((f["table"], f["column"]) for f in requested
                                    if (f["table"], f["column"]) not in self.allowed))
        if hidden:
            labels = ", ".join(f"{table}.{column}" for table, column in hidden)
            raise ApiProblem(422, "field_not_exposed",
                             f"These preview fields or report filters are not exposed by this model: {labels}. "
                             "Expose them in the model or remove them from the preview.",
                             details={"fields": [{"table": table, "column": column} for table, column in hidden]})

    def plan(self, explore, *, bounded=True, participation_fields=None, scope_outer_nodes=None) -> GeneratedQuery:
        query = document(explore)
        named = resolve_measure(self.catalog, self.rules, self.model_revision, query) if query.get("measure") else None
        if not query.get("root"):
            query["root"] = self.rules.get("root", "")
        # Keep the original error precedence. Hidden fields must fail before
        # disclosing drift or graph diagnostics, even on later tiles.
        self._check_exposure(query)
        if any(issue.get("severity", "breaking") == "breaking" for issue in self.issues):
            raise ApiProblem(422, "model_source_drift", "Source references need repair. Your saved model has not been replaced.",
                             details={"issues": deepcopy(self.issues)})
        diagnostics = {}
        try:
            preview = self.preview
            today = datetime.now(timezone.utc).date().isoformat() if named else None
            if named:
                inputs = {**self.rules, "measures": named.components, "calculations": []}
                validate_measures(self.catalog, inputs, preview=preview, today=today)
            diagnostics = {"cycleEdges": list(preview.cycle_edges)}
            result = preview.compile({**self.rules, **query}, bounded=bounded, named_measure=named, today=today,
                                     participation_fields=participation_fields,
                                     scope_outer_nodes=scope_outer_nodes)
        except ValueError as error:
            raise ApiProblem(422, "invalid_model_query", str(error),
                             details={**diagnostics, **getattr(error, "details", {})}) from error
        if (self.fingerprint and self.fingerprint != self.catalog.document["fingerprint"]
                and (self.rules.get("sourceContract") or {}).get("scope") != "model"):
            result.metadata["warnings"].append("The source schema changed since this model was saved. Referenced objects were revalidated; the model was not replaced.")
        result.metadata["warnings"].extend(issue["message"] for issue in self.issues)
        result.metadata.update(diagnostics, sourceIssues=deepcopy(self.issues),
                               catalogFingerprint=self.catalog.document["fingerprint"])
        return result


def plan_query(catalog, definition, explore, fingerprint="", *, _bounded=True) -> QueryPlan:
    return QueryPlanner(catalog, definition, fingerprint).plan(explore, bounded=_bounded).render()


def plan_explore(services, owner, model, explore, *, draft=None, expected=None) -> QueryPlan:
    """Only an owned saved snapshot can supply revision evidence to the planner."""
    named = explore.measure is not None
    if named and draft is not None and preserve_omitted_measures(draft, model.definition) != model.definition:
        raise ApiProblem(422, "measure_draft", "Save model changes before previewing a named measure.")
    catalog = model_catalog(services, owner, model, fresh=named or expected is not None,
                            expected=expected, require_readable=named)
    if not named:
        return plan_query(catalog, draft or model.definition, explore, model.catalog_fingerprint)
    # Use the authoritative revision again after waiting on target inspection.
    saved = load_model(services, owner, model.id, model.revision)
    planner = QueryPlanner(catalog, saved.definition, saved.catalog_fingerprint, model_revision=saved.revision)
    return planner.plan(explore).render()


def execute_query(services, owner, model, console_id, plan: QueryPlan, tasks, *, expected,
                  explain=None, check_session=None):
    if services.console is None:
        raise ApiProblem(503, "console_unavailable", "Read preview execution is unavailable.")
    receipt = services.console.reserve_read_target(
        owner, connection_id=model.connection_id, database=model.database,
        namespace=model.namespace, console_id=console_id, statements=[plan.statement],
        connection_access=services.connections, operation=TargetOperation.MODEL_READ,
        expected=expected, explain_analyze=explain, check_session=check_session)
    tasks.add_task(services.console.run, owner, receipt.id,
                   connection_access=services.connections, check_session=check_session)
    return {"plan": {**plan.document, "engine": plan.statement.engine}, "execution": document(receipt),
            "executionUrl": f"/api/v1/common/query-executions/{receipt.id}"}


def domain_query(catalog, model, body):
    """Resolve lookup sources from saved author rules, never client-supplied tables."""
    definition = model.definition.model_dump(
        mode="json", by_alias=True, exclude_none=True,
        include={"scopes": True, "nodes": {"__all__": {"id", "table", "derivation"}},
                 "sourceContract": {"parameterDomains", "relationships"}},
    )
    scope = next((s for s in definition["scopes"] if s["id"] == body.scope_id), None)
    alternative = next((a for a in (scope or {}).get("alternatives", []) if a["id"] == body.alternative_id), None)
    parameter = next((p for p in (alternative or {}).get("inputs", []) if p["id"] == body.parameter_id), None)
    if parameter is None:
        raise ApiProblem(422, "unknown_model_parameter", "This parameter is not part of the saved model. Save your model changes first.")
    domain = parameter.get("domain")
    if domain:
        try:
            table = domain_table(domain, definition["nodes"])
        except ValueError as error:
            raise ApiProblem(422, "parameter_unbound", str(error)) from error
        column = domain["column"]
        label = domain.get("labelColumn") or column
    else:
        identity = (body.scope_id, body.alternative_id, body.parameter_id)
        lookup, changed = next(((d, stale) for key, d, stale in parameter_domains(catalog.document, definition, definition)
                                if key == identity), (None, False))
        if not lookup:
            raise ApiProblem(422, "parameter_unbound", "Bind this parameter to a source column before browsing values.")
        if changed:
            raise ApiProblem(422, "model_source_drift", "The parameter lookup changed. Review its source in the model.")
        table, column, label = lookup["table"], lookup["column"], lookup["labelColumn"]
    return domain_values_plan(catalog, table, column, label, body.search, saved=model.definition.sourceContract)


def domain_values_plan(catalog, table, column, label, search="", *, saved=None):
    """Shared bounded lookup compiler for authoring and saved report inputs."""
    if not table or not column:
        raise ApiProblem(422, "parameter_unbound", "Choose a domain value column in the model parameter setup before browsing values.")
    fields = [SelectedField(table=table, column=c) for c in dict.fromkeys([column, label])]
    fields.append(SelectedField(table=table, column=column, aggregate="count"))
    # Saved pickers use the same drift checks as model queries. Only the
    # lookup's own table and projected columns participate in this read.
    contract = None
    if saved:
        source = next((t for t in saved.tables if t.name == table), None)
        if source:
            columns = [c for c in source.columns if c.name in (column, label)]
            lookup = source.model_copy(update={"columns": columns, "uniqueKeys": []})
            contract = SourceContract(scope=saved.scope, tables=[lookup])
    rules = ModelDefinition(root=table, nodes=[ModelNode(id=table, table=table, label=table)],
                            sourceContract=contract)
    plan = QueryPlanner(catalog, rules).plan(ExploreState(root=table, fields=fields))
    if search:
        # Literal substring search matches both stored values and display labels.
        alias = plan.select.args["from_"].this.alias_or_name
        try:
            term = bind(plan.parameters, search)
        except ValueError as error:
            raise ApiProblem(422, "invalid_model_query", "Search terms must contain valid text.") from error
        predicates = [contains(exp.column(name, table=alias, quoted=True), term.copy(), ignore_case=True)
                      for name in dict.fromkeys([label, column])]
        plan.select.where(exp.or_(*predicates), copy=False)
    return plan.render()
