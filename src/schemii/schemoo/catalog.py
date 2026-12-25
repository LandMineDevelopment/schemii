"""Owner-bound live schema adapter; no credentials or row data are cached."""

from collections import OrderedDict
from copy import deepcopy
from dataclasses import asdict, dataclass
import hashlib
import json
from threading import RLock
from time import monotonic

from schemii.common.api.errors import ApiProblem
from schemii.common.backends.adapter import AnalyticsDialect
from schemii.common.backends.schema import SchemaColumn
from schemii.common.connections.operations import TargetBinding, TargetOperation


def source_token_prefix(binding: TargetBinding, namespace: str) -> str:
    """Check the inspected target before opening it, even for a managed source."""
    evidence = json.dumps([asdict(binding), namespace], sort_keys=True, separators=(",", ":"))
    digest = hashlib.sha256(evidence.encode()).hexdigest()
    # Keep private tokens intact. Managed tokens use two 128-bit digests
    # within the existing 64-hex-character wire format.
    return digest if binding.identity.owner_id == binding.actor_id else digest[:32]


def source_token(binding: TargetBinding, namespace: str, catalog: dict) -> str:
    """Opaque comparison evidence only. Never authorize from a client token."""
    prefix = source_token_prefix(binding, namespace)
    if binding.identity.owner_id == binding.actor_id:
        return prefix
    # Native fingerprints describe the whole schema. Include the visible
    # projection from that same snapshot, excluding workspace layout and notices.
    projection = json.dumps([prefix, catalog["fingerprint"], catalog["tables"], catalog["relationships"]],
                            sort_keys=True, separators=(",", ":"))
    return prefix + hashlib.sha256(projection.encode()).hexdigest()[:32]


@dataclass(frozen=True)
class ModelCatalog:
    """Only readable columns, with the same projection for the editor and compiler."""

    document: dict
    columns: dict[str, dict[str, SchemaColumn]]
    dialect: AnalyticsDialect
    assistant: bool = False


def assistant_inspections(binding):
    """Private AI access needs the original catalog grant and a readable projection."""
    if binding.identity.owner_id == binding.actor_id:
        return (TargetOperation.INSPECT_CATALOG, TargetOperation.INSPECT_READABLE)
    return (TargetOperation.INSPECT_READABLE,)


class ModelCatalogs:
    def __init__(self, *, maximum_entries=8, refresh_seconds=30):
        self.maximum_entries = maximum_entries
        self.refresh_seconds = refresh_seconds
        self._cache = OrderedDict()
        self._lock = RLock()

    def get(self, services, owner, connection_id, namespace, *, fresh=False, expected_profile=None, expected=None):
        # A save supplies its already authorized metadata solely to fence a live
        # read. Never consult or populate the editing cache for that snapshot.
        access = services.connections
        read = TargetOperation.MODEL_READ if access.product == "schemoo" else access.operation
        binding = access.check_operation(owner, connection_id, read, expected=expected)
        if expected_profile is not None and access.get(owner, connection_id) != expected_profile:
            raise ApiProblem(409, "model_source_changed", "The database connection changed. Reload its source.")
        assistant = getattr(access, "assistant", False)
        restricted = assistant or binding.identity.owner_id != owner
        inspect = TargetOperation.INSPECT_READABLE if restricted else TargetOperation.INSPECT_CATALOG
        key = (binding, namespace)
        if not restricted and not fresh and expected_profile is None:
            with self._lock:
                cached = self._cache.get(key)
                if cached and monotonic() - cached[0] < self.refresh_seconds:
                    self._cache.move_to_end(key)
                    result = deepcopy(cached[1])
                else:
                    result = None
            if result is not None:
                access.check_operation(owner, connection_id, inspect, expected=binding)
                access.check_operation(owner, connection_id, read, expected=binding)
                return result
        def check_read():
            access.check_operation(owner, connection_id, read, expected=binding)

        with access.use_operation(owner, connection_id, inspect, expected=binding,
                                  check_access=check_read) as target:
            database = target.adapter.database
            dialect = target.adapter.dialect
            if not isinstance(dialect, AnalyticsDialect):
                raise ApiProblem(403, "model_source_forbidden", "This source does not support models.")
            with target.adapter.session(namespace) as session:
                if restricted:
                    readable = session.inspect_readable()
                    live = readable.schema
                    projected = readable.visible()
                else:
                    live = projected = session.inspect_catalog()
        # Use only names, types and columns from the same authorized projection.
        # Schemoo also needs keys, but only when every component is visible.
        keys = {relation.name: relation for relation in live.objects if relation.namespace == namespace
                and (relation.primary_key or relation.unique_constraints)}
        tables, columns = [], {}
        for relation in (*projected.tables, *projected.views, *projected.materialized_views):
            if relation.namespace != namespace:
                continue
            visible_columns = {c.name: c for c in relation.columns}
            columns[relation.name] = visible_columns
            full = keys.get(relation.name, relation)
            primary_key = full.primary_key
            tables.append({
                "name": relation.name,
                "columns": [c.model_dump(by_alias=True) for c in visible_columns.values()],
                "primaryKey": list(primary_key.columns) if primary_key and primary_key.validated
                              and all(c in visible_columns for c in primary_key.columns) else [],
                "uniqueKeys": [list(key.columns) for key in full.unique_constraints if key.validated
                               and all(c in visible_columns for c in key.columns)],
            })
        relationships, omitted = [], 0
        for rel in live.relationships:
            if (len(rel.source_columns) != 1 or not rel.target_columns or len(rel.target_columns) != 1
                    or rel.source_namespace != namespace or rel.target_namespace != namespace
                    or rel.source_columns[0] not in columns.get(rel.source_table, {})
                    or rel.target_columns[0] not in columns.get(rel.target_table, {})):
                omitted += 1
                continue
            relationships.append({
                "id": hashlib.sha256(f"{rel.source_table}:{rel.name}".encode()).hexdigest()[:20],
                "name": rel.name, "sourceTable": rel.source_table,
                "sourceColumn": rel.source_columns[0], "targetTable": rel.target_table,
                "targetColumn": rel.target_columns[0],
            })
        document = {"connectionId": connection_id, "connectionRevision": binding.identity.revision,
                  "namespace": namespace, "database": database, "fingerprint": live.fingerprint,
                  "tables": tables, "relationships": relationships,
                  "notice": f"Live schema · {omitted} composite or cross-schema relationships omitted. Model saves never change the database.",
                  "positions": []}
        result = ModelCatalog(document, columns, dialect, assistant)
        access.check_operation(owner, connection_id, inspect, expected=binding)
        check_read()
        if not restricted:
            with self._lock:
                if expected_profile is not None:
                    # A subsequent editor preview must not reuse known-stale metadata.
                    cached = self._cache.get(key)
                    if cached and cached[1].document["fingerprint"] != live.fingerprint:
                        del self._cache[key]
                    return result
                self._cache[key] = (monotonic(), deepcopy(result))
                self._cache.move_to_end(key)
                while len(self._cache) > self.maximum_entries:
                    self._cache.popitem(last=False)
        return result


