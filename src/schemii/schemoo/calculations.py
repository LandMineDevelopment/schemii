"""Resolve one typed, bounded dependency graph within a model revision."""

from dataclasses import dataclass

NUMERIC_FAMILIES = {"integer", "numeric", "float"}
_MAX_STEPS = 8


@dataclass(frozen=True)
class ResolvedMeasure:
    definition: dict
    components: tuple[dict, ...]
    # Dependency order, each calculation once even when both operands reuse it.
    calculations: tuple[dict, ...]
    dimensions: list[dict]

    @property
    def fact(self) -> dict:
        return self.components[0]


def _check_operation(item: dict) -> None:
    if item["operation"] == "ratio":
        if item["denominatorGrain"] != "group":
            raise ValueError("A ratio compares measures in the same group.")
    elif item["denominatorGrain"] != "total" or item["denominatorId"] != item["numeratorId"]:
        raise ValueError("Percent of total requires the same measure at the filtered total grain.")


def _common_dimensions(components: tuple[dict, ...]) -> list[dict]:
    first = components[0]
    available = {(field["table"], field["column"]) for field in first["dimensions"]}
    for measure in components:
        if (
            measure["aggregate"] not in {"count", "count_distinct"}
            and measure["input"]["family"] not in NUMERIC_FAMILIES
        ):
            raise ValueError("Use numeric aggregates or counts in a calculation.")
        if (
            measure["input"]["table"] != first["input"]["table"]
            or measure["factKey"] != first["factKey"]
        ):
            raise ValueError("Calculation operands need the same fact alias and ordered fact key.")
        if set(measure["requiredScopeIds"]) != set(first["requiredScopeIds"]):
            raise ValueError("Calculation operands need the same required filter scopes.")
        available.intersection_update((f["table"], f["column"]) for f in measure["dimensions"])
    return [f for f in first["dimensions"] if (f["table"], f["column"]) in available]


class MeasureGraph:
    def __init__(self, rules: dict):
        entries = [*rules.get("measures", []), *rules.get("calculations", [])]
        self.entries = {item["id"]: item for item in entries}
        # Legacy replacements can merge two individually valid collections.
        if len(self.entries) != len(entries):
            raise ValueError("Duplicate measure IDs are not allowed.")

    def resolve(self, key: str, *, authoring=False) -> ResolvedMeasure:
        components: dict[str, dict] = {}
        steps: dict[str, dict] = {}
        visiting: set[str] = set()

        def visit(current: str) -> None:
            if current in visiting:
                raise ValueError("Remove the cycle in the calculation dependencies.")
            if current in steps or current in components:
                return
            entry = self.entries.get(current)
            if entry is None:
                raise ValueError("A calculation references a missing measure.")
            if entry["visibility"] != "visible" and (visiting or not authoring):
                raise ValueError("Choose visible measures for every calculation operand.")
            if "aggregate" in entry:
                components[current] = entry
                return
            if len(visiting) + len(steps) >= _MAX_STEPS:
                raise ValueError(f"Use at most {_MAX_STEPS} calculations per dependency graph.")
            _check_operation(entry)
            visiting.add(current)
            visit(entry["numeratorId"])
            visit(entry["denominatorId"])
            visiting.remove(current)
            steps[current] = entry

        visit(key)
        leaves = tuple(components.values())
        dimensions = _common_dimensions(leaves) if steps else leaves[0]["dimensions"]
        return ResolvedMeasure(self.entries[key], leaves, tuple(steps.values()), dimensions)
