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
from schemii.common.backends.schema import SchemaColumn, SchemaModel
from schemii.common.connections.models import is_file_id
from schemii.common.connections.operations import TargetBinding, TargetOperation
from schemii.schemii.workspaces.layout import workspace_positions

from .relationships import equality_key, project_relationships, signature
from .source_contract import source_references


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
    """One inspected projection, including only permitted fields and key proofs."""

    document: dict
    columns: dict[str, dict[str, SchemaColumn]]
    dialect: AnalyticsDialect
    assistant: bool = False
    unique_sources: frozenset[str] = frozenset()
    readable: bool = False


def project_catalog(
    live: SchemaModel, projected: SchemaModel, *, binding: TargetBinding, database: str,
    namespace: str, dialect: AnalyticsDialect, assistant: bool = False, readable: bool = False,
) -> ModelCatalog:
    """Fields, visible keys and FK comparison evidence share one inspected schema."""
    if (live.namespace != namespace or projected.namespace != namespace
            or live.engine != binding.identity.resource.backend
            or (live.identity is not None and live.identity != binding.identity)
            or live.database != database or (dialect.engine, dialect.version) != (live.engine, live.version)
            or live.fingerprint != projected.fingerprint or live.engine != projected.engine
            or live.version != projected.version or live.database != projected.database):
        raise ApiProblem(409, "model_source_changed", "The database schema changed. Reload its source.")
    relations = {}
    for relation in (*live.tables, *live.views, *live.materialized_views):
        if relation.namespace == namespace:
            if relation.name in relations:
                raise ApiProblem(409, "model_source_changed", "The source has ambiguous relation names.")
            relations[relation.name] = relation
    # Assign opaque numbers only among visible fields in this one inspection.
    # Even the name of a column's collation may identify a protected object.
    comparisons: dict[tuple[str, str | None, str | None], int] = {}

    def field(column, native):
        comparison = equality_key(native)
        return {**column.model_dump(by_alias=True), "family": column.family,
                "comparisonGroup": dialect.comparison_group(column.data_type),
                "equalityGroup": comparisons.setdefault(comparison, len(comparisons) + 1)
                if comparison is not None else None}

    tables, columns = [], {}
    for relation in (*projected.tables, *projected.views, *projected.materialized_views):
        if relation.namespace != namespace:
            continue
        visible = {c.name: c for c in relation.columns}
        full = relations.get(relation.name)
        native = {c.name: c for c in full.columns} if full else {}
        if (full is None or full.kind != relation.kind or relation.name in columns
                or len(visible) != len(relation.columns)
                or len(native) != len(full.columns) or not visible.keys() <= native.keys()):
            raise ApiProblem(409, "model_source_changed", "The database schema changed. Reload its source.")
        columns[relation.name] = visible
        primary = full.primary_key
        tables.append({
            "name": relation.name,
            "columns": [field(c, native[c.name]) for c in visible.values()],
            "primaryKey": list(primary.columns) if primary and primary.validated
                          and all(c in visible for c in primary.columns) else [],
            "uniqueKeys": [list(key.columns) for key in full.unique_constraints if key.validated
                           and key.columns and all(c in visible for c in key.columns)],
        })
    relationships, unique_sources = project_relationships(live, columns, relations, namespace)
    document = {
        "connectionId": binding.identity.profile_id, "connectionRevision": binding.identity.revision,
        "namespace": namespace, "database": database, "fingerprint": live.fingerprint,
        "supportsListAggregate": dialect.supports_list_aggregate,
        "tables": tables, "relationships": relationships,
        "notice": "Live schema · Model saves never change the database.", "positions": [],
    }
    return ModelCatalog(document, columns, dialect, assistant, unique_sources, readable)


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

    def get(self, services, owner, connection_id, namespace, *, fresh=False, expected_profile=None, expected=None,
            require_readable=False):
        # A save supplies its already authorized metadata solely to fence a live
        # read. Never consult or populate the editing cache for that snapshot.
        access = services.connections
        read = TargetOperation.MODEL_READ if access.product == "schemoo" else access.operation
        file_model = access.product == "schemoo" and is_file_id(connection_id)
        if file_model:
            binding, rights = access.check_permissions(owner, connection_id, read, expected=expected)
        else:
            binding = access.check_operation(owner, connection_id, read, expected=expected)
        if expected_profile is not None and access.get(owner, connection_id) != expected_profile:
            raise ApiProblem(409, "model_source_changed", "The database connection changed. Reload its source.")
        assistant = getattr(access, "assistant", False)
        # Private catalog visibility alone does not prove SELECT on a fact,
        # its key or related fields. Never reuse the editor cache for that proof.
        restricted = require_readable or assistant or binding.identity.owner_id != owner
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
        # The file provider already owns a read permit. Intersect inspection
        # and modeling on that same role without opening another reader from
        # its in-transaction access callback.
        options = ({"also": (read,), "expected_permissions": rights} if file_model else
                   {"check_access": lambda: access.check_operation(owner, connection_id, read, expected=binding)})
        with access.use_operation(owner, connection_id, inspect, expected=binding, **options) as target:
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
        result = project_catalog(live, projected, binding=binding, database=database,
                                 namespace=namespace, dialect=dialect, assistant=assistant, readable=restricted)
        if file_model:
            access.check_operation(owner, connection_id, inspect, expected=binding, **options)
        else:
            access.check_operation(owner, connection_id, inspect, expected=binding)
            access.check_operation(owner, connection_id, read, expected=binding)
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


