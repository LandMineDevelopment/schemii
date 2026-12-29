"""Resolve model references against a single authorized catalog snapshot."""

from dataclasses import dataclass, field

from .domain import domain_table, parameter_domains
from .models import SourceContract
from .relationships import baseline, column_pairs, signature


@dataclass
class References:
    # One physical projection per table, even across many model occurrences.
    columns: dict[str, set[str]] = field(default_factory=dict)
    fields: set[tuple[str, str]] = field(default_factory=set)
    edges: dict[str, list[dict]] = field(default_factory=dict)
    domains: list[dict] = field(default_factory=list)
    issues: list[dict] = field(default_factory=list)


def source_references(catalog, definition, previous=None):
    """Collect dependencies and all repair diagnostics in the same traversal."""
    refs = References()
    tables = {t["name"]: {c["name"] for c in t["columns"]} for t in catalog["tables"]}
    nodes = {n["id"]: n["table"] for n in definition.get("nodes", [])}
    derived = {n["id"]: set(n["derivation"].get("groupBy", [])) |
               {out["id"] for out in n["derivation"]["outputs"]}
               for n in definition.get("nodes", []) if n.get("derivation")}
    relationships = {r["id"]: r for r in catalog["relationships"]}

    def issue(kind, message, **details):
        refs.issues.append(dict(kind=kind, severity="breaking", message=message, **details))

    def physical(table, column, **details):
        if not tables.get(table):
            issue("missing_table", f"Source table {table} is unavailable or has no readable columns.",
                  table=table, **details)
            return
        columns = refs.columns.setdefault(table, set())
        if column:
            columns.add(column)
            if column not in tables[table]:
                issue("missing_column", f"Column {table}.{column} is no longer available.",
                      table=table, column=column, **details)

    def check(node, column, location):
        if node not in nodes:
            issue("missing_table", f"Choose an available model source for {node}.", location=location, nodeId=node)
        elif node in derived:
            if column and column not in derived[node]:
                issue("missing_column", f"Calculated field {node}.{column} is unavailable.",
                      table=nodes[node], column=column, location=location)
        elif column:
            refs.fields.add((node, column))
            physical(nodes[node], column, location=location)

    def domain(value, location, default_node=None):
        if not value:
            return
        # A newly enabled picker may have no source or value yet. Calculated
        # conditions can use their own physical column without naming a role.
        if not value.get("table") and value.get("nodeId") is None:
            if not default_node:
                return
            value = {**value, "nodeId": default_node}
        try:
            table = domain_table(value, definition["nodes"])
        except ValueError as error:
            issue("missing_domain_source", str(error), location=location, nodeId=value["nodeId"])
            return
        if value.get("nodeId"):
            refs.fields.update((value["nodeId"], value[key]) for key in ("column", "labelColumn") if value.get(key))
        physical(table, value.get("column"), location=location)
        if value.get("labelColumn"):
            physical(table, value["labelColumn"], location=location)

    def condition(item, location, *, calculated=False):
        node = item.get("table")
        if node:
            check(node, item.get("column"), location)
            if item.get("compareColumn"):
                check(node, item["compareColumn"], location)
        domain(item.get("domain"), location, node if calculated else None)

    for node, table in nodes.items():
        if node not in derived:
            physical(table, None, nodeId=node)
            if definition.get("exposedFields") is None and table in refs.columns:
                refs.columns[table].update(tables[table])
    for edge in definition.get("edges", []):
        if edge.get("kind") == "logical":
            for side in ("source", "target"):
                node, column = edge[side], edge[f"{side}Column"]
                refs.fields.add((node, column))
                physical(nodes.get(node), column, edgeId=edge["id"])
            continue
        key = edge["relationshipId"]
        refs.edges.setdefault(key, []).append(edge)
        relation = relationships.get(key)
        if (not relation or any(edge[side] in derived or nodes.get(edge[side]) != relation[f"{side}Table"]
                                for side in ("source", "target"))):
            issue("missing_relationship", f"Relationship {edge['id']} is unavailable. Rebind or remove it.",
                  edgeId=edge["id"])
            continue
        for child, parent in column_pairs(relation):
            for node, column in ((edge["source"], child), (edge["target"], parent)):
                refs.fields.add((node, column))
                physical(nodes[node], column, edgeId=edge["id"])
    for node in definition.get("nodes", []):
        derivation = node.get("derivation")
        if not derivation:
            continue
        source = derivation["source"]
        if source not in nodes or source in derived or nodes[source] != node["table"]:
            issue("missing_calculation_source", "Choose the calculation's physical source.", nodeId=node["id"])
        connection = derivation.get("connection")
        if connection:
            if connection["target"] not in nodes:
                issue("missing_calculation_target", "Choose a new summary connection target.", nodeId=node["id"])
            for pair in connection["columns"]:
                check(source, pair["source"], node["id"])
                check(connection["target"], pair["target"], node["id"])
        for column in derivation.get("groupBy", []):
            check(source, column, node["id"])
        for output in derivation["outputs"]:
            contributor = output.get("nodeId", source)
            check(contributor, output["column"], node["id"])
            if output.get("operand"):
                check(contributor, output["operand"], node["id"])
            for item in output.get("conditions", []):
                condition(item, node["id"], calculated=True)
    for entry in definition.get("exposedFields") or []:
        check(entry["table"], entry["column"], "exposedFields")
    for measure in definition.get("measures", []):
        location = measure["id"]
        source = measure["input"]
        check(source["table"], source["column"], location)
        for column in measure["factKey"]:
            check(source["table"], column, location)
        for dimension in measure.get("dimensions", []):
            check(dimension["table"], dimension["column"], location)
        if time := measure.get("timeField"):
            check(time["table"], time["column"], location)
    for scope in definition.get("scopes", []):
        for alternative in scope.get("alternatives", []):
            for item in alternative.get("conditions", []):
                condition(item, scope["id"])
            for parameter in alternative.get("inputs", []):
                domain(parameter.get("domain"), parameter["id"])
    prior = definition if previous is None else previous
    for _, lookup, changed in parameter_domains(catalog, definition, prior):
        refs.domains.append(lookup)
        domain(lookup, lookup["inputId"])
        key = lookup.get("relationshipId")
        if key:
            refs.edges.setdefault(key, [])
            if changed:
                issue("changed_lookup", "A parameter lookup key changed. Choose an explicit domain for this input.",
                      location=lookup["inputId"], relationshipId=key)
    return refs


