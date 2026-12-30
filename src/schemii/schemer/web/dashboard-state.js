import { timeAnalysisErrors } from './time-analysis.js';
import { availableFields } from './report-state.js';
import { aggregateChoices, isNumericColumn } from '#model/model-columns.js';

export const TILE_TYPES = [['detail', 'Detail report'], ['aggregate', 'Aggregation report'], ['bar', 'Bar chart'], ['line', 'Line chart'], ['donut', 'Donut chart'], ['kpi', 'KPI']];
export const fieldKey = field => JSON.stringify([field.table, field.column]);
const aggregates = new Set(['count', 'count_distinct', 'sum', 'avg', 'min', 'max']);
export function visibleMeasures(model) {
  return (model.definition.measures || []).filter(item => item.visibility === 'visible' && item.input && aggregates.has(item.aggregate));
}
export function savedMeasure(tile, model) {
  if (tile.measure && model && tile.measure.modelRevision === model.revision) {
    return visibleMeasures(model).find(item => item.id === tile.measure.id);
  }
}
export function drillSourceCount(tile, measure) {
  const sources = [...tile.dimensions, ...(tile.measures || []), ...(tile.detailFields || [])];
  if (measure) sources.push(measure.input);
  return new Set(sources.map(fieldKey)).size;
}
const measureCount = tile => (tile.measures?.length || 0) + Number(!!tile.measure);
// A shared tile has neither the pin nor the input field. Only the execution's
// exact projection can establish one measure after the displayed dimensions.
export function resultMeasureCount(tile, { plan, columns }) {
  if (tile.kind === 'detail') return 0;
  if (tile.measures?.length) return tile.measure ? 0 : tile.measures.length;
  const labels = plan?.outputLabels, index = tile.dimensions.length;
  if (tile.timeAnalysis || !Array.isArray(labels) || labels.length !== index + 1
    || columns.length !== labels.length || !labels.every(label => typeof label === 'string' && label.trim())) return 0;
  if (plan.measure && (plan.measure.id !== tile.measure?.id || plan.measure.modelRevision !== tile.measure?.modelRevision
    || plan.measure.outputIndex !== index)) return 0;
  return 1;
}
export const kpiGuidance = 'For a KPI, aggregate one source field. To show each group, switch to an aggregation report.';
export function isKpiMeasure(tile, count = measureCount(tile)) {
  return !tile.dimensions.length && count === 1 && (!tile.measures?.length || aggregates.has(tile.measures[0].aggregate));
}
export function needsTileRepair(tile, model) {
  const measure = savedMeasure(tile, model);
  // Editing another tile must preserve a current calculation, even when
  // its components are not among the base measures in the picker.
  const calculation = tile.measure && tile.measure.modelRevision === model?.revision
    && model.definition.calculations?.some(item => item.id === tile.measure.id && item.visibility === 'visible');
  return (tile.measure && !measure && !calculation) || (tile.kind === 'kpi' && !isKpiMeasure(tile)) || drillSourceCount(tile, measure) > 64;
}
export function newTile() {
  return { id: crypto.randomUUID(), title: '', kind: 'bar', dimensions: [], measures: [], detailFields: [], reportFilters: [], limit: 100 };
}
export function tileErrors(tile, model, catalog) {
  const errors = [];
  const count = measureCount(tile);
  const measure = savedMeasure(tile, model);
  const chart = ['bar', 'line', 'donut'].includes(tile.kind);
  if (!tile.title.trim()) errors.push('Name this tile.');
  if (tile.measure) {
    if (!measure) errors.push('Choose a saved measure again or switch to inline fields.');
    else {
      const allowed = new Set(measure.dimensions?.map(fieldKey));
      if (tile.dimensions.some(field => !allowed.has(fieldKey(field)) || (field.aggregate && field.aggregate !== 'none'))) {
        errors.push('Remove incompatible dimensions or choose another measure.');
      }
      if (chart && ['min', 'max'].includes(measure.aggregate) && !isNumericColumn(measure.input)) {
        errors.push('Choose a numeric measure for this chart or switch to an aggregation report.');
      }
    }
    if (tile.kind === 'detail' || tile.measures?.length || tile.timeAnalysis) {
      errors.push('Saved measures cannot be combined with detail reports, inline measures or time analysis.');
    }
  }
  if (tile.kind === 'detail' && !tile.detailFields?.length) errors.push('Choose at least one detail column.');
  if (tile.kind === 'kpi' && !isKpiMeasure(tile)) errors.push(kpiGuidance);
  if (!['detail', 'kpi'].includes(tile.kind) && !count) errors.push('Choose at least one measure.');
  if (chart && !tile.dimensions.length) errors.push(measure && !measure.dimensions?.length
    ? 'This measure has no compatible dimensions. Choose a KPI or an aggregation report.'
    : 'Choose at least one dimension for this chart.');
  if (tile.kind === 'donut' && count > 1) errors.push('Choose one measure for this view.');
  if (tile.dimensions.length + count > 64 || tile.detailFields?.length > 64) errors.push('Choose no more than 64 output columns.');
  else if (drillSourceCount(tile, measure) > 64) errors.push('Tile and drill columns together can use at most 64 distinct source fields.');
  return tile.measure ? errors : [...errors, ...timeAnalysisErrors(tile, model, catalog)];
}
export function dashboardUpdate(dashboard, patch = {}) {
  return { name: dashboard.name, modelId: dashboard.modelId, modelRevision: dashboard.modelRevision,
    optionalFilters: structuredClone(dashboard.optionalFilters || []), selections: structuredClone(dashboard.selections),
    tiles: structuredClone(dashboard.tiles), expectedRevision: dashboard.revision, ...patch };
}
// A refreshed context may already be newer than the model the author saw.
export function modelRevisionPatch(dashboard, displayed, context, selections) {
  const { dashboard: current, model } = context;
  if (current?.id !== dashboard.id || current.revision !== dashboard.revision ||
      model?.id !== displayed.id || model.revision !== displayed.revision) {
    throw new Error('The dashboard or model changed. Refresh before updating.');
  }
  return { modelRevision: model.revision, selections };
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
