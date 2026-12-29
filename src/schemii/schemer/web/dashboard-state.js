import { timeAnalysisErrors } from './time-analysis.js';
import { availableFields } from './report-state.js';
import { aggregateChoices } from '#model/model-columns.js';

export const TILE_TYPES = [['detail', 'Detail report'], ['aggregate', 'Aggregation report'], ['bar', 'Bar chart'], ['line', 'Line chart'], ['donut', 'Donut chart'], ['kpi', 'KPI']];
export const fieldKey = field => JSON.stringify([field.table, field.column]);
export const drillSourceCount = tile => new Set([...tile.dimensions, ...tile.measures, ...(tile.detailFields || [])].map(fieldKey)).size;
export const kpiGuidance = 'For a KPI, aggregate one source field. To show each group, switch to an aggregation report.';
export function isKpiMeasure(tile) {
  const aggregate = tile.measures[0]?.aggregate;
  return !tile.dimensions.length && tile.measures.length === 1 && !!aggregate && aggregate !== 'none';
}
export function needsTileRepair(tile) {
  return (tile.kind === 'kpi' && !isKpiMeasure(tile)) || drillSourceCount(tile) > 64;
}
export function newTile() {
  return { id: crypto.randomUUID(), title: '', kind: 'bar', dimensions: [], measures: [], detailFields: [], reportFilters: [], limit: 100 };
}
export function tileErrors(tile, model, catalog) {
  const errors = [];
  if (!tile.title.trim()) errors.push('Name this tile.');
  if (tile.kind === 'detail' && !tile.detailFields?.length) errors.push('Choose at least one detail column.');
  if (tile.kind === 'kpi' && !isKpiMeasure(tile)) errors.push(kpiGuidance);
  if (!['detail', 'kpi'].includes(tile.kind) && !tile.measures.length) errors.push('Choose at least one measure.');
  if (['bar', 'line', 'donut'].includes(tile.kind) && !tile.dimensions.length) errors.push('Choose at least one dimension for this chart.');
  if (tile.kind === 'donut' && tile.measures.length > 1) errors.push('Choose one measure for this view.');
  if (tile.dimensions.length + tile.measures.length > 64 || tile.detailFields?.length > 64) errors.push('Choose no more than 64 output columns.');
  else if (drillSourceCount(tile) > 64) errors.push('Tile and drill columns together can use at most 64 distinct source fields.');
  return [...errors, ...timeAnalysisErrors(tile, model, catalog)];
}
export function dashboardUpdate(dashboard, patch = {}) {
  return { name: dashboard.name, modelId: dashboard.modelId, modelRevision: dashboard.modelRevision,
    optionalFilters: structuredClone(dashboard.optionalFilters || []), selections: structuredClone(dashboard.selections),
    tiles: structuredClone(dashboard.tiles), expectedRevision: dashboard.revision, ...patch };
}
// A refreshed context may already be newer than the model the author saw.
export function modelRevisionPatch(dashboard, displayed, context, selections) {
  const { dashboard: current, model } = context;
  if (current.id !== dashboard.id || current.revision !== dashboard.revision ||
      model.id !== displayed.id || model.revision !== displayed.revision) {
    throw new Error('The dashboard or model changed. Refresh before updating.');
  }
  const eligible = new Set(model.definition.scopes.filter(scope => scope.requirement === 'optional').map(scope => scope.id));
  const optionalFilters = (dashboard.optionalFilters || []).filter(id => eligible.has(id));
  return { modelRevision: model.revision, optionalFilters, selections };
}

export function markSelection(tile, row, measureIndex) {
  return { dimensions: tile.dimensions.map((field, index) => ({ table: field.table, column: field.column, value: row[index] })), measureIndex };
}
export function fieldChoices(model, catalog, mode) {
  const draft = { ...model.definition, fields: [] };
  return availableFields(draft, catalog).filter(field => mode === 'raw'
    || aggregateChoices(draft, catalog, field).some(([value]) => value !== 'none')
    || (mode === 'measure' && model.definition.nodes.find(n => n.id === field.table)?.derivation?.kind === 'aggregate'));
}