def initial_positions(services, owner, catalog, binding):
    """Seed presentation only from visible relations on the inspected target."""
    if (binding.product != "schemoo" or binding.actor_id != owner
            or binding.identity.profile_id != catalog["connectionId"]
            or binding.identity.revision != catalog["connectionRevision"]):
        raise ApiProblem(409, "model_source_changed", "Reload the model source.")
    placement = workspace_positions(
        services.workspaces, services.designs, services.workspace_connections,
        binding, catalog["database"], catalog["namespace"],
    )
    if placement:
        workspace_id, positions = placement
        catalog["workspaceId"] = workspace_id
        catalog["positions"] = [
            {"name": table["name"], "x": position.x, "y": position.y}
            for table in catalog["tables"] if (position := positions.get(table["name"])) is not None
        ]
    return catalog


def source_drift(catalog, definition, refs=None):
    """Compare semantic assumptions with today's live schema without treating additions as drift."""
    contract = definition.get("sourceContract")
    if not contract:
        return []
    refs = refs or source_references(catalog, definition)
    live_tables = {table["name"]: table for table in catalog.get("tables", [])}
    nodes_by_table: dict[str, list[str]] = {}
    for node in definition.get("nodes", []):
        if not node.get("derivation"):
            nodes_by_table.setdefault(node["table"], []).append(node["id"])
    unrestricted = definition.get("exposedFields") is None
    scoped = contract.get("scope") == "model"
    prior = {r["id"]: r for r in contract.get("relationships", [])}
    used_edges = refs.edges
    issues = []
    for expected in contract.get("tables", []):
        live = live_tables.get(expected["name"])
        if not live:
            continue  # source_issues reports modeled missing tables with repair context
        node_ids = nodes_by_table.get(expected["name"], [])
        if list(expected.get("primaryKey", [])) != list(live.get("primaryKey", [])) and (scoped or node_ids):
            issues.append({"kind": "changed_primary_key", "severity": "breaking", "table": expected["name"],
                           "nodeIds": node_ids, "expected": expected.get("primaryKey", []), "current": live.get("primaryKey", []),
                           "acknowledge": True,
                           "message": f"Primary key changed on {expected['name']}: {expected.get('primaryKey', []) or 'none'} → {live.get('primaryKey', []) or 'none'}. Review joins and summary grain before accepting it."})
        if scoped and any(key not in live.get("uniqueKeys", []) for key in expected.get("uniqueKeys", [])):
            issues.append({"kind": "changed_unique_key", "severity": "breaking", "table": expected["name"],
                           "nodeIds": node_ids, "acknowledge": True,
                           "message": f"Unique keys changed on {expected['name']}. Review joins and summary grain."})
        live_columns = {column["name"]: column for column in live.get("columns", [])}
        for column in expected.get("columns", []):
            current = live_columns.get(column["name"])
            if not current:
                affected = [node_id for node_id in node_ids if (node_id, column["name"]) in refs.fields]
                blocked = bool(affected) or scoped
                issues.append({"kind": "removed_column", "severity": "breaking" if blocked else "warning",
                               "table": expected["name"], "column": column["name"], "nodeIds": affected or node_ids,
                               "acknowledge": not blocked,
                               "message": f"Source column {expected['name']}.{column['name']} was removed." +
                               (" Repair model fields, filters, or calculations that use it." if blocked else " It was not exposed by this model.")})
                continue
            affected = [node_id for node_id in node_ids if scoped or unrestricted or (node_id, column["name"]) in refs.fields]
            changes = []
            if column.get("dataType", "") != current.get("dataType", ""):
                changes.append(f"type {column.get('dataType') or 'unknown'} → {current.get('dataType') or 'unknown'}")
            if column.get("nullable", True) != (current.get("nullable") is not False):
                changes.append(f"nullable {column.get('nullable', True)} → {current.get('nullable', True)}")
            if changes and (scoped or affected):
                issues.append({"kind": "changed_column", "severity": "breaking", "table": expected["name"],
                               "column": column["name"], "nodeIds": affected, "acknowledge": True,
                               "message": f"Referenced column {expected['name']}.{column['name']} changed ({'; '.join(changes)}). Review filters and calculations before accepting it."})
    live_relationships = {relationship["id"]: relationship for relationship in catalog.get("relationships", [])}
    namespace = catalog.get("namespace", "")
    for key, expected in prior.items():
        live = live_relationships.get(key)
        if live is None and key not in used_edges:
            issues.append({"kind": "removed_relationship", "severity": "warning", "relationshipId": key,
                           "acknowledge": True,
                           "message": f"Foreign key {expected.get('name') or key} was removed from the source. No model connection used it."})
        elif live and used_edges.get(key) and signature(expected, namespace) != signature(live, namespace):
            issues.append({"kind": "changed_relationship", "severity": "breaking", "relationshipId": key,
                           "edgeIds": [edge["id"] for edge in used_edges[key]], "acknowledge": True,
                           "message": f"Foreign key {expected.get('name') or key} changed. Review the tables and every column pair before accepting it."})
    return issues


def source_issues(catalog, definition):
    """Report every missing reference rather than discarding the saved model."""
    refs = source_references(catalog, definition)
    drift = source_drift(catalog, definition, refs)
    removed_columns = {(issue.get("table"), issue.get("column")) for issue in drift
                       if issue.get("kind") == "removed_column" and issue.get("severity") == "breaking"}
    # The contract-backed removal issue carries impact and acknowledgement context;
    # do not repeat the older generic missing-reference report for the same column.
    issues = [issue for issue in refs.issues if not (
        issue.get("kind") == "missing_column"
        and (issue.get("table"), issue.get("column")) in removed_columns)]
    return issues + drift
