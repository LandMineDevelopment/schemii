import { computedKinds, matchesSavedTrend, timeAnalysisErrors, timeBindingIssue } from './time-analysis.js';
import { availableFields } from './report-state.js';
import { bindMeasure, fieldKey, measureIndex } from '#model/measure-choices.js';
import { aggregateChoices, isNumericColumn, resolveField } from '#model/model-columns.js';
import { comparisonError } from './kpi-comparison.js';
import { pivotAdditivity, pivotMatrix, pivotSettings, validPivotFields } from './pivot-matrix.js';

export const TILE_TYPES = [['detail', 'Detail report'], ['aggregate', 'Aggregation report'], ['pivot', 'Pivot table'], ['bar', 'Bar chart'], ['line', 'Line chart'], ['donut', 'Donut chart'], ['kpi', 'KPI']];
export { fieldKey };
const aggregates = new Set(['count', 'count_distinct', 'sum', 'avg', 'min', 'max']);
export function visibleMeasures(model) {
  const { measures = [], calculations = [] } = model.definition;
  const base = measures.filter(item => item.visibility === 'visible' && item.input && aggregates.has(item.aggregate));
  const index = measureIndex({ measures: base, calculations });
  const choices = [...base];
  for (const item of calculations) {
    if (item.visibility !== 'visible') continue;
    const { measure, components, width } = bindMeasure(index, item);
    if (measure) choices.push({ ...measure, components, width });
  }
  return choices;
}
export function savedMeasure(tile, model) {
  if (tile.measure && model && tile.measure.modelRevision === model.revision) {
    return visibleMeasures(model).find(item => item.id === tile.measure.id);
  }
}
export function pivotMeasure(measure) {
  return !!measure?.additivity && measure.additivity === pivotAdditivity(measure.aggregate)
    && !measure.operation && !measure.components && new Set(measure.dimensions?.map(fieldKey)).size >= 2;
}
function pivotErrors(tile, measure) {
  const errors = [];
  if (!pivotMeasure(measure)) errors.push('Choose a saved sum, count, average or distinct count with at least two compatible dimensions.');
  const settings = pivotSettings(tile.pivot);
  if (!settings) errors.push('Review the pivot levels and totals.');
  else if (!validPivotFields(tile.dimensions, settings)) errors.push('Choose a different field for each row and column level.');
  if (tile.timeAnalysis || tile.comparison || tile.measures?.length) {
    errors.push('Pivot tables use one saved measure without time analysis, comparisons or inline fields.');
  }
  return errors;
}
export function drillSourceCount(tile, measure) {
  const sources = [...tile.dimensions, ...(tile.measures || []), ...(tile.detailFields || [])];
  if (measure) for (const component of measure.components || [measure]) sources.push(component.input);
  return new Set(sources.map(fieldKey)).size;
}
// Reserve the widest intermediate projection, including group and total values.
export const dimensionLimit = (measure, time) => 64 - (measure?.width ?? 1) - computedKinds(time).length;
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
export function resultMeasureCount(tile, result) {
  const { plan, columns } = result;
  if (tile.kind === 'detail' || plan?.drill) return 0;
  if (tile.kind === 'pivot') return pivotMatrix(tile, result) ? 1 : 0;
  if (plan?.pivot) return 0;
  if (tile.measures?.length) return tile.measure || plan?.measure || plan?.drillComponents !== undefined ? 0 : tile.measures.length;
  const labels = plan?.outputLabels, index = tile.dimensions.length;
  const kinds = computedKinds(tile.timeAnalysis);
  if (!Array.isArray(labels) || labels.length !== index + 1 + kinds.length || labels.length > 64
    || columns.length !== labels.length || !labels.every(label => typeof label === 'string' && label.trim())
    || !matchesSavedTrend(tile, plan, kinds)) return 0;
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
  if (tile.measure && (!measure || incompatibleDimensions(tile, measure) || timeBindingIssue(tile, measure)
    || tile.dimensions.length > dimensionLimit(measure, tile.timeAnalysis))) return true;
  if (tile.kind === 'pivot' && pivotErrors(tile, measure).length) return true;
  return (tile.kind === 'kpi' && !isKpiMeasure(tile)) || drillSourceCount(tile, measure) > 64;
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
  const pivot = tile.kind === 'pivot';
  if (pivot) errors.push(...pivotErrors(tile, measure));
  if (tile.measure) {
    if (!measure && !pivot) errors.push('Choose a saved measure again or switch to inline fields.');
    if (measure) {
      if (incompatibleDimensions(tile, measure)) {
        errors.push(pivot ? 'Replace incompatible row or column fields.' : 'Remove incompatible dimensions or choose another measure.');
      }
      if (chart && ['min', 'max'].includes(measure.aggregate) && !isNumericColumn(measure.input)) {
        errors.push('Choose a numeric measure for this chart or switch to an aggregation report.');
      }
    }
    if (!pivot && (tile.kind === 'detail' || tile.measures?.length)) {
      errors.push('Saved measures cannot be combined with detail reports or inline measures.');
    }
  }
  if (tile.kind === 'detail' && !tile.detailFields?.length) errors.push('Choose at least one detail column.');
  if (tile.kind === 'kpi' && !isKpiMeasure(tile)) errors.push(kpiGuidance);
  if (tile.comparison && !pivot) {
    const issue = comparisonError(tile.comparison);
    if (issue) errors.push(issue);
    const field = measure || tile.measures?.[0];
    if (['min', 'max'].includes(field?.aggregate)
        && !isNumericColumn(measure?.input || resolveField(model.definition, catalog, field).column)) {
      errors.push('Choose a numeric measure or turn off the KPI comparison.');
    }
  }
  if (!['detail', 'kpi', 'pivot'].includes(tile.kind) && !count) errors.push('Choose at least one measure.');
  if (chart && !tile.dimensions.length) errors.push(measure && !measure.dimensions?.length
    ? 'This measure has no compatible dimensions. Choose a KPI or an aggregation report.'
    : 'Choose at least one dimension for this chart.');
  if (tile.kind === 'donut' && count > 1) errors.push('Choose one measure for this view.');
  const limit = dimensionLimit(measure, tile.timeAnalysis);
  if (tile.dimensions.length + count > 64 || tile.detailFields?.length > 64) errors.push('Choose no more than 64 output columns.');
  else if (measure && tile.dimensions.length > limit) errors.push(tile.timeAnalysis
    ? `Use up to ${limit} dimensions with these date options to stay within 64 output columns.`
    : `This calculation allows up to ${limit} dimensions.`);
  else if (drillSourceCount(tile, measure) > 64) errors.push('Tile and drill columns together can use at most 64 distinct source fields.');
  if (!pivot && (!tile.measure || measure)) errors.push(...timeAnalysisErrors(tile, model, catalog, measure));
  return errors;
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
