import { exposedFields } from '#model/model-state.js';
import { fieldLabel } from '#model/model-columns.js';
import { serializeCsv } from '#common/csv.js';

export function reportDraft(model, explore = model.explore) {
  return structuredClone({ ...model.definition, fields: explore?.fields || [],
    selections: explore?.selections || {}, reportFilters: explore?.reportFilters || [],
    root: model.definition.root, limit: explore?.limit || 100 });
}
export function reportExplore(draft) {
  return structuredClone({ root: draft.root, fields: draft.fields, selections: draft.selections,
    reportFilters: draft.reportFilters, limit: draft.limit });
}
export function availableFields(draft, catalog, search = '') {
  const needle = search.trim().toLocaleLowerCase();
  return exposedFields(draft, catalog).map(field => ({ ...field, label: fieldLabel(draft, catalog, field) }))
    .filter(field => field.label.toLocaleLowerCase().includes(needle));
}
export function csvContent(result) {
  return serializeCsv(result.columns.map(column => column.name), result.rows);
}
