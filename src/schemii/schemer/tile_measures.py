"""Report-specific constraints on saved Schemoo measures and their contributors."""

from dataclasses import dataclass

from schemii.common.api.errors import ApiProblem
from schemii.schemoo.calculation_queries import calculation_operands
from schemii.schemoo.calculations import ResolvedMeasure
from schemii.schemoo.models import ScopeSelection, SelectedField
from .time_analysis import source_type

_PROMPT_OPERANDS: dict[str, str | int | bool] = {
    "integer": 0,
    "number": 0,
    "boolean": False,
    "uuid": "00000000-0000-0000-0000-000000000000",
    # Text and source values can also bind to date-range predicates.
    "date": "2000-01-01",
    "text": "2000-01-01",
    "source": "2000-01-01",
}


def _field(measure: dict) -> SelectedField:
    source = measure["input"]
    return SelectedField(
        table=source["table"], column=source["column"], aggregate=measure["aggregate"]
    )


def measure_fields(plan, tile, catalog, definition):
    """Check the output type and return only approved inputs for the drill budget."""
    named = plan.named_measure
    fields = [_field(measure) for measure in named.components] if named else tile.measures
    if named and named.calculations:
        return fields  # Calculations always produce a number or NULL.
    if tile.comparison or (named and tile.kind in {"bar", "line", "donut"}):
        field = fields[0]
        if (field.aggregate not in {"count", "count_distinct"}
                and source_type(catalog, definition, field.table, field.column)[0] != "numeric"):
            message = "KPI comparisons require a numeric measure." if tile.comparison else "Charts require numeric measures."
            raise ApiProblem(422, "invalid_dashboard", message)
    return fields


@dataclass(frozen=True)
class DrillComponent:
    field: SelectedField
    label: str
    role: str
    total: bool

    def describe(self, index: int) -> dict:
        return {
            "componentIndex": index,
            "label": self.label,
            "role": self.role,
            "grain": "total" if self.total else "group",
        }


def drill_components(
    named: ResolvedMeasure | None, *, grouped: bool
) -> list[DrillComponent]:
    """Follow the approved dependency graph, preserving each operand's role."""
    if not named or not named.calculations:
        return []
    steps = {step["id"]: step for step in named.calculations}
    leaves = {measure["id"]: measure for measure in named.components}
    choices = []

    def visit(key: str, total: bool, path: tuple[str, ...]) -> None:
        if key in leaves:
            measure = leaves[key]
            label = "".join(c if c.isprintable() else " " for c in measure["label"])
            choices.append(
                DrillComponent(
                    _field(measure),
                    label.strip() or "Measure",
                    " / ".join(path),
                    total or not grouped,
                )
            )
            return
        left, right = calculation_operands(steps[key], total, grouped=grouped)
        if left == right:
            # A reused quotient can feed both sides at every level.
            visit(*left, (*path, "Numerator and denominator"))
        else:
            visit(*left, (*path, "Numerator"))
            visit(*right, (*path, "Denominator"))

    visit(named.definition["id"], False, ())
    return choices


def validation_selections(prompts, dashboard, tile):
    """Only defer inputs the viewer can supply through dashboard controls.

    These typed operands exist only in the validation copy. The planner still
    checks bindings, supplied values, defaults, paths, and join cardinality.
    The resulting plan must never be executed, returned or saved.
    """
    result = {**dashboard.selections, **tile.selections}
    for scope in prompts:
        selected = result.get(scope.id) or ScopeSelection()
        option = next(
            (
                item
                for item in scope.alternatives
                if selected.alternativeId in (None, item.id)
            ),
            None,
        )
        if not option:
            continue  # The planner rejects missing or unknown alternatives.
        values = selected.values.copy()
        for parameter in option.inputs:
            if values.get(parameter.id) not in (None, "", []):
                continue
            if parameter.defaultValue not in (None, "", []):
                continue
            operators = {
                c.operator for c in option.conditions if c.parameterId == parameter.id
            }
            if not operators:
                continue  # Unbound inputs have no viewer prompt.
            value = _PROMPT_OPERANDS[parameter.type]
            multiple = operators & {"in", "not_in"}
            values[parameter.id] = [value] if multiple else value
        if values != selected.values:
            result[scope.id] = selected.model_copy(update={"values": values})
    return result
