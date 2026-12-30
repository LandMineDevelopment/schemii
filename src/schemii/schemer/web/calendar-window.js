// Only the server can prove both predicates refer to the same DATE column.
// Match its hint to this exact pair of public, single-value prompts.
export function matchedWindow(windows, scopeId, option) {
  const range = windows?.find(item => item.scopeId === scopeId && item.alternativeId === option.id);
  if (!range || typeof range.endExclusive !== 'boolean' || range.startId === range.endId
    || option.inputs.length !== 2 || option.conditions.length !== 2) return;
  const bound = (id, operator) => option.inputs.some(input => input.id === id && input.type === 'date' && !input.domain)
    && option.conditions.some(rule => rule.parameterId === id && rule.operator === operator);
  if (bound(range.startId, 'gte') && bound(range.endId, range.endExclusive ? 'lt' : 'lte')) return range;
}

// Resolve "today" once in the chosen zone. Calendar arithmetic on the resulting
// date never adds hours to a local instant across daylight-saving boundaries.
export function calendarWindow(days, zone, exclusive, now = new Date()) {
  if (![1, 7, 30].includes(days)) throw new RangeError('Choose a supported range.');
  const formatter = new Intl.DateTimeFormat('en-CA', {
    timeZone: zone, calendar: 'iso8601', numberingSystem: 'latn',
    year: 'numeric', month: '2-digit', day: '2-digit',
  });
  const { year, month, day } = Object.fromEntries(formatter.formatToParts(now).map(({ type, value }) => [type, value]));
  const shift = offset => new Date(Date.UTC(+year, month - 1, +day + offset)).toISOString().slice(0, 10);
  return [shift(1 - days), shift(exclusive ? 1 : 0)];
}

export function windowLabel({ endExclusive, start, end }) {
  const relative = [start, end].some(value => /^today/i.test(value));
  const bounds = endExclusive ? 'until ' + (end || '…') + ' (end excluded)' : 'through ' + (end || '…');
  return 'From ' + (start || '…') + ' ' + bounds + (relative ? ' · “today” uses UTC' : '');
}

export function dateWindowIssue({ startId, endId, endExclusive, start, end }) {
  const fixed = /^\d{4}-\d{2}-\d{2}$/;
  for (const [id, value] of [[startId, start], [endId, end]]) {
    // Preserve server-resolved expressions and existing compact or week dates.
    if (/^today(?:\s*[+-]\s*\p{Decimal_Number}{1,7}(?:\s+days?)?)?$/iu.test(value)
      || /^\d{4}-?W\d{2}(?:-?\d)?$/.test(value) || /^\d{8}$/.test(value)) continue;
    const date = new Date(value + 'T00:00:00Z');
    if (!fixed.test(value) || value.startsWith('0000') || !Number.isFinite(+date) || date.toISOString().slice(0, 10) !== value) {
      return { id, message: 'Enter a valid date as YYYY-MM-DD or use “today” or “today - 7” (UTC).' };
    }
  }
  if (!fixed.test(start) || !fixed.test(end)) return;
  if (endExclusive && start >= end) return { id: endId, message: 'Choose an end after the start. The end date is excluded.' };
  if (start > end) return { id: endId, message: 'Choose an end on or after the start.' };
}
