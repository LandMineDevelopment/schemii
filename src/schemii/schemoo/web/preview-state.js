import { draftExplore, exposedFields, sameDocument } from "./model-state.js";
import { nodeColumns } from "./model-columns.js";

export const PREVIEW_OUTPUT_LIMIT = 64;

export function previewGraphStatus({ issues, cycles, notice, ready, objects }) {
  if (issues) return `${issues} source ${issues === 1 ? "change needs" : "changes need"} review`;
  if (cycles) return `${cycles} ${cycles === 1 ? "connection belongs" : "connections belong"} to cycles · resolve before running`;
  if (notice) return notice;
  if (!ready) return "Check Explore for preview requirements";
  return `${objects} object${objects === 1 ? "" : "s"} · cycle-free model`;
}

/** Snapshot a table's exposed columns as ordinary outputs, never a SELECT * rule. */
export function tablePreviewAdditions(draft, catalog, table) {
  const node = draft.nodes.find(item => item.id === table);
  const exposed = new Set(exposedFields(draft, catalog).filter(field => field.table === table).map(field => field.column));
  const selected = new Set(draft.fields.filter(field => field.table === table && (!field.aggregate || field.aggregate === "none")).map(field => field.column));
  const columns = node ? nodeColumns(draft, catalog, node).filter(column => exposed.has(column.name)) : [];
  const fields = columns.filter(column => !selected.has(column.name)).map(column => ({ table, column: column.name, aggregate: "none" }));
  const remaining = Math.max(0, PREVIEW_OUTPUT_LIMIT - draft.fields.length);
  return { fields, total: columns.length, remaining, canAdd: fields.length > 0 && fields.length <= remaining };
}

export const previewState = draft => structuredClone(draftExplore(draft));
export const samePreview = sameDocument;

// The open draft already owns the reconciled source. Only output choices
// and selections can be pruned here. Keep missing tables, roots, obsolete
// alternatives and report predicates visible for explicit repair.
export function reconcilePreview(explore, draft, catalog) {
  const next = previewState({ ...draftExplore(draft), ...explore });
  const nodes = new Map(draft.nodes.map(node => [node.id, node]));
  const tables = new Map(catalog.tables.map(table => [table.name, table]));
  const exposure = draft.exposedFields && new Set(draft.exposedFields.map(f => JSON.stringify([f.table, f.column])));
  const columns = new Map();
  next.fields = next.fields.filter(field => {
    const node = nodes.get(field.table);
    if (!node || (exposure && !exposure.has(JSON.stringify([field.table, field.column])))) return false;
    if (!node.derivation && !tables.has(node.table)) return true;
    if (!columns.has(node)) columns.set(node, new Set(nodeColumns(draft, catalog, node).map(c => c.name)));
    return columns.get(node).has(field.column);
  });
  const scopes = new Set(draft.scopes.map(scope => scope.id));
  next.selections = Object.fromEntries(Object.entries(next.selections || {}).filter(([id]) => scopes.has(id)));
  return { explore: next, removedOutputs: (explore.fields || []).length - next.fields.length,
    changed: !samePreview(explore, next) };
}
