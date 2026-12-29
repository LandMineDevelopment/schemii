"""Bind a pinned Explore selection to one saved measure and its fact grain."""

from schemii.common.api.errors import ApiProblem


def resolve_measure(catalog, rules: dict, revision: int | None, query: dict) -> dict:
    """Lower into ordinary fields and selections on the request-local copy."""
    pin = query.pop("measure")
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
    measure = next((m for m in rules.get("measures", []) if m["id"] == pin["id"]), None)
    if not measure or measure["visibility"] != "visible":
        raise ApiProblem(
            422,
            "measure_unavailable",
            "This measure is unavailable. Choose a visible measure.",
        )
    source = measure["input"]
    contract = rules.get("sourceContract") or {}
    table = next(
        (n["table"] for n in rules["nodes"] if n["id"] == source["table"]), None
    )
    saved: dict = next(
        (t for t in contract.get("tables", []) if t["name"] == table), {}
    )
    # Require the original fact key and input evidence as well as today's proof.
    keys = [saved.get("primaryKey"), *saved.get("uniqueKeys", [])]
    columns = {c["name"] for c in saved.get("columns", [])}
    if (
        contract.get("scope") != "model"
        or measure["factKey"] not in keys
        or not columns.issuperset([source["column"], *measure["factKey"]])
    ):
        raise ApiProblem(
            422,
            "model_source_drift",
            "Review and save the model source before using this measure.",
        )

    if query["root"] and query["root"] != source["table"]:
        raise ApiProblem(
            422,
            "invalid_measure_root",
            "Start the preview from the measure's fact table.",
        )
    allowed = {(d["table"], d["column"]) for d in measure["dimensions"]}
    fields = query["fields"]
    if len(fields) > 63 or any(
        f["aggregate"] != "none" or (f["table"], f["column"]) not in allowed
        for f in fields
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
    for scope_id in measure["requiredScopeIds"]:
        query["selections"].setdefault(scope_id, {})["active"] = True
    query["root"] = source["table"]
    fields.append({**source, "aggregate": measure["aggregate"]})
    return {**measure, "modelRevision": revision}


def measure_metadata(
    measure: dict, selected_scopes, effective_scopes: set[str], index: int
) -> dict:
    """Report actual participation without copying predicates, keys or input values."""
    return {
        **{
            key: measure[key]
            for key in (
                "id",
                "modelRevision",
                "label",
                "aggregate",
                "units",
                "displayFormat",
                "dimensions",
            )
        },
        "outputIndex": index,
        "grain": {
            "table": measure["input"]["table"],
            "keyCount": len(measure["factKey"]),
        },
        "effectiveScopes": [
            {
                "id": scope.scope["id"],
                "alternativeId": scope.alternative["id"],
                "requiredByMeasure": scope.scope["id"] in measure["requiredScopeIds"],
            }
            for scope in selected_scopes
            if scope.scope["id"] in effective_scopes
        ],
    }
