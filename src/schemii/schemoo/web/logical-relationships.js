import { comparableColumns } from "./model-columns.js";

export function validateLogicalRelationship(edge, draft, catalog) {
  const columns = {};
  for (const side of ["source", "target"]) {
    const node = draft.nodes.find(node => node.id === edge[side] && !node.derivation);
    const table = node && catalog.tables.find(table => table.name === node.table);
    columns[side] = table?.columns.find(column => column.name === edge[`${side}Column`]);
    if (!columns[side]) {
      return `Choose an available ${side} object and column.`;
    }
  }
  if (draft.edges.some(other => other.id !== edge.id && other.kind === "logical" && (
    (other.source === edge.source && other.target === edge.target && other.sourceColumn === edge.sourceColumn && other.targetColumn === edge.targetColumn) ||
    (other.source === edge.target && other.target === edge.source && other.sourceColumn === edge.targetColumn && other.targetColumn === edge.sourceColumn)
  ))) return "This logical relationship already exists. Edit the existing connection.";
  if (!comparableColumns(columns.source, columns.target)) return "Connection columns must have comparable types without casts.";
  return "";
}
