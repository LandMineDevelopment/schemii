"""Read-only binding checks shared by saved previews and report authors."""

from datetime import datetime, timezone
from typing import Literal

from pydantic import Field

from schemii.common.api.errors import ApiProblem

from .calculations import MeasureGraph
from .catalog import ModelCatalog
from .measures import preserve_omitted_measures, validate_measures
from .models import (
    Contract,
    ModelDefinition,
    SavedPreview,
    SchemooModel,
    ScopeSelection,
)
from .prototype import resolve_parameter
from .query import predicate
from .service import (
    QueryPlanner,
    document,
    validate_draft_connections,
    with_source_contract,
)

MAX_ISSUES = 64
Kind = Literal["repair", "rename", "repin", "review"]


class ImpactIssue(Contract):
    """A JSON Pointer into the owned document. Never copy a planner diagnostic."""

    code: str
    kind: Kind
    path: str = Field(max_length=900)
    message: str


class PreviewImpact(Contract):
    id: str
    name: str
    revision: int
    issues: list[ImpactIssue] = Field(max_length=MAX_ISSUES + 1)


def pointer(key: str) -> str:
    return key.replace("~", "~0").replace("/", "~1")


class ImpactAnalysis:
    """One readable projection and planner for every dependent document."""

    def __init__(
        self, model: SchemooModel, catalog: ModelCatalog, draft: ModelDefinition | None
    ):
        self.revision = model.revision + int(draft is not None)
        self.today = datetime.now(timezone.utc).date().isoformat()
        original = model.definition
        definition = original
        self.blocked = False
        if draft is not None:
            definition = preserve_omitted_measures(draft, original)
            try:
                validate_draft_connections(catalog, definition)
                definition = with_source_contract(catalog, definition, original)
            except ApiProblem as error:
                if error.status_code != 422:
                    raise
                # An incomplete proposal can still identify removed bindings.
                # Its submitted contract is never proof for a named selection.
                definition = definition.model_copy(update={"sourceContract": None})
                self.blocked = True
        self.definition = definition
        self.nodes = {item.id: item for item in definition.nodes}
        self.previous_nodes = {item.id: item for item in original.nodes}
        self.scopes = {item.id: item for item in definition.scopes}
        self.previous_scopes = {item.id: item for item in original.scopes}
        self.previous_measures = {item.id: item for item in original.named_measures}
        self.planner = QueryPlanner(
            catalog, definition, model.catalog_fingerprint, model_revision=self.revision
        )
        self.measures: MeasureGraph | None = None
        self.graph = None
        try:
            self.measures = MeasureGraph(self.planner.rules)
            self.blocked |= any(
                item["severity"] == "breaking" for item in self.planner.issues
            )
            self.graph = self.planner.preview
        except ValueError:
            self.blocked = True

    def preview(self, item: SavedPreview) -> PreviewImpact:
        review = BindingReview(self)
        explore = item.explore
        query = review.query(explore, {"fields": explore.fields}, prefix="/explore")
        for key, selection in explore.selections.items():
            review.selection(key, selection, "/explore/selections")
        review.required_changes("/explore/selections", explore.selections)
        if review.can_plan:
            try:
                plan = self.planner.plan(query)
                for key in plan.metadata["activeScopes"]:
                    scope = self.scopes[key]
                    if key not in explore.selections and (
                        scope.kind == "conditional" or scope.requirement == "optional"
                    ):
                        review.scope_change(key, "/explore/selections/" + pointer(key))
            except ApiProblem as error:
                review.plan_error(error, "/explore")
        review.confirm_pin(explore.measure, "/explore/measure")
        return PreviewImpact(
            id=item.id, name=item.name, revision=item.revision, issues=review.issues
        )


