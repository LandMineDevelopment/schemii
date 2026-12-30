"""Bind a pinned Explore selection to one saved measure and its fact grain."""

from dataclasses import replace

from schemii.common.api.errors import ApiProblem

from .calculations import MeasureGraph, ResolvedMeasure


def require_saved_inputs(rules: dict, selected: ResolvedMeasure) -> None:
    fact = selected.fact
    alias = fact["input"]["table"]
    contract = rules.get("sourceContract") or {}
    table = next((n["table"] for n in rules["nodes"] if n["id"] == alias), None)
    saved: dict = next((t for t in contract.get("tables", []) if t["name"] == table), {})
    # Require the original fact key and every input as well as today's proof.
    keys = [saved.get("primaryKey"), *saved.get("uniqueKeys", [])]
    columns = {c["name"] for c in saved.get("columns", [])}
    inputs = {m["input"]["column"] for m in selected.components}
    if (
        contract.get("scope") != "model"
        or fact["factKey"] not in keys
        or not columns.issuperset(inputs | set(fact["factKey"]))
    ):
        raise ApiProblem(
            422,
            "model_source_drift",
            "Review and save the model source before using this measure.",
        )


def resolve_measure(catalog, rules: dict, revision: int | None, query: dict) -> ResolvedMeasure:
    """Lower into ordinary fields and selections on the request-local copy."""
    pin = query["measure"]
    if revision is None or catalog.assistant or not catalog.readable:
        raise ApiProblem(
            422,
            "measure_unavailable",
            "Use a saved model in Explore to select a measure.",
        )
    if pin["modelRevision"] != revision:
        raise ApiProblem(
            409,
            "measure_revision_conflict",
            "The model changed. Review and reselect the measure.",
            details={"currentRevision": revision},
        )
    try:
        selected = MeasureGraph(rules).resolve(pin["id"])
    except ValueError as error:
        raise ApiProblem(
            422,
            "measure_unavailable",
            "This measure is unavailable. Choose a visible measure.",
        ) from error
    require_saved_inputs(rules, selected)
    fact = selected.fact
    source = fact["input"]
    if query["root"] and query["root"] != source["table"]:
        raise ApiProblem(
            422,
            "invalid_measure_root",
            "Start the preview from the measure's fact table.",
        )
    allowed = {(d["table"], d["column"]) for d in selected.dimensions}
    fields = query["fields"]
    if len(fields) > 63 or any(
        f["aggregate"] != "none" or (f["table"], f["column"]) not in allowed for f in fields
    ):
        raise ApiProblem(
            422,
            "invalid_measure_dimension",
            "Choose up to 63 compatible grouping fields for this measure.",
        )
    if query["selections"].keys() - {s["id"] for s in rules["scopes"]}:
        raise ApiProblem(
            422,
            "invalid_measure_scope",
            "This filter selection is no longer available.",
        )
    lower_measure(query, selected)
    return replace(selected, definition={**selected.definition, "modelRevision": revision})


def lower_measure(query: dict, selected: ResolvedMeasure) -> None:
    """Apply the approved fact and forced scopes to a request-local query."""
    query.pop("measure")
    fact = selected.fact
    source = fact["input"]
    for scope_id in fact["requiredScopeIds"]:
        query["selections"].setdefault(scope_id, {})["active"] = True
    query["root"] = source["table"]
    # Every component shares this occurrence, so one output anchors participation
    # and the fanout proof even when the final projection is a calculation.
    query["fields"].append({**source, "aggregate": fact["aggregate"]})


def measure_description(selected: ResolvedMeasure) -> dict:
    """Public semantics shared by discovery and Explore, without source bindings."""
    measure, fact = selected.definition, selected.fact
    metadata = {key: measure[key] for key in ("id", "label", "units", "displayFormat")}
    if selected.calculations:
        metadata["calculation"] = {
            key: measure[key]
            for key in (
                "operation",
                "numeratorId",
                "denominatorId",
                "denominatorGrain",
                "filterScope",
            )
        }
        metadata["componentIds"] = [m["id"] for m in selected.components]
    else:
        metadata["aggregate"] = measure["aggregate"]
    return {
        **metadata,
        "dimensions": selected.dimensions,
        "grain": {"table": fact["input"]["table"], "keyCount": len(fact["factKey"])},
    }


def measure_metadata(
    selected: ResolvedMeasure, selected_scopes, effective_scopes: set[str], index: int
) -> dict:
    """Report actual participation without copying predicates, keys or input values."""
    return {
        **measure_description(selected),
        "modelRevision": selected.definition["modelRevision"],
        "outputIndex": index,
        "effectiveScopes": [
            {
                "id": scope.scope["id"],
                "alternativeId": scope.alternative["id"],
                "requiredByMeasure": scope.scope["id"] in selected.fact["requiredScopeIds"],
            }
            for scope in selected_scopes
            if scope.scope["id"] in effective_scopes
        ],
    }
