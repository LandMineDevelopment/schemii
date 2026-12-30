import { isCalendarColumn, isNumericColumn, resolveField } from '#model/model-columns.js';
import { numericOutput } from '#model/measure-choices.js';
import { availableFields } from './report-state.js';

const sameField = (a, b) => a.table === b.table && a.column === b.column;

function isTimeField(field, model, catalog) {
  const { exposedFields } = model.definition;
  return (!exposedFields || exposedFields.some(item => sameField(item, field)))
    && isCalendarColumn(resolveField(model.definition, catalog, field).column);
}

// A designated date narrows the approved dimensions. It never adds a new one.
export function savedCalendarIssue(measure, field) {
  if (measure.operation) return 'Calculations cannot use calendar grouping. Choose a saved base measure.';
  if (!numericOutput(measure.input, measure.aggregate)) return 'Choose a numeric measure or count for time analysis.';
  if (measure.timeField && !measure.dimensions?.some(item => sameField(item, measure.timeField))) {
    return 'For calendar grouping, add the designated date to the measure’s compatible dimensions in Schemoo.';
  }
  if (!measure.dimensions?.some(item => sameField(item, field))) return 'Choose a date dimension allowed by this measure.';
  if (measure.timeField && !sameField(measure.timeField, field)) return 'Choose the time field specified by this measure.';
  return '';
}

export function runningTotalIssue(measure) {
  if (!measure || (measure.additivity === 'additive' && ['sum', 'count'].includes(measure.aggregate))) return '';
  return 'Running totals require a sum or count marked additive.';
}

export function timeBindingIssue(tile, measure) {
  const time = tile.timeAnalysis;
  if (!time) return '';
  if (['detail', 'kpi'].includes(tile.kind)) return 'Time analysis needs a grouped view.';
  if (!tile.dimensions.some(field => sameField(field, time))) return 'Choose a time dimension that is included in this view.';
  if (!measure) return '';
  return savedCalendarIssue(measure, time) || (time.runningTotal ? runningTotalIssue(measure) : '');
}

export function availableTimeDimensions(model, catalog) {
  const draft = { ...model.definition, fields: [] };
  return availableFields(draft, catalog).filter(field => isTimeField(field, model, catalog));
}

export function timeDimensions(tile, model, catalog, measure) {
  return tile.dimensions.filter(field => (!tile.measure || (measure && !savedCalendarIssue(measure, field)))
    && isTimeField(field, model, catalog));
}

export function selectTimeDimension(tile, field) {
  const selected = { table: field.table, column: field.column, aggregate: 'none' };
  const previous = tile.timeAnalysis && [tile.timeAnalysis.table, tile.timeAnalysis.column];
  const matches = (candidate, key) => key && candidate.table === key[0] && candidate.column === key[1];
  const previousIndex = tile.dimensions.findIndex(candidate => matches(candidate, previous));
  const selectedIndex = tile.dimensions.findIndex(candidate => matches(candidate, [selected.table, selected.column]));
  const dimensions = tile.dimensions.filter(candidate => !matches(candidate, previous) && !matches(candidate, [selected.table, selected.column]));
  const position = previousIndex >= 0 ? previousIndex : selectedIndex >= 0 ? selectedIndex : 0;
  dimensions.splice(Math.min(position, dimensions.length), 0, selected);
  tile.dimensions = dimensions;
  if (tile.timeAnalysis) {
    tile.timeAnalysis.table = selected.table;
    tile.timeAnalysis.column = selected.column;
  }
}

