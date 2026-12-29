"""Validate the grain and bindings of named measures against one readable catalog."""

from datetime import datetime, timezone

from .calculations import MeasureGraph, NUMERIC_FAMILIES
from .catalog import ModelCatalog
from .joins import unique_keys
from .prototype import PreparedPreview, resolve_parameter, validate_definition
from .query import predicate


_CALENDAR = {"date", "timestamp"}
_ORDERED = NUMERIC_FAMILIES | _CALENDAR | {"text", "time"}
_GROUPABLE = _ORDERED | {"boolean", "uuid"}


def preserve_omitted_measures(draft, saved):
    """An older editor can replace one collection without knowing about the other."""
    return draft.model_copy(
        update={
            key: getattr(saved, key)
            for key in ("measures", "calculations")
            if key not in draft.model_fields_set
        }
    )


def _input_rules(measure: dict, family: str) -> None:
    if family != measure["input"]["family"]:
        raise ValueError("The measure input type does not match its source column.")
    aggregate = measure["aggregate"]
    if aggregate in {"sum", "avg"} and family not in NUMERIC_FAMILIES:
        raise ValueError(f"{aggregate.upper()} requires a numeric measure input.")
    if aggregate in {"min", "max"} and family not in _ORDERED:
        raise ValueError(f"{aggregate.upper()} requires an ordered measure input.")
    if measure["additivity"] == "additive" and aggregate not in {"sum", "count"}:
        raise ValueError("Only sums and counts can be marked additive.")
    if (
        measure["displayFormat"] != "auto"
        and family not in NUMERIC_FAMILIES
        and aggregate not in {"count", "count_distinct"}
    ):
        raise ValueError("Choose automatic formatting for a nonnumeric measure.")


def _check_path(preview: PreparedPreview, fact: str, node: str, *, grouping: bool) -> None:
    parents = preview.paths_from(fact)
    if node not in parents:
        raise ValueError(f"Connect {node} to the measure fact {fact}.")
    while parent := parents[node]:
        previous, edge = parent
        if edge in preview.cycle_edges:
            raise ValueError(f"Resolve the ambiguous measure path through {edge}.")
        if grouping and node not in preview.model.edges[edge].unique:
            raise ValueError(
                f"Grouping through {edge} from {previous} to {node} can repeat facts from {fact}."
            )
        node = previous


def _scope_nodes(
    catalog: ModelCatalog, rules: dict, used: set[str], today: str
) -> dict[str, set[str]]:
    if not used:
        return {}
    scopes = [scope for scope in rules["scopes"] if scope["id"] in used]
    if len(scopes) != len(used):
        raise ValueError("Choose an existing filter scope for the measure.")
    # Apply the ordinary strict binding checks to just the referenced filters.
    # The graph and its paths are checked separately, so an unrelated unfinished
    # filter, missing default root or cycle need not prevent a draft save.
    validate_definition(
        catalog,
        {
            "root": rules["measures"][0]["input"]["table"],
            "nodes": [node for node in rules["nodes"] if not node.get("derivation")],
            "scopes": scopes,
        },
    )
    result: dict[str, set[str]] = {}
    for scope in scopes:
        if scope["kind"] != "required" or scope.get("rowBehavior") == "keep_unmatched":
            raise ValueError(
                "Measure filters must always reach their sources and require matching rows."
            )
        nodes: set[str] = set()
        for alternative in scope["alternatives"]:
            conditions = alternative["conditions"]
            if not conditions:
                raise ValueError("Every measure filter alternative needs a condition.")
            values = {
                p["id"]: resolve_parameter(p, conditions, {}, today) for p in alternative["inputs"]
            }
            for item in conditions:
                nodes.add(item["table"])
                if (key := item.get("parameterId")) is not None:
                    if values[key] is None:
                        continue  # A runtime selection is still allowed.
                    item = {**item, "value": values[key]}
                # Use the planner's operand checks without rendering or running SQL.
                predicate(item, None, [], catalog.dialect)
        result[scope["id"]] = nodes
    return result


def validate_measures(
    catalog: ModelCatalog,
    rules: dict,
    *,
    preview: PreparedPreview | None = None,
    today: str | None = None,
) -> None:
    """Use the same physical aliases, enabled paths and uniqueness proofs as Explore."""
    if calculations := rules.get("calculations"):
        graph = MeasureGraph(rules)
        for item in calculations:
            graph.resolve(item["id"], authoring=True)
    measures = rules.get("measures")
    if not measures:
        return
    preview = preview or PreparedPreview(catalog, rules)
    model = preview.model
    fields = rules.get("exposedFields")
    exposed = None if fields is None else {(f["table"], f["column"]) for f in fields}

    def column(field: dict):
        node, name = field["table"], field["column"]
        if model.nodes.get(node, {}).get("derivation"):
            raise ValueError(
                "Measures require physical source fields. Calculated sources are unsupported."
            )
        model.validate(field)
        if exposed is not None and (node, name) not in exposed:
            raise ValueError(f"Expose {node}.{name} before using it in a measure.")
        return catalog.columns[model.nodes[node]["table"]][name]

    for measure in measures:
        source = measure["input"]
        fact = source["table"]
        _input_rules(measure, column(source).family)
        # Proof columns need to be readable, never automatically exposed.
        key = measure["factKey"]
        physical = catalog.columns[model.nodes[fact]["table"]]
        if key not in unique_keys(model, fact) or any(
            physical[name].nullable is not False for name in key
        ):
            raise ValueError(
                f"Choose a complete, ordered, nonnullable primary or unique key on {fact}."
            )
        for field in measure["dimensions"]:
            if column(field).family not in _GROUPABLE:
                raise ValueError("Choose a supported scalar measure dimension.")
            _check_path(preview, fact, field["table"], grouping=True)
        if time := measure.get("timeField"):
            if column(time).family not in _CALENDAR:
                raise ValueError("Measure time requires a date or timestamp field.")
            _check_path(preview, fact, time["table"], grouping=True)

    used = {key for measure in measures for key in measure["requiredScopeIds"]}
    scopes = _scope_nodes(
        catalog, rules, used, today or datetime.now(timezone.utc).date().isoformat()
    )
    for measure in measures:
        fact = measure["input"]["table"]
        for scope in measure["requiredScopeIds"]:
            # A matching scope may use a many-side existence test. It is
            # not permission to group by that branch.
            for node in sorted(scopes[scope]):
                _check_path(preview, fact, node, grouping=False)
