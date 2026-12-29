"""Resolve authored aliases against live relationships before planning joins."""

from collections import deque
from dataclasses import dataclass
from typing import Literal

from sqlglot import exp

from .join_types import validate_join_types
from .models import ModelEdge
from .relationships import column_pairs


@dataclass(frozen=True, slots=True)
class Join:
    source: str
    target: str
    kind: Literal["foreign_key", "logical", "derived"]
    pairs: tuple[tuple[str, str], ...]
    unique: frozenset[str]
    enabled: bool = True

    def equality(self, names: dict[str, str]) -> exp.Expression:
        # A foreign key uses the physical parent's comparison even when we
        # traverse in reverse or correlate an alias from the outer query.
        terms = []
        for source, target in self.pairs:
            left = exp.column(source, table=names[self.source], quoted=True)
            right = exp.column(target, table=names[self.target], quoted=True)
            if self.kind == "foreign_key":
                left, right = right, left
            terms.append(exp.EQ(this=left, expression=right))
        return exp.and_(*terms)


def unique_keys(model, source):
    table = model.table_details[model.nodes[source]["table"]]
    columns = model.column_details[table["name"]]
    keys = [
        key for key in table.get("uniqueKeys", [])
        if key and all(columns[column].nullable is False for column in key)
    ]
    if table.get("primaryKey"):
        keys.append(table["primaryKey"])
    return keys


def same_comparison(model, source, left, target, right):
    """A usable equality operator need not preserve both columns' uniqueness."""
    def proof(node, name):
        table = model.table_details[model.nodes[node]["table"]]
        column = next(field for field in table["columns"] if field["name"] == name)
        return column.get("equalityGroup")

    group = proof(source, left)
    return group is not None and group == proof(target, right)


def _logical(model, edge: ModelEdge) -> Join:
    types, unique = [], set()
    for node, column in ((edge.source, edge.sourceColumn), (edge.target, edge.targetColumn)):
        model.validate({"table": node, "column": column})
        table = model.nodes[node]["table"]
        types.append(model.column_details[table][column].data_type)
        if any(set(key) == {column} for key in unique_keys(model, node)):
            unique.add(node)
    validate_join_types(model.dialect, *types)
    if not same_comparison(model, edge.source, edge.sourceColumn, edge.target, edge.targetColumn):
        unique.clear()
    pairs = ((edge.sourceColumn, edge.targetColumn),)
    return Join(edge.source, edge.target, "logical", pairs, frozenset(unique), edge.enabled)


def _foreign_key(model, catalog, edge: ModelEdge, relation: dict) -> Join:
    pairs = column_pairs(relation)
    if not pairs:
        raise ValueError("A foreign key requires a complete column mapping.")
    namespace = catalog.document["namespace"]
    legacy_namespace = namespace if "pairs" not in relation else None
    for index, (side, node) in enumerate((("source", edge.source), ("target", edge.target))):
        if (node not in model.nodes
                or model.nodes[node]["table"] != relation[f"{side}Table"]
                or relation.get(f"{side}Namespace", legacy_namespace) != namespace):
            raise ValueError("Relationship aliases must match the foreign key's source and target tables.")
        for pair in pairs:
            model.validate({"table": node, "column": pair[index]})

    # The provider proves the parent key and compatible comparisons. The
    # child's own UNIQUE constraint alone cannot prove uniqueness under a
    # different parent collation. Authored cardinality is never evidence.
    unique = {edge.target}
    if relation["id"] in catalog.unique_sources:
        unique.add(edge.source)
    return Join(edge.source, edge.target, "foreign_key", pairs, frozenset(unique), edge.enabled)