class BindingReview:
    """Collect each invalid reference before the compiler's first-error check."""

    def __init__(self, analysis: ImpactAnalysis):
        self.analysis = analysis
        self.issues: list[ImpactIssue] = []
        self.can_plan = not analysis.blocked

    def add(self, code: str, path: str, message: str, kind: Kind = "repair"):
        if kind == "repair":
            self.can_plan = False
        if len(self.issues) > MAX_ISSUES:
            return
        if len(self.issues) == MAX_ISSUES:
            self.issues.append(
                ImpactIssue(
                    code="more_issues",
                    kind="review",
                    path="",
                    message="More bindings need review. Check again after repairs.",
                )
            )
            return
        # Legacy selection dictionary keys were bounded only by document size.
        if len(path) > 900:
            path = path.split("/selections/")[0] + "/selections"
        self.issues.append(
            ImpactIssue(code=code, path=path, kind=kind, message=message)
        )

    def selection(
        self, key: str, selection: ScopeSelection, parent: str = "/selections"
    ):
        path = f"{parent}/{pointer(key)}"
        scope = self.analysis.scopes.get(key)
        if scope is None:
            self.add(
                "scope_removed",
                path,
                "Remove this selection or choose an available filter.",
            )
            return
        option = next(
            (a for a in scope.alternatives if selection.alternativeId in (None, a.id)),
            None,
        )
        if not option:
            self.add(
                "alternative_removed",
                path + "/alternativeId",
                "Choose an available filter alternative.",
            )
            return
        self.scope_change(key, path)
        inputs = {p.id: p for p in option.inputs}
        available = {p.id for alt in scope.alternatives for p in alt.inputs}
        for name in selection.values:
            if name not in available:
                self.add(
                    "input_removed",
                    f"{path}/values/{pointer(name)}",
                    "Clear the obsolete filter input.",
                )
        if scope.requirement == "optional" and not selection.active:
            return
        conditions = [document(c) for c in option.conditions]
        for name, parameter in inputs.items():
            try:
                value = resolve_parameter(
                    document(parameter),
                    conditions,
                    selection.values,
                    self.analysis.today,
                )
                if value is None and selection.values.get(name) not in (None, "", []):
                    raise ValueError
            except ValueError:
                self.add(
                    "invalid_input",
                    f"{path}/values/{pointer(name)}",
                    "Enter a valid value for this filter.",
                )

    def required_changes(self, parent: str, selected):
        for key, scope in (
            self.analysis.previous_scopes | self.analysis.scopes
        ).items():
            before = self.analysis.previous_scopes.get(key)
            if key not in selected and any(
                s and s.kind == "required" and s.requirement == "required"
                for s in (before, scope)
            ):
                self.scope_change(key, f"{parent}/{pointer(key)}")

    def scope_change(self, key: str, path: str):
        before, after = (
            self.analysis.previous_scopes.get(key),
            self.analysis.scopes.get(key),
        )
        if before == after:
            return
        if (
            before
            and after
            and before.model_copy(update={"label": after.label}) == after
        ):
            self.add(
                "label_changed",
                path,
                "The filter label changed. Its ID is unchanged.",
                "rename",
            )
        else:
            self.add(
                "scope_changed",
                path,
                "Review the changed model filter and its inputs.",
                "review",
            )

    def _field(self, key, column, path, parents):
        analysis = self.analysis
        node = analysis.nodes.get(key)
        if node is None:
            self.add(
                "field_removed", path, "Choose a field on a source still in the model."
            )
            return
        planner = analysis.planner
        if planner.allowed is not None and (key, column) not in planner.allowed:
            self.add(
                "field_not_exposed",
                path,
                "Expose this field in the model or choose a different field.",
            )
            return
        if node.derivation:
            columns = {
                *node.derivation.groupBy,
                *(output.id for output in node.derivation.outputs),
            }
        else:
            columns = planner.catalog.columns.get(node.table, {})
        if column not in columns:
            self.add(
                "source_unavailable",
                path,
                "This field is unavailable. Check the source and read access.",
            )
            return
        if parents is not None and key not in parents:
            self.add(
                "field_disconnected",
                path,
                "Connect this field to the starting source or replace it.",
            )
            return
        before = analysis.previous_nodes.get(key)
        if before is None:
            return
        if before.table != node.table or bool(before.derivation) != bool(
            node.derivation
        ):
            self.add(
                "source_changed",
                path,
                "The source behind this field changed. Check its meaning.",
                "review",
            )
            return
        renamed = before.label != node.label
        if before.derivation and node.derivation:
            old = next((o for o in before.derivation.outputs if o.id == column), None)
            new = next((o for o in node.derivation.outputs if o.id == column), None)
            if old and new and old.model_copy(update={"label": new.label}) != new:
                self.add(
                    "source_changed",
                    path,
                    "The calculation behind this field changed.",
                    "review",
                )
                return
            renamed |= bool(old and new and old.label != new.label)
        if renamed:
            self.add(
                "label_changed",
                path,
                "The label changed. The field binding is unchanged.",
                "rename",
            )

    def _measure(self, pin, fields, prefix):
        analysis = self.analysis
        path = prefix + "/measure"
        try:
            if analysis.measures is None:
                raise ValueError
            selected = analysis.measures.resolve(pin.id)
        except ValueError:
            self.add(
                "measure_unavailable",
                path,
                "Select an available measure or calculation.",
            )
            return None
        allowed = {(f["table"], f["column"]) for f in selected.dimensions}
        name = "fields" if "fields" in fields else "dimensions"
        for index, field in enumerate(fields[name]):
            if field.aggregate != "none" or (field.table, field.column) not in allowed:
                self.add(
                    "invalid_measure_dimension",
                    f"{prefix}/{name}/{index}",
                    "Choose a grouping field supported by this measure.",
                )
        if analysis.blocked:
            # A missing proof column can disable a pin without being one of the
            # selected fields. Do not identify the protected input or key.
            for component in selected.components:
                source = component["input"]
                node = analysis.nodes.get(source["table"])
                columns = (
                    analysis.planner.catalog.columns.get(node.table, {}) if node else {}
                )
                if not {source["column"], *component["factKey"]}.issubset(columns):
                    self.add(
                        "source_unavailable",
                        path,
                        "Check the measure and its source access.",
                    )
                    break
            else:
                # A proposal can invalidate one measure's scope or grain without
                # invalidating other pins. Reuse the graph when it is still sound.
                if analysis.graph is not None:
                    rules = {
                        **analysis.planner.rules,
                        "measures": selected.components,
                        "calculations": [],
                    }
                    try:
                        validate_measures(
                            analysis.planner.catalog,
                            rules,
                            preview=analysis.graph,
                            today=analysis.today,
                        )
                    except ValueError:
                        self.add(
                            "measure_unavailable",
                            path,
                            "Review the measure's inputs, filters and grain.",
                        )
        previous = analysis.previous_measures.get(pin.id)
        if previous and previous.visibility == "visible":
            if document(previous) != {**selected.definition, "label": previous.label}:
                self.add(
                    "measure_changed",
                    path,
                    "Review the changed measure definition.",
                    "review",
                )
            elif previous.label != selected.definition["label"]:
                self.add("label_changed", path, "The measure label changed.", "rename")
        return selected.fact["input"]["table"]

    def query(self, explore, fields, *, prefix=""):
        """Plan only a private copy at the proposed revision, never retarget by label."""
        analysis = self.analysis
        planner = analysis.planner
        root = explore.root or analysis.definition.root
        pin = explore.measure
        if pin:
            root = self._measure(pin, fields, prefix)
            explore = explore.model_copy(
                update={
                    "measure": pin.model_copy(
                        update={"modelRevision": analysis.revision}
                    )
                }
            )
        parents = None
        if analysis.blocked:
            self.add(
                "model_unavailable",
                prefix,
                "Review the model definition and source access before checking again.",
                "review",
            )
        elif root is not None:
            if root not in analysis.nodes or analysis.nodes[root].derivation:
                self.add(
                    "invalid_root",
                    prefix + "/root" if prefix else "",
                    "Choose a valid starting source.",
                )
            else:
                parents = planner.preview.paths_from(root)
        for collection, items in fields.items():
            for index, field in enumerate(items):
                self._field(
                    field.table, field.column, f"{prefix}/{collection}/{index}", parents
                )
        for i, group in enumerate(explore.reportFilters):
            path = f"{prefix}/reportFilters/{i}"
            if not group.conditions:
                self.add(
                    "invalid_filter", path, "Choose at least one filter condition."
                )
            for j, condition in enumerate(group.conditions):
                at = f"{path}/conditions/{j}"
                before = len(self.issues)
                self._field(condition.table, condition.column, at + "/column", parents)
                if condition.compareColumn:
                    self._field(
                        condition.table,
                        condition.compareColumn,
                        at + "/compareColumn",
                        parents,
                    )
                if not analysis.blocked and len(self.issues) == before:
                    try:
                        item = document(condition)
                        planner.preview.model.validate(item)
                        predicate(item, None, [], planner.catalog.dialect)
                    except ValueError:
                        self.add(
                            "invalid_filter",
                            at,
                            "Check this filter's operator, columns and value.",
                        )
        return explore

    def confirm_pin(self, pin, path):
        if pin and pin.modelRevision != self.analysis.revision and self.can_plan:
            self.add(
                "measure_revision",
                path + "/modelRevision",
                "Confirm this measure at the new model revision.",
                "repin",
            )

    def plan_error(self, error: ApiProblem, prefix=""):
        if error.status_code != 422:
            raise error
        if scope := error.details.get("scopeId"):
            path = f"{prefix}/selections/{pointer(scope)}"
            if parameter := error.details.get("parameterId"):
                path += "/values/" + pointer(parameter)
            self.add("required_input", path, "Check the required filter input.")
        elif error.code == "invalid_measure_root":
            self.add(
                "invalid_root", prefix + "/root", "Use the measure's starting source."
            )
        elif error.code in {
            "measure_unavailable",
            "model_source_drift",
            "field_not_exposed",
        }:
            self.add(
                "source_unavailable",
                prefix + "/measure",
                "Check the measure and its source access.",
            )
        else:
            self.add(
                "invalid_query",
                prefix,
                "Review the selected fields, filters and relationships.",
            )
