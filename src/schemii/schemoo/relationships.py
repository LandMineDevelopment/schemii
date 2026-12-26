"""Ordered, visible foreign keys for the editor and the semantic planner."""

from collections import Counter
import hashlib
import json

from schemii.common.backends.schema import SchemaColumn, SchemaObject


def column_pairs(relation: dict) -> tuple[tuple[str, str], ...]:
    """Existing single-column contracts and logical edges use the scalar form."""
    pairs = relation.get("pairs")
    if pairs is None:
        return ((relation["sourceColumn"], relation["targetColumn"]),)
    return tuple((pair["sourceColumn"], pair["targetColumn"]) for pair in pairs)


def lookup_parent(relationships: list[dict], table: str, column: str) -> tuple[str, str] | None:
    """A single value may follow only one whole, unambiguous reference."""
    target = None
    for relation in relationships:
        if relation["sourceTable"] != table:
            continue
        pairs = column_pairs(relation)
        if any(child == column for child, _ in pairs):
            if target is not None or len(pairs) != 1:
                return None
            target = relation["targetTable"], pairs[0][1]
    return target


def signature(relation: dict, namespace: str) -> tuple:
    """A legacy contract is always relative to its model's bound namespace."""
    return (
        relation.get("sourceNamespace") or namespace, relation["sourceTable"],
        relation.get("targetNamespace") or namespace, relation["targetTable"],
        column_pairs(relation), relation.get("name") or "",
    )


def baseline(relation: dict, namespace: str) -> dict:
    return _document(relation["id"], signature(relation, namespace))


def _document(key: str, identity: tuple) -> dict:
    source_ns, source, target_ns, target, pairs, name = identity
    return {
        "id": key, "name": name,
        "sourceNamespace": source_ns, "sourceTable": source,
        "targetNamespace": target_ns, "targetTable": target,
        "pairs": [{"sourceColumn": child, "targetColumn": parent} for child, parent in pairs],
    }


def equality_key(column: SchemaColumn) -> tuple | None:
    """Private comparison facts for a visible column, never a portable ID."""
    if column.family == "unknown" or (column.family == "text" and column.collation_name is None):
        return None
    return column.family, column.collation_schema, column.collation_name


def _same_comparison(child: SchemaColumn, parent: SchemaColumn) -> bool:
    # A differently collated UNIQUE can contain two rows matching one parent.
    key = equality_key(child)
    return key is not None and key == equality_key(parent)


def project_relationships(
    live, visible: dict[str, dict[str, SchemaColumn]], relations: dict[str, SchemaObject],
    namespace: str,
) -> tuple[list[dict], frozenset[str]]:
    """Use only provider-proven references from this inspection.

    Providers resolve omitted parent names and validate comparison semantics.
    No model, submitted contract or visible label can fill a missing key part.
    """
    candidates = {}
    for rel in live.relationships:
        if (rel.source_namespace != namespace or rel.target_namespace != namespace
                or not rel.source_columns or not rel.target_columns):
            continue
        pairs = tuple(zip(rel.source_columns, rel.target_columns, strict=True))
        if not all(child in visible.get(rel.source_table, {}) and parent in visible.get(rel.target_table, {})
                   for child, parent in pairs):
            continue
        identity = (namespace, rel.source_table, namespace, rel.target_table, pairs, rel.name or "")
        # Coalesce identical constraints and preserve the old ID only when it
        # names a single relationship. Unnamed references have no stable label.
        legacy = f"{rel.source_table}:{rel.name}" if len(pairs) == 1 and rel.name else None
        candidates[identity] = legacy

    counts = Counter(candidates.values())
    columns = {name: {c.name: c for c in relations[name].columns if c.name in visible[name]}
               for name in visible}
    relationships, unique_sources = [], set()
    for identity, legacy in candidates.items():
        _, source, _, target, pairs, _ = identity
        if legacy and counts[legacy] == 1:
            key = hashlib.sha256(legacy.encode()).hexdigest()[:20]
        else:
            encoded = json.dumps(identity, separators=(",", ":")).encode()
            key = hashlib.sha256(encoded).hexdigest()
        relation = _document(key, identity)
        if len(pairs) == 1:
            relation.update(relation["pairs"][0])
        relationships.append(relation)

        table = relations[source]
        comparable = {
            child for child, parent in pairs
            if columns[source][child].nullable is False
            and _same_comparison(columns[source][child], columns[target][parent])
        }
        if any(k and k.validated and k.columns and comparable.issuperset(k.columns)
               for k in (table.primary_key, *table.unique_constraints)):
            unique_sources.add(key)
            relation["sourceUnique"] = True
    return relationships, frozenset(unique_sources)