def initial_positions(services, owner, catalog):
    """Seed presentation only; saved models never depend on a design workspace."""
    matches = [w for w in services.workspaces.list(owner)
               if (w.connection_id, w.database, w.namespace) ==
               (catalog["connectionId"], catalog["database"], catalog["namespace"])]
    if not matches:
        return catalog
    # Stable choice, not an ambiguous target resolver. This only seeds layout.
    workspace = min(matches, key=lambda w: (w.created_at, w.id))
    catalog["workspaceId"] = workspace.id
    design = services.designs.get(owner, workspace.id)
    layout = services.designs.get_layout(owner, workspace.id)
    names = {t.id: t.name for t in design.content.tables}
    live_names = {table["name"] for table in catalog["tables"]}
    catalog["positions"] = [{"name": names[p.object_id], "x": p.x, "y": p.y}
                            for p in layout.content.objects
                            if p.layer == "tables" and names.get(p.object_id) in live_names]
    return catalog


def catalog_contract(catalog):
    """Bounded schema-only baseline used to classify later source drift."""
    return {
        "tables": [{"name": table["name"], "primaryKey": list(table.get("primaryKey", [])),
                    "columns": [{"name": column["name"], "dataType": column.get("dataType", ""),
                                 "nullable": column.get("nullable", True)}
                                for column in table.get("columns", [])]}
                   for table in catalog.get("tables", [])],
        "relationships": [{key: relationship.get(key, "") for key in
                           ("id", "name", "sourceTable", "sourceColumn", "targetTable", "targetColumn")}
                          for relationship in catalog.get("relationships", [])],
    }