def resolve_edges(model, catalog, request: dict) -> dict[str, Join]:
    live = {item["id"]: item for item in catalog.document["relationships"]}
    if len(live) != len(catalog.document["relationships"]):
        raise ValueError("The source has ambiguous relationship IDs.")
    if "edges" in request:
        raw = request["edges"]
    else:
        enabled = request.get("relationships", [])
        if not isinstance(enabled, list) or any(not isinstance(key, str) or key not in live for key in enabled):
            raise ValueError("Enabled relationships must identify known relationships.")
        raw = [
            {"id": key, "relationshipId": key,
             "source": live[key]["sourceTable"], "target": live[key]["targetTable"]}
            for key in dict.fromkeys(enabled)
        ]
    if not isinstance(raw, list) or len(raw) > 200 or not all(isinstance(item, dict) for item in raw):
        raise ValueError("Edges must be a list of at most 200 objects.")
    result = {}
    for item in raw:
        edge = ModelEdge.model_validate(item, strict=True)
        if edge.id in result:
            raise ValueError("Edges need unique IDs.")
        if edge.source in model.derived or edge.target in model.derived:
            raise ValueError("Derived sources connect through their owner; do not attach ordinary relationships to them.")
        if edge.kind == "logical":
            result[edge.id] = _logical(model, edge)
        else:
            relation = live.get(edge.relationshipId)
            if relation is None:
                raise ValueError("Edges need a known foreign key or a logical column relationship.")
            result[edge.id] = _foreign_key(model, catalog, edge, relation)
    return result


def multiplying_relationships(model, graph, contributor: str) -> list[dict]:
    """Only joined branches can repeat a measure. EXISTS never multiplies it."""
    def endpoint(node, columns):
        result = {"node": node, "label": model.nodes[node]["label"], "columns": columns}
        if len(columns) == 1:
            result["column"] = columns[0]
        return result

    visited, queue = {contributor}, deque([(contributor, [contributor])])
    relationships = []
    while queue:
        previous, path = queue.popleft()
        for node, key in graph[previous]:
            if node in visited:
                continue
            visited.add(node)
            edge = model.edges[key]
            if node not in edge.unique:
                relationships.append({
                    "id": key, "fromNode": previous, "toNode": node,
                    "source": endpoint(edge.source, [source for source, _ in edge.pairs]),
                    "target": endpoint(edge.target, [target for _, target in edge.pairs]),
                    "path": [{"node": item, "label": model.nodes[item]["label"]} for item in [*path, node]],
                })
            queue.append((node, [*path, node]))
    return relationships


def matching_branches(conditions, parents, visible):
    """Keep one witness per hidden branch without joining unrelated branches."""
    branches: dict[str, list[dict]] = {}
    for item in conditions:
        node = item["table"]
        while node not in visible and (parent := parents[node]) and parent[0] not in visible:
            node = parent[0]
        branches.setdefault(node, []).append(item)
    return branches.values()


def refuse_repetition(operation, label, relationship):
    path = " → ".join(item["label"] for item in relationship["path"])
    if operation is None:
        raise ValueError(
            f"Cannot show {label} at the selected level of detail. The filter path {path} "
            f"({relationship['id']}) can repeat summary rows. Select the detail explicitly or revise the filters."
        )
    raise ValueError(
        f"Cannot calculate {operation.upper()} of {label}. The path {path} "
        f"({relationship['id']}) can repeat input rows. Use a separate summary at the intended grain."
    )


def validate_summary_grain(model, graph, parents, summary):
    """Prove each output against the joins actually emitted in its own SELECT."""
    owner = summary["source"]
    many = multiplying_relationships(model, graph, owner)
    paths = []
    for output in summary["outputs"]:
        contributor = output.get("nodeId", owner)
        path = set()
        while contributor != owner:
            path.add(contributor)
            contributor = parents[contributor][0]
        paths.append(path)

        # A connected summary groups its source records. An owner-rooted
        # summary may instead follow one chain to its contributing facts.
        operation = output["operation"]
        invariant = operation in {"min", "max", "count_distinct"} or output.get("distinct")
        for relationship in many:
            if relationship["toNode"] in path:
                if summary.get("connection"):
                    refuse_repetition(operation, output["label"], relationship)
            elif not invariant:
                refuse_repetition(operation, output["label"], relationship)
    if any(not (a <= b or b <= a) for a in paths for b in paths):
        raise ValueError("Outputs from independent relationship branches need separate aggregate sources to avoid multiplying their values.")