def model_contract(catalog, definition, previous) -> SourceContract:
    """Membership comes from live bindings. Only exact live evidence acknowledges drift."""
    refs = source_references(catalog, definition, previous)
    if refs.issues:
        raise ValueError(refs.issues[0]["message"])
    prior = previous.get("sourceContract") or {}
    proposed = definition.get("sourceContract") or {}
    old = {item["name"]: item for item in prior.get("tables", [])}
    submitted = {item["name"]: item for item in proposed.get("tables", [])}
    tables = []
    for table in catalog["tables"]:
        name = table["name"]
        selected = refs.columns.get(name)
        if selected is None:
            continue
        saved, review = old.get(name, {}), submitted.get(name, {})
        primary = table.get("primaryKey", [])
        if saved.get("primaryKey", primary) != primary and review.get("primaryKey") != primary:
            raise ValueError(f"Review the changed primary key on {name} before saving.")
        selected.update(primary)
        # A unique key can prove a join or summary only if all its parts are present.
        unique = [key for key in table.get("uniqueKeys", []) if key and selected.issuperset(key)]
        if review.get("uniqueKeys") != unique:
            unique.extend(key for key in saved.get("uniqueKeys", []) if selected.issuperset(key) and key not in unique)
        before = {c["name"]: c for c in saved.get("columns", [])}
        offered = {c["name"]: c for c in review.get("columns", [])}
        columns = []
        for column in table["columns"]:
            key = column["name"]
            if key not in selected:
                continue
            live = dict(name=key, dataType=column.get("dataType", ""), nullable=column.get("nullable") is not False)
            columns.append(live if offered.get(key) == live else before.get(key, live))
        tables.append(dict(name=name, primaryKey=primary, uniqueKeys=unique, columns=columns))
    original = {r["id"]: r for r in prior.get("relationships", [])}
    acknowledged = {r["id"]: r for r in proposed.get("relationships", [])}
    relationships = []
    for relation in catalog["relationships"]:
        key = relation["id"]
        if key in refs.edges:
            current = baseline(relation, catalog["namespace"])
            # Never combine an old pair mapping with a projection of new key columns.
            evidence = acknowledged.get(key) or original.get(key)
            if evidence and signature(evidence, catalog["namespace"]) != signature(current, catalog["namespace"]):
                raise ValueError(f"Review the changed foreign key {key} before saving.")
            relationships.append(current)
    return SourceContract.model_validate(dict(scope="model", tables=tables, relationships=relationships,
                                              parameterDomains=refs.domains))
