import { columnPairs, edgeRelationship, relationshipContract } from "./relationships.js";
import { sameDocument } from "./model-state.js";
import { nodeColumns, resolveField, sameEquality } from "./model-columns.js";

export function summaryTargets(draft, catalog, source, target, key) {
  const { column } = resolveField(draft, catalog, { table: source, column: key });
  const destination = draft.nodes.find(node => node.id === target && !node.derivation);
  return nodeColumns(draft, catalog, destination).filter(candidate => sameEquality(column, candidate));
}

/** Never suggest a join using a changed definition before the author accepts it. */
export function summaryRelationship(draft, catalog, edge, source, target) {
  const relation = edgeRelationship(edge, catalog, source, target);
  if (!relation || edge.kind === "logical") return relation;
  const saved = draft.sourceContract?.relationships.find(item => item.id === edge.relationshipId);
  if (saved && !sameDocument(relationshipContract(saved, catalog.namespace), relationshipContract(relation, catalog.namespace))) return;
  return relation;
}

/** Suggest only an unambiguous existing FK mapping; never guess a model role. */
export function suggestSummaryConnection(draft, catalog, source, target) {
  const node = draft.nodes.find(n => n.id === source);
  const matches = (key, value) => summaryTargets(draft, catalog, source, target, key).some(column => column.name === value);
  if (source === target) {
    const keys = catalog.tables.find(t => t.name === node?.table)?.primaryKey || [];
    if (!keys.every(key => matches(key, key))) return [];
    return keys.map(column => ({source: column, target: column}));
  }
  const candidates = draft.edges.filter(e => e.kind !== "logical" && e.source === source && e.target === target);
  const choices = candidates.length === 1 ? candidates : candidates.filter(e => e.enabled);
  if (choices.length !== 1) return [];
  const destination = draft.nodes.find(n => n.id === target);
  const pairs = columnPairs(summaryRelationship(draft, catalog, choices[0], node, destination));
  // A summary requires a distinct grouping column for every mapping.
  if (new Set(pairs.map(pair => pair.sourceColumn)).size !== pairs.length) return [];
  if (!pairs.every(pair => matches(pair.sourceColumn, pair.targetColumn))) return [];
  return pairs.map(({ sourceColumn, targetColumn }) => ({ source: sourceColumn, target: targetColumn }));
}