def source_drift(catalog, definition):
    """Compare semantic assumptions with today's live schema without treating additions as drift."""
    contract = definition.get("sourceContract")
    if not contract:
        return []
    live_tables = {table["name"]: table for table in catalog.get("tables", [])}
    nodes_by_table: dict[str, list[str]] = {}
    for node in definition.get("nodes", []):
        if not node.get("derivation"):
            nodes_by_table.setdefault(node["table"], []).append(node["id"])
    unrestricted = definition.get("exposedFields") is None
    referenced = {(field.get("table"), field.get("column")) for field in definition.get("exposedFields") or []}
    for edge in definition.get("edges", []):
        if edge.get("kind") == "logical":
            referenced.update((edge.get(side), edge.get(f"{side}Column")) for side in ("source", "target"))
    for scope in definition.get("scopes", []):
        for option in scope.get("alternatives", []):
            referenced.update((condition.get("table"), condition[key]) for condition in option.get("conditions", [])
                              for key in ("column", "compareColumn") if condition.get(key))
            for parameter in option.get("inputs", []):
                domain = parameter.get("domain") or {}
                if domain.get("nodeId"):
                    referenced.update((domain["nodeId"], domain.get(key)) for key in ("column", "labelColumn") if domain.get(key))
    for node in definition.get("nodes", []):
        derivation = node.get("derivation") or {}
        source = derivation.get("source")
        referenced.update((source, column) for column in derivation.get("groupBy", []))
        connection = derivation.get("connection") or {}
        for pair in connection.get("columns", []):
            referenced.add((source, pair.get("source")))
            referenced.add((connection.get("target"), pair.get("target")))
        for output in derivation.get("outputs", []):
            contributor = output.get("nodeId", source)
            referenced.add((contributor, output.get("column")))
            if output.get("operand"):
                referenced.add((contributor, output["operand"]))
            referenced.update((condition.get("table"), condition[key]) for condition in output.get("conditions", [])
                              for key in ("column", "compareColumn") if condition.get(key))
    issues = []
    for expected in contract.get("tables", []):
        live = live_tables.get(expected["name"])
        if not live:
            continue  # source_issues reports modeled missing tables with repair context
        node_ids = nodes_by_table.get(expected["name"], [])
        if list(expected.get("primaryKey", [])) != list(live.get("primaryKey", [])) and node_ids:
            issues.append({"kind": "changed_primary_key", "severity": "breaking", "table": expected["name"],
                           "nodeIds": node_ids, "expected": expected.get("primaryKey", []), "current": live.get("primaryKey", []),
                           "acknowledge": True,
                           "message": f"Primary key changed on {expected['name']}: {expected.get('primaryKey', []) or 'none'} → {live.get('primaryKey', []) or 'none'}. Review joins and summary grain before accepting it."})
        live_columns = {column["name"]: column for column in live.get("columns", [])}
        for column in expected.get("columns", []):
            current = live_columns.get(column["name"])
            if not current:
                # Unrestricted exposure follows the live catalog, so a removed
                # column only blocks when an explicit rule/output still uses it.
                affected = [node_id for node_id in node_ids if (node_id, column["name"]) in referenced]
                issues.append({"kind": "removed_column", "severity": "breaking" if affected else "warning",
                               "table": expected["name"], "column": column["name"], "nodeIds": affected or node_ids,
                               "acknowledge": not affected,
                               "message": f"Source column {expected['name']}.{column['name']} was removed." +
                               (" Repair model fields, filters, or calculations that use it." if affected else " It was not exposed by this model.")})
                continue
            affected = [node_id for node_id in node_ids if unrestricted or (node_id, column["name"]) in referenced]
            changes = []
            if column.get("dataType", "") != current.get("dataType", ""):
                changes.append(f"type {column.get('dataType') or 'unknown'} → {current.get('dataType') or 'unknown'}")
            if column.get("nullable", True) != current.get("nullable", True):
                changes.append(f"nullable {column.get('nullable', True)} → {current.get('nullable', True)}")
            if changes and affected:
                issues.append({"kind": "changed_column", "severity": "breaking", "table": expected["name"],
                               "column": column["name"], "nodeIds": affected, "acknowledge": True,
                               "message": f"Referenced column {expected['name']}.{column['name']} changed ({'; '.join(changes)}). Review filters and calculations before accepting it."})
    live_relationships = {relationship["id"]: relationship for relationship in catalog.get("relationships", [])}
    used_edges: dict[str, list[dict]] = {}
    for edge in definition.get("edges", []):
        if edge.get("kind") != "logical":
            used_edges.setdefault(edge["relationshipId"], []).append(edge)
    signature = lambda relationship: tuple(relationship.get(key, "") for key in
        ("name", "sourceTable", "sourceColumn", "targetTable", "targetColumn"))
    for expected in contract.get("relationships", []):
        live = live_relationships.get(expected["id"])
        if not live and expected["id"] not in used_edges:
            issues.append({"kind": "removed_relationship", "severity": "warning", "relationshipId": expected["id"],
                           "acknowledge": True,
                           "message": f"Foreign key {expected.get('name') or expected['id']} was removed from the source. No model connection used it."})
        if live and signature(expected) != signature(live) and expected["id"] in used_edges:
            edges = used_edges[expected["id"]]
            issues.append({"kind": "changed_relationship", "severity": "breaking", "relationshipId": expected["id"],
                           "edgeIds": [edge["id"] for edge in edges], "acknowledge": True,
                           "message": f"Foreign key {expected.get('name') or expected['id']} changed from {expected['sourceTable']}.{expected['sourceColumn']} → {expected['targetTable']}.{expected['targetColumn']} to {live['sourceTable']}.{live['sourceColumn']} → {live['targetTable']}.{live['targetColumn']}. Review every affected connection before accepting it."})
    return issues