export function timeAnalysisErrors(tile, model, catalog, measure) {
  const time = tile.timeAnalysis;
  if (!time) return [];
  const issue = timeBindingIssue(tile, measure);
  if (issue) return [issue];
  const errors = [];
  if (!isTimeField(time, model, catalog)) errors.push('Choose a date or timestamp for calendar grouping.');
  if (!['day', 'week', 'month', 'year'].includes(time.granularity)) errors.push('Choose a calendar period.');
  if (!['monday', 'sunday'].includes(time.weekStart ?? 'monday')) errors.push('Choose Monday or Sunday as the start of the week.');
  if (!['none', 'previous_period', 'prior_year'].includes(time.comparison)) errors.push('Choose a comparison period.');
  if (typeof time.timezone !== 'string' || !time.timezone.trim()) errors.push('Enter a time zone.');
  else { try { new Intl.DateTimeFormat('en', { timeZone: time.timezone }); } catch { errors.push('Enter a valid time zone, such as UTC or America/New_York.'); } }
  if (measure) return errors;
  if (tile.measures.some(field => field.aggregate === 'none')) errors.push('Time analysis requires aggregated measures.');
  else if ((time.runningTotal || time.comparison !== 'none') && tile.measures.some(field =>
    !['count', 'count_distinct'].includes(field.aggregate) && !isNumericColumn(resolveField(model.definition, catalog, field).column))) {
    errors.push('Comparisons and running totals require numeric measures. Choose a count or a numeric field.');
  }
  return errors;
}

export function computedKinds(time) {
  const kinds = time && time.comparison !== 'none' ? ['comparison', 'change', 'percent_change'] : [];
  if (time?.runningTotal) kinds.push('running_total');
  return kinds;
}

// Readers see the period settings and output positions, but no measure pin.
export function matchesSavedTrend(tile, plan, kinds) {
  const time = tile.timeAnalysis;
  if (!time) return !plan.timeAnalysis && plan.timeDimensionIndex == null && !plan.computedOutputs?.length;
  if (!plan.timeAnalysis || plan.measure?.calculation || plan.drillComponents !== undefined
    || Boolean(tile.measure) !== Boolean(plan.measure)) return false;
  const index = tile.dimensions.findIndex(field => sameField(field, time));
  if (index < 0 || index !== plan.timeDimensionIndex) return false;
  const settings = ['table', 'column', 'granularity', 'timezone', 'weekStart', 'comparison', 'runningTotal'];
  if (settings.some(key => time[key] !== plan.timeAnalysis[key])) return false;
  const outputs = plan.computedOutputs;
  return Array.isArray(outputs) && outputs.length === kinds.length && kinds.every((kind, i) =>
    outputs[i]?.kind === kind && outputs[i].measureIndex === 0 && outputs[i].outputIndex === tile.dimensions.length + 1 + i);
}

// The query keeps base outputs first, then a computed block for each measure.
export function timeSeries(tile, metric = 'values', count = tile.measure ? 1 : tile.measures.length) {
  const offset = tile.dimensions.length;
  const kinds = computedKinds(tile.timeAnalysis);
  const selection = kinds.indexOf({ running: 'running_total', change: 'change', percent: 'percent_change' }[metric]);
  return Array.from({ length: count }).flatMap((_, index) => {
    const computed = offset + count + index * kinds.length;
    if (selection >= 0) return [{ column: computed + selection, drill: null }];
    const values = [{ column: offset + index, drill: index }];
    if (kinds.includes('comparison')) values.push({ column: computed, drill: null });
    return values;
  });
}

// A NULL percentage can mean either a missing comparison or a real zero
// denominator. Read the prior values, never the derived change columns.
export function comparisonNote(tile, rows, count) {
  const comparison = tile.timeAnalysis?.comparison;
  if (!comparison || comparison === 'none' || !rows.length) return '';
  const prior = timeSeries(tile, 'values', count).filter(item => item.drill === null);
  let missing = 0, zero = 0;
  for (const row of rows) for (const { column } of prior) {
    const value = row[column];
    if (value === null) missing++;
    else if (value === 0 || typeof value === 'string' && /^[+-]?0+(?:\.0+)?(?:[eE][+-]?\d+)?$/.test(value)) zero++;
  }
  const period = comparison === 'prior_year' ? 'prior-year' : 'previous-period';
  return [
    missing && `${missing} missing ${period} value${missing === 1 ? '' : 's'}`,
    zero && `${zero} zero baseline${zero === 1 ? '' : 's'} (% unavailable)`,
  ].filter(Boolean).join(' · ');
}
