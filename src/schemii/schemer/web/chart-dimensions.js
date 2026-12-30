/** JSON tuples preserve component boundaries, types, and SQL NULLs. */
export const dimensionKey = values => JSON.stringify(values);
const valueLabel = value => value === null ? 'NULL' : String(value);

/** Only count-based axes are discrete. A percentage of two counts can still be fractional. */
export function measureTicks(tile, metric, low, high, intervals = 4) {
  if (low === high) return [low];
  const counts = metric !== 'percent' && tile.measures?.length && tile.measures.every(field => ['count', 'count_distinct'].includes(field.aggregate));
  if (!counts) return Array.from({ length: intervals + 1 }, (_, i) => low + (high - low) * i / intervals);
  // Keep exact endpoints while preferring evenly divisible intervals for counts.
  const span = high - low;
  if (intervals === 2) return span % 2 ? [low, high] : [low, low + span / 2, high];
  const steps = [4, 5, 3].find(n => span % n === 0) || Math.min(span, intervals);
  return Array.from({ length: steps + 1 }, (_, i) => low + Math.round(span * i / steps));
}

export function dimensionLabel(tile, row, start = 0) {
  const fields = tile.dimensions.slice(start);
  if (tile.dimensions.length === 1) return valueLabel(row[start]);
  return fields.map((field, index) => {
    const name = fields.filter(candidate => candidate.column === field.column).length > 1 ? `${field.table}.${field.column}` : field.column;
    const value = row[start + index];
    const quote = typeof value === 'string' && (/^[+-]?(?:\d|\.)/.test(value) || ['NULL', 'true', 'false', ''].includes(value) || /[·"\\\r\n]/.test(value));
    return `${name}: ${quote ? JSON.stringify(value) : valueLabel(value)}`;
  }).join(' · ');
}

// The server has already applied the time zone and week start. Compare the ISO
// bucket dates in UTC so a daylight-saving change cannot split adjacent days.
function periodIndex(value, unit) {
  const date = new Date(value);
  if (unit === 'year') return date.getUTCFullYear();
  if (unit === 'month') return date.getUTCFullYear() * 12 + date.getUTCMonth();
  return Math.floor(date.getTime() / (unit === 'week' ? 604800000 : 86400000));
}

/** Keep sparse points and original rows: grouping must not expand the preview budget. */
export function lineSeries(tile, result, measures) {
  const axis = [], positions = new Map(), groups = new Map();
  const time = tile.timeAnalysis, first = tile.dimensions[0];
  const calendar = time && first.table === time.table && first.column === time.column;
  const start = calendar && result.rows.length ? periodIndex(result.rows[0][0], time.granularity) : 0;
  for (const row of result.rows) {
    const key = dimensionKey([row[0]]);
    if (!positions.has(key)) {
      const index = calendar ? periodIndex(row[0], time.granularity) - start : axis.length;
      positions.set(key, index);
      axis.push({ index, value: row[0] });
    }
    const groupKey = dimensionKey(row.slice(1, tile.dimensions.length));
    if (!groups.has(groupKey)) groups.set(groupKey, { label: tile.dimensions.length > 1 ? dimensionLabel(tile, row, 1) : '', rows: [] });
    groups.get(groupKey).rows.push({ index: positions.get(key), row });
  }
  const series = [];
  for (const group of groups.values()) {
    group.rows.sort((a, b) => a.index - b.index);
    measures.forEach((measure, index) => {
      const name = result.columns[measure.column]?.name || `Measure ${index + 1}`;
      series.push({ ...measure, label: group.label ? `${group.label} · ${name}` : name, points: group.rows });
    });
  }
  return { axis, series };
}

/** Reserve room for the two endpoints before adding intermediate labels. */
export function lineTicks(axis, width) {
  if (axis.length < 2) return axis;
  const end = axis.at(-1);
  const spacing = end.index * 88 / Math.max(width, 1);
  const ticks = [axis[0]];
  for (const tick of axis) {
    if (tick.index - ticks.at(-1).index >= spacing && end.index - tick.index >= spacing) ticks.push(tick);
  }
  return [...ticks, end];
}

/** A missing category or NULL value breaks a line instead of inventing continuity. */
export function linePath(points, column, x, y) {
  let path = '', previous = -2;
  for (const { row, index } of points) {
    const value = row[column];
    if (value === null || value === '' || !Number.isFinite(Number(value))) { previous = -2; continue; }
    path += `${index === previous + 1 ? 'L' : 'M'}${x(index)},${y(Number(value))} `;
    previous = index;
  }
  return path;
}
