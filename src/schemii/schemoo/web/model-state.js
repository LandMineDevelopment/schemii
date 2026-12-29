import { nodeColumns } from "./model-columns.js";
// Persist semantic rules separately from presentation and ad-hoc exploration.
// A null allowlist is the existing unrestricted model contract, not a selection
// of preview outputs. Resolve it only when an author starts restricting fields.
export function exposedFields(draft, catalog) {
  if (draft.exposedFields != null) return draft.exposedFields;
  return draft.nodes.flatMap(node => nodeColumns(draft, catalog, node).map(column => ({
    table: node.id, column: column.name, aggregate: "none",
  })));
}

export function setFieldExposure(draft, catalog, table, column, enabled) {
  const node = draft.nodes.find(node => node.id === table);
  if (!nodeColumns(draft, catalog, node).some(field => field.name === column)) {
    throw new Error("This source column no longer exists.");
  }
  const fields = exposedFields(draft, catalog);
  const matches = field => field.table === table && field.column === column;
  draft.exposedFields = fields.filter(field => !matches(field));
  if (enabled) draft.exposedFields.push({ table, column, aggregate: "none" });
  if (!enabled) draft.fields = (draft.fields || []).filter(field => !matches(field));
  // Report predicates are intentional restrictions. Never silently remove one;
  // the server reports a hidden-filter conflict until the author resolves it.
}

export function inheritAliasExposure(draft, sourceId, aliasId) {
  if (draft.exposedFields == null) return;
  const existing = new Set(draft.exposedFields.filter(field => field.table === aliasId).map(field => field.column));
  const inherited = draft.exposedFields.filter(field => field.table === sourceId && !existing.has(field.column))
    .map(field => ({ table: aliasId, column: field.column, aggregate: "none" }));
  draft.exposedFields.push(...inherited);
}

// Upgrade the older canvas-selection authoring model without changing its
// visible choices. Callers keep this as an unsaved definition edit until Save.
export function initializeExposureFromPreview(draft) {
  if (draft.exposedFields != null) return false;
  const unique = new Map((draft.fields || []).map(field => [JSON.stringify([field.table, field.column]),
    { table: field.table, column: field.column, aggregate: "none" }]));
  draft.exposedFields = [...unique.values()];
  return true;
}

export function draftDefinition(draft) {
  return { root: draft.defaultRoot ?? draft.root, nodes: draft.nodes.map(({ x, y, ...node }) => node),
    edges: draft.edges, scopes: draft.scopes,
    ...(draft.measures !== undefined ? { measures: draft.measures } : {}),
    ...(draft.calculations !== undefined ? { calculations: draft.calculations } : {}),
    ...(draft.sourceContract !== undefined ? { sourceContract: draft.sourceContract } : {}),
    ...(draft.exposedFields !== undefined ? { exposedFields: draft.exposedFields } : {}) };
}

export function draftLayout(draft) {
  return { positions: draft.nodes.filter(n => Number.isFinite(n.x) && Number.isFinite(n.y)).map(({ id, x, y }) => ({ id, x, y })) };
}

// A PUT replacing a pinned query must explicitly clear its binding. Keep
// legacy reads and new inline queries free of an extra null property.
export function draftExplore(draft, previous) {
  return { root: draft.root, fields: draft.fields, selections: draft.selections, reportFilters: draft.reportFilters,
    limit: draft.limit || 100, ...(draft.measure || previous?.measure ? { measure: draft.measure || null } : {}) };
}

export function splitDraft(draft) {
  return { definition: draftDefinition(draft), layout: draftLayout(draft), explore: draftExplore(draft) };
}

// Legacy previews may omit the root or store an empty one.
function savedExplore(model) {
  const explore = model.explore || {};
  return draftExplore({ ...explore, root: explore.root || (explore.measure ? "" : model.definition.root),
    fields: explore.fields || [], selections: explore.selections || {}, reportFilters: explore.reportFilters || [] });
}

export function joinModel(model) {
  const positions = new Map((model.layout?.positions || []).map(p => [p.id, p]));
  return structuredClone({ ...model.definition, ...savedExplore(model), defaultRoot: model.definition.root,
    nodes: model.definition.nodes.map(n => ({ ...n, ...(positions.has(n.id) ? { x: positions.get(n.id).x, y: positions.get(n.id).y } : {}) })),
  });
}

// Model documents contain JSON data. Ignore object key order and omitted
// optional properties, but preserve array order and scalar types.
export function sameDocument(a, b) {
  if (a === b) return true;
  if (!a || !b || typeof a !== "object" || typeof b !== "object") return false;
  if (Array.isArray(a)) {
    return Array.isArray(b) && a.length === b.length && a.every((item, i) => sameDocument(item, b[i]));
  }
  if (Array.isArray(b)) return false;
  for (const key of Object.keys(a)) {
    if (a[key] !== undefined && (!Object.hasOwn(b, key) || !sameDocument(a[key], b[key]))) return false;
  }
  for (const key of Object.keys(b)) {
    if (b[key] !== undefined && (!Object.hasOwn(a, key) || a[key] === undefined)) return false;
  }
  return true;
}

export function layoutChanged(draft, initialLayout) {
  let index = 0;
  for (const { id, x, y } of draft.nodes) {
    if (!Number.isFinite(x) || !Number.isFinite(y)) continue;
    const saved = initialLayout?.positions?.[index++];
    if (!saved || saved.id !== id || saved.x !== x || saved.y !== y) return true;
  }
  return index !== initialLayout?.positions?.length;
}

export function exploreChanged(model, draft) {
  return !sameDocument(draftExplore(draft), savedExplore(model));
}

export function changedParts(model, draft, name, initialLayout = model.layout) {
  return {
    definition: name !== model.name || !sameDocument(draftDefinition(draft), model.definition),
    layout: layoutChanged(draft, initialLayout),
    explore: exploreChanged(model, draft),
  };
}
