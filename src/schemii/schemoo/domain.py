"""Model parameter lookups and saved domain resolution."""

from pydantic import Field

from .models import Contract
from .relationships import column_pairs, lookup_parent, signature


class ParameterValuesRequest(Contract):
    expected_revision: int = Field(ge=1)
    scope_id: str = Field(min_length=1, max_length=200)
    alternative_id: str = Field(min_length=1, max_length=200)
    parameter_id: str = Field(min_length=1, max_length=200)
    search: str = Field(default="", max_length=500)
    console_id: str = Field(pattern=r"^con_[0-9a-f]{32}$")


def domain_table(domain, nodes):
    node_id = domain.get("nodeId")
    if node_id is None:
        return domain.get("table", "")
    node = next((node for node in nodes if node["id"] == node_id), None)
    if node is None:
        raise ValueError("The domain source alias was removed. Choose a new domain value column.")
    return node["table"]


def implicit_inputs(definition):
    """The first predicate supplies a default source for this particular picker."""
    tables = {node["id"]: node["table"] for node in definition.get("nodes", []) if not node.get("derivation")}
    for scope in definition.get("scopes", []):
        for option in scope.get("alternatives", []):
            for item in option.get("inputs", []):
                if item.get("domain") is not None:
                    continue
                predicate = next((c for c in option.get("conditions", []) if c.get("parameterId") == item["id"]), {})
                node = predicate.get("table")
                if node in tables and predicate.get("column"):
                    key = (scope["id"], option["id"], item["id"])
                    yield key, (node, tables[node], predicate["column"], item.get("type", "text"))


def parameter_domains(catalog, definition, previous):
    """Pin the lookup (including the absence of a parent or label) until rebound."""
    contract = previous.get("sourceContract") or {}
    saved = {(d["scopeId"], d["alternativeId"], d["inputId"]): d for d in contract.get("parameterDomains", [])}
    prior = dict(implicit_inputs(previous)) if saved else {}
    for key, binding in implicit_inputs(definition):
        if key in saved and prior.get(key) == binding:
            relationship = saved[key].get("relationshipId")
            yield key, saved[key], bool(relationship and _lookup_changed(catalog, contract, relationship))
            continue
        _, table, column, kind = binding
        relation = lookup_parent(catalog["relationships"], table, column) if kind != "source" else None
        if relation:
            table, column = relation["targetTable"], column_pairs(relation)[0][1]
        columns = next((t["columns"] for t in catalog["tables"] if t["name"] == table), [])
        label = "name" if kind != "source" and any(c["name"] == "name" for c in columns) else column
        yield key, dict(scopeId=key[0], alternativeId=key[1], inputId=key[2], table=table, column=column,
                        labelColumn=label, **({"relationshipId": relation["id"]} if relation else {})), False


def _lookup_changed(catalog, contract, key):
    namespace = catalog["namespace"]
    live = next((r for r in catalog["relationships"] if r["id"] == key), None)
    saved = next((r for r in contract.get("relationships", []) if r["id"] == key), None)
    return not live or not saved or signature(live, namespace) != signature(saved, namespace)
