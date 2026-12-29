import { timeAnalysisErrors } from './time-analysis.js';
import { availableFields } from './report-state.js';
import { aggregateChoices, isNumericColumn } from '#model/model-columns.js';

export const TILE_TYPES = [['detail', 'Detail report'], ['aggregate', 'Aggregation report'], ['bar', 'Bar chart'], ['line', 'Line chart'], ['donut', 'Donut chart'], ['kpi', 'KPI']];
export const fieldKey = field => JSON.stringify([field.table, field.column]);
const aggregates = new Set(['count', 'count_distinct', 'sum', 'avg', 'min', 'max']);
export function visibleMeasures(model) {
  const { measures = [], calculations = [] } = model.definition;
  const base = measures.filter(item => item.visibility === 'visible' && item.input && aggregates.has(item.aggregate));
  const resolved = new Map(base.map(item => [item.id, item]));
  const formulas = new Map(calculations.filter(item => item.visibility === 'visible').map(item => [item.id, item]));
  // Schemoo validates the saved graph and its common fact and filter scopes.
  // Derive only the picker bindings here, never the value or drill choices.
  function resolve(id) {
    if (resolved.has(id)) return resolved.get(id);
    const item = formulas.get(id);
    if (!item) return;
    resolved.set(id, null); // A missing, hidden or cyclic operand invalidates its parents.
    const ratio = item.operation === 'ratio' && item.denominatorGrain === 'group';
    const share = item.operation === 'percent_of_total' && item.denominatorGrain === 'total'
      && item.numeratorId === item.denominatorId;
    if (!(ratio || share) || item.filterScope !== 'filtered') return;
    const left = resolve(item.numeratorId), right = resolve(item.denominatorId);
    if (!left || !right) return;
    const common = new Set(right.dimensions?.map(fieldKey));
    const components = [...new Set([...(left.components || [left]), ...(right.components || [right])])];
    const result = { ...item, components, requiredScopeIds: left.requiredScopeIds,
      dimensions: (left.dimensions || []).filter(field => common.has(fieldKey(field))) };
    resolved.set(id, result);
    return result;
  }
  return base.concat(Array.from(formulas.keys(), resolve).filter(Boolean));
}
export function savedMeasure(tile, model) {
  if (tile.measure && model && tile.measure.modelRevision === model.revision) {
    return visibleMeasures(model).find(item => item.id === tile.measure.id);
  }
}
export function drillSourceCount(tile, measure) {
  const sources = [...tile.dimensions, ...(tile.measures || []), ...(tile.detailFields || [])];
  if (measure) for (const component of measure.components || [measure]) sources.push(component.input);
  return new Set(sources.map(fieldKey)).size;
}
// The calculation query projects one input per base measure before aggregation,
// even for two different aggregates of the same physical column.
export const dimensionLimit = measure => 64 - (measure?.components?.length || 1);
function incompatibleDimensions(tile, measure) {
  const allowed = new Set(measure.dimensions?.map(fieldKey));
  return tile.dimensions.some(field => !allowed.has(fieldKey(field)) || (field.aggregate && field.aggregate !== 'none'));
}
const measureCount = tile => (tile.measures?.length || 0) + Number(!!tile.measure);
function validDrillComponents(plan) {
  const choices = plan.drillComponents;
  if (choices === undefined) return !plan.measure?.calculation || !plan.drillAvailable;
  if (plan.measure?.aggregate || !Array.isArray(choices) || !choices.length) return false;
  const indices = new Set();
  for (const choice of choices) {
    if (!Number.isSafeInteger(choice?.componentIndex) || choice.componentIndex < 0
      || choice.componentIndex >= choices.length || indices.has(choice.componentIndex)
      || typeof choice.role !== 'string' || !choice.role.trim() || typeof choice.label !== 'string' || !choice.label.trim()
      || !['group', 'total'].includes(choice.grain)) return false;
    indices.add(choice.componentIndex);
  }
  return true;
}
// Each calculation supplies both sides, or one shared path when both inputs
// have the same grain and measure. A partial list must not enable a drill.
export function completeDrillRoles(components) {
  const branches = new Map(), leaves = new Set();
  for (const { role } of components) {
    let path = '';
    for (const side of role.split(' / ')) {
      if (!['Numerator', 'Denominator', 'Numerator and denominator'].includes(side)) return false;
      if (!branches.has(path)) branches.set(path, new Set());
      branches.get(path).add(side);
      path += '/' + side;
    }
    if (leaves.has(path)) return false;
    leaves.add(path);
  }
  for (const [path, sides] of branches) {
    if (leaves.has(path) || sides.size !== (sides.has('Numerator and denominator') ? 1 : 2)) return false;
  }
  return leaves.size > 0;
}
// A shared tile has neither the pin nor the input field. Only the execution's
// exact projection can establish one measure after the displayed dimensions.
export function resultMeasureCount(tile, { plan, columns }) {
  if (tile.kind === 'detail' || plan?.drill) return 0;
  if (tile.measures?.length) return tile.measure || plan?.measure || plan?.drillComponents !== undefined ? 0 : tile.measures.length;
  const labels = plan?.outputLabels, index = tile.dimensions.length;
  if (tile.timeAnalysis || !Array.isArray(labels) || labels.length !== index + 1
    || columns.length !== labels.length || !labels.every(label => typeof label === 'string' && label.trim())) return 0;
  if (plan.measure && (plan.measure.id !== tile.measure?.id || plan.measure.modelRevision !== tile.measure?.modelRevision
    || plan.measure.outputIndex !== index)) return 0;
  return validDrillComponents(plan) ? 1 : 0;
}
export const kpiGuidance = 'For a KPI, choose one saved measure or aggregate one source field. To show each group, switch to an aggregation report.';
export function isKpiMeasure(tile, count = measureCount(tile)) {
  return !tile.dimensions.length && count === 1 && (!tile.measures?.length || aggregates.has(tile.measures[0].aggregate));
}
export function needsTileRepair(tile, model) {
  const measure = savedMeasure(tile, model);
  return (tile.measure && (!measure || incompatibleDimensions(tile, measure) || tile.dimensions.length > dimensionLimit(measure)))
    || (tile.kind === 'kpi' && !isKpiMeasure(tile)) || drillSourceCount(tile, measure) > 64;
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
      if (incompatibleDimensions(tile, measure)) {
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
  else if (measure && tile.dimensions.length > dimensionLimit(measure)) errors.push(`This calculation allows up to ${dimensionLimit(measure)} dimensions.`);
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
