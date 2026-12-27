/** Legacy FK documents and authored logical connections have a single pair. */
export function columnPairs(relation) {
  if (!relation) return [];
  const pairs = relation.pairs ?? [relation];
  if (!Array.isArray(pairs) || pairs.some(pair => !pair?.sourceColumn || !pair.targetColumn)) return [];
  return pairs.map(({ sourceColumn, targetColumn }) => ({ sourceColumn, targetColumn }));
}

export function relationshipContract(relation, namespace) {
  const { id, name = "", sourceTable, targetTable } = relation;
  return { id, name, sourceNamespace: relation.sourceNamespace ?? namespace, sourceTable,
    targetNamespace: relation.targetNamespace ?? namespace, targetTable, pairs: columnPairs(relation) };
}

/** A saved edge chooses occurrences. Only the current catalog supplies FK columns. */
export function edgeRelationship(edge, catalog, source, target) {
  if (edge.kind === "logical") return { sourceColumn: edge.sourceColumn, targetColumn: edge.targetColumn };
  const relation = catalog.relationships.find(item => item.id === edge.relationshipId);
  if (!relation || source?.derivation || target?.derivation
    || source?.table !== relation.sourceTable || target?.table !== relation.targetTable
    || (relation.sourceNamespace ?? catalog.namespace) !== catalog.namespace
    || (relation.targetNamespace ?? catalog.namespace) !== catalog.namespace) return;
  return relation;
}

export function mappingLabel(source, target, pairs, reverse = false) {
  if (!pairs.length) return `${source} → ${target} · Missing foreign key`;
  return pairs.map(({ sourceColumn, targetColumn }) => reverse
    ? `${target}.${targetColumn} → ${source}.${sourceColumn}`
    : `${source}.${sourceColumn} → ${target}.${targetColumn}`).join(" · ");
}

// Parallel references would introduce a cycle between the same two occurrences.
export function needsRole(edge, edges) {
  return edge.kind !== "logical" && (edge.source === edge.target || edges.some(other =>
    other !== edge && other.kind !== "logical" && (
      (other.source === edge.source && other.target === edge.target) ||
      (other.source === edge.target && other.target === edge.source)
    )));
}