def source_issues(catalog, definition):
    """Report every missing reference rather than discarding the saved model."""
    tables = {t["name"]: {c["name"] for c in t["columns"]} for t in catalog["tables"]}
    nodes = {n["id"]: n["table"] for n in definition.get("nodes", [])}
    derived_columns = {n["id"]: set(n["derivation"].get("groupBy", [])) | {out["id"] for out in n["derivation"].get("outputs", [])}
                       for n in definition.get("nodes", []) if n.get("derivation")}
    relationships = {r["id"] for r in catalog["relationships"]}
    issues = []
    for node, table in nodes.items():
        if table not in tables:
            issues.append({"kind": "missing_table", "nodeId": node, "table": table,
                           "message": f"Source table {table} is no longer available."})
    for edge in definition.get("edges", []):
        if edge.get("kind") == "logical":
            for side in ("source", "target"):
                table = nodes.get(edge.get(side))
                column = edge.get(f"{side}Column")
                if column not in tables.get(table, set()):
                    issues.append({"kind": "missing_column", "edgeId": edge["id"], "table": table,
                                   "column": column, "message": f"Logical relationship column {table}.{column} is no longer available."})
            continue
        if edge["relationshipId"] not in relationships:
            issues.append({"kind": "missing_relationship", "edgeId": edge["id"],
                           "message": f"Relationship {edge['id']} is no longer available; rebind or remove it."})
    def check(reference, location, physical=False):
        table = reference.get("table") if physical else nodes.get(reference.get("table"))
        columns = derived_columns.get(reference.get("table"), tables.get(table, set())) if not physical else tables.get(table, set())
        for key in ("column", "compareColumn", "labelColumn"):
            column = reference.get(key)
            if column and column not in columns:
                issues.append({"kind": "missing_column", "location": location, "table": table,
                               "column": column, "message": f"Column {table}.{column} is no longer available."})
    for node in definition.get("nodes", []):
        derivation = node.get("derivation")
        if not derivation:
            continue
        source = derivation["source"]
        if source not in nodes:
            issues.append({"kind": "missing_calculation_source", "nodeId": node["id"], "message": "The calculation's source was removed."})
        connection = derivation.get("connection")
        if connection:
            if connection["target"] not in nodes:
                issues.append({"kind": "missing_calculation_target", "nodeId": node["id"], "message": "The summary's connection target was removed. Choose a new model connection."})
            for pair in connection["columns"]:
                check({"table": source, "column": pair["source"]}, node["id"])
                check({"table": connection["target"], "column": pair["target"]}, node["id"])
        for column in derivation.get("groupBy", []):
            check({"table": source, "column": column}, node["id"])
        for output in derivation.get("outputs", []):
            contributor = output.get("nodeId", source)
            check({"table": contributor, "column": output["column"]}, node["id"])
            if output.get("operand"):
                check({"table": contributor, "column": output["operand"]}, node["id"])
            for condition in output.get("conditions", []):
                check(condition, node["id"])
                if condition.get("domain"):
                    domain = condition["domain"]
                    domain_node = domain.get("nodeId", condition["table"])
                    check({"table": domain_node, "column": domain.get("column"), "labelColumn": domain.get("labelColumn")}, node["id"])
    for field in definition.get("exposedFields") or []:
        check(field, "exposedFields")
    for scope in definition.get("scopes", []):
        for alternative in scope.get("alternatives", []):
            for condition in alternative.get("conditions", []):
                check(condition, scope["id"])
            for parameter in [*alternative.get("inputs", []), *[c for c in alternative.get("conditions", []) if c.get("domain")]]:
                if parameter.get("domain"):
                    domain = parameter["domain"]
                    if domain.get("nodeId") is not None and domain["nodeId"] not in nodes:
                        issues.append({"kind": "missing_domain_source", "location": parameter.get("id", scope["id"]), "nodeId": domain["nodeId"],
                                       "message": "The domain source alias was removed. Choose a new domain value column."})
                    else:
                        check({**domain, "table": nodes[domain["nodeId"]] if domain.get("nodeId") is not None else domain.get("table")}, parameter.get("id", scope["id"]), physical=True)
    for issue in issues:
        issue.setdefault("severity", "breaking")
    drift = source_drift(catalog, definition)
    removed_columns = {(issue.get("table"), issue.get("column")) for issue in drift
                       if issue.get("kind") == "removed_column" and issue.get("severity") == "breaking"}
    # The contract-backed removal issue carries impact and acknowledgement context;
    # do not repeat the older generic missing-reference report for the same column.
    issues = [issue for issue in issues if not (
        issue.get("kind") == "missing_column"
        and (issue.get("table"), issue.get("column")) in removed_columns)]
    return issues + drift
