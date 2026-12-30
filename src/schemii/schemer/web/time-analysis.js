import { isCalendarColumn, isNumericColumn, resolveField } from '#model/model-columns.js';
import { availableFields } from './report-state.js';

function isTimeField(field, model, catalog) {
  return isCalendarColumn(resolveField(model.definition, catalog, field).column);
}

export function availableTimeDimensions(model, catalog) {
  const draft = { ...model.definition, fields: [] };
  return availableFields(draft, catalog).filter(field => isTimeField(field, model, catalog));
}

export function timeDimensions(tile, model, catalog) {
  return tile.dimensions.filter(field => isTimeField(field, model, catalog));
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

export function timeAnalysisErrors(tile, model, catalog) {
  const time = tile.timeAnalysis;
  if (!time) return [];
  const errors = [];
  if (['detail', 'kpi'].includes(tile.kind)) errors.push('Time analysis needs a grouped view.');
  if (!tile.dimensions.some(field => field.table === time.table && field.column === time.column)) errors.push('Choose a time dimension that is included in this view.');
  else if (!isTimeField(time, model, catalog)) errors.push('Choose a date or timestamp for calendar grouping.');
  if (!time.timezone?.trim()) errors.push('Enter a time zone.');
  else { try { new Intl.DateTimeFormat('en', { timeZone: time.timezone }); } catch { errors.push('Enter a valid time zone, such as UTC or America/New_York.'); } }
  if (tile.measures.some(field => field.aggregate === 'none')) errors.push('Time analysis requires aggregated measures.');
  else if ((time.runningTotal || time.comparison !== 'none') && tile.measures.some(field =>
    !['count', 'count_distinct'].includes(field.aggregate) && !isNumericColumn(resolveField(model.definition, catalog, field).column))) {
    errors.push('Comparisons and running totals require numeric measures. Choose a count or a numeric field.');
  }
  return errors;
}

// The query keeps base outputs first, then a computed block for each measure.
export function timeSeries(tile, metric = 'values', count = tile.measures.length) {
  const time = tile.timeAnalysis;
  const offset = tile.dimensions.length;
  const comparison = time && time.comparison !== 'none';
  const width = (comparison ? 3 : 0) + (time?.runningTotal ? 1 : 0);
  return Array.from({ length: count }).flatMap((_, index) => {
    const computed = offset + count + index * width;
    if (metric === 'running' && time?.runningTotal) return [{ column: computed + (comparison ? 3 : 0), drill: null }];
    if (metric === 'change' && comparison) return [{ column: computed + 1, drill: null }];
    if (metric === 'percent' && comparison) return [{ column: computed + 2, drill: null }];
    return [{ column: offset + index, drill: index }, ...(comparison ? [{ column: computed, drill: null }] : [])];
  });
}

// A NULL percentage can mean either a missing comparison or a real zero
// denominator. Read the prior values, never the derived change columns.
export function comparisonNote(tile, rows) {
  const comparison = tile.timeAnalysis?.comparison;
  if (!comparison || comparison === 'none' || !rows.length) return '';
  const prior = timeSeries(tile).filter(item => item.drill === null);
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
