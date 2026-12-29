"""Report-specific constraints on a single saved Schemoo base measure."""

from schemii.common.api.errors import ApiProblem
from schemii.schemoo.models import ScopeSelection, SelectedField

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


def base_field(planner, pin, *, numeric=False):
    """Exclude calculations, even when Explore gains additional measure kinds.

    The planner still owns pin resolution, exposure, fact grain and filters.
    Only the server uses this field for ordering and contributor projection.
    """
    for measure in planner.rules.get("measures", ()):
        if measure["id"] == pin.id and measure["visibility"] == "visible":
            source = measure["input"]
            if (
                numeric
                and measure["aggregate"] in {"min", "max"}
                and source["family"] not in {"integer", "numeric", "float"}
            ):
                raise ApiProblem(
                    422, "invalid_dashboard", "Charts require numeric measures."
                )
            return SelectedField(
                table=source["table"],
                column=source["column"],
                aggregate=measure["aggregate"],
            )
    raise ApiProblem(422, "measure_unavailable", "Choose a visible base measure.")


def measure_fields(planner, tile):
    if not tile.measure:
        return tile.measures
    return [
        base_field(planner, tile.measure, numeric=tile.kind in {"bar", "line", "donut"})
    ]


def validation_selections(scopes, dashboard, tile):
    """Compile every selected rule at save time, leaving prompts unanswered.

    These typed operands exist only in the validation copy. The planner still
    checks bindings, supplied values, defaults, paths, and join cardinality.
    The resulting plan must never be executed, returned or saved.
    """
    result = {**dashboard.selections, **tile.selections}
    for scope in scopes:
        if (
            scope.requirement == "optional"
            and scope.id not in dashboard.optional_filters
        ):
            # A measure can activate this rule, but the viewer has no control
            # for it. In that case the model must provide a usable default.
            continue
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
