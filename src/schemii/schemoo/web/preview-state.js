import { draftExplore, exposedFields, sameDocument } from "./model-state.js";
import { nodeColumns } from "./model-columns.js";
import { bindMeasure, fieldKey, measureIndex } from "./measure-choices.js";

export const PREVIEW_OUTPUT_LIMIT = 64;

export { fieldKey };

// A measure always occupies the last output. Keep incompatible saved choices
// available for review, but never send them as a different query.
export function previewOutputs(draft, model) {
  const pin = draft.measure;
  if (!pin) return { limit: PREVIEW_OUTPUT_LIMIT, allows: () => true };
  const index = measureIndex(model.definition);
  const selected = index.get(pin.id);
  const binding = selected && bindMeasure(index, selected);
  const problem = !selected ? "This measure is unavailable."
    : selected.visibility !== "visible" ? "This measure is hidden."
    : pin.modelRevision !== model.revision ? `This measure uses revision ${pin.modelRevision}. The model is now at revision ${model.revision}.`
    : binding.issue || "";
  const measure = problem ? null : binding.measure;
  const allowed = new Set(measure?.dimensions?.map(fieldKey));
  const allows = field => (!field.aggregate || field.aggregate === "none") && allowed.has(fieldKey(field));
  // The filtered relation must fit each distinct input before aggregation.
  const limit = PREVIEW_OUTPUT_LIMIT - (binding?.components?.length ?? 1);
  const seen = new Set();
  const groups = draft.fields.filter(field => {
    const key = fieldKey(field);
    if (!allows(field) || seen.has(key) || seen.size >= limit) return false;
    seen.add(key);
    return true;
  });
  const wrongRoot = measure && draft.root && draft.root !== measure.input.table;
  const issue = problem ? `${problem} Choose a saved measure again or switch to inline fields.`
    : wrongRoot ? "Choose the measure again to start from its fact table."
    : draft.fields.length > limit ? `Choose up to ${limit} grouping fields.`
    : groups.length !== draft.fields.length
      ? "Remove incompatible or duplicate grouping fields before previewing." : "";
  return { measure, limit, allows, groups, issue, stale: !measure, reselect: !measure || wrongRoot };
}

export function measurePlanIssue(draft, plan) {
  const pin = draft.measure;
  if (!pin && !plan?.measure) return "";
  const mismatch = "The returned plan does not match this measure. Reload the model before running.";
  const result = plan?.measure;
  if (!pin || pin.id !== result?.id || pin.modelRevision !== result.modelRevision
    || result.outputIndex !== draft.fields.length || !result.grain || !Array.isArray(result.effectiveScopes)) return mismatch;
  const index = measureIndex(draft);
  const item = index.get(pin.id);
  if (item?.visibility !== "visible" || result.label !== item.label || result.aggregate !== item.aggregate) return mismatch;
  if (item.aggregate) return result.calculation ? mismatch : "";
  const { measure, components } = bindMeasure(index, item);
  const { operation, numeratorId, denominatorId, denominatorGrain, filterScope } = item;
  if (!measure || !sameDocument(result.calculation, { operation, numeratorId, denominatorId, denominatorGrain, filterScope })
    || !sameDocument(result.componentIds, components.map(entry => entry.id))
    || !sameDocument(result.dimensions, measure.dimensions) || result.grain.table !== measure.input.table
    || result.grain.keyCount !== measure.factKey.length || result.units !== item.units
    || result.displayFormat !== item.displayFormat) return mismatch;
  return "";
}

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
  const next = previewState({ ...draftExplore(draft), ...explore, measure: explore.measure });
  // Never turn a missing grouping into an ungrouped total, or rebind a
  // stale saved preview while opening it.
  if (next.measure) return { explore: next, removedOutputs: 0, changed: false };
  const nodes = new Map(draft.nodes.map(node => [node.id, node]));
  const tables = new Map(catalog.tables.map(table => [table.name, table]));
  const exposure = draft.exposedFields && new Set(draft.exposedFields.map(fieldKey));
  const columns = new Map();
  next.fields = next.fields.filter(field => {
    const node = nodes.get(field.table);
    if (!node || (exposure && !exposure.has(fieldKey(field)))) return false;
    if (!node.derivation && !tables.has(node.table)) return true;
    if (!columns.has(node)) columns.set(node, new Set(nodeColumns(draft, catalog, node).map(c => c.name)));
    return columns.get(node).has(field.column);
  });
  const scopes = new Set(draft.scopes.map(scope => scope.id));
  next.selections = Object.fromEntries(Object.entries(next.selections || {}).filter(([id]) => scopes.has(id)));
  return { explore: next, removedOutputs: (explore.fields || []).length - next.fields.length,
    changed: !samePreview(draftExplore(explore), next) };
}
