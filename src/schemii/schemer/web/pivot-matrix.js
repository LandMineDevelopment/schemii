import { fieldKey } from '#model/measure-choices.js';

export function pivotAdditivity(aggregate) {
  if (aggregate === 'sum' || aggregate === 'count') return 'additive';
  if (aggregate === 'avg' || aggregate === 'count_distinct') return 'non_additive';
}

const options = ['rowTotals', 'columnTotals', 'grandTotal', 'rowLevels', 'columnLevels', 'rowSubtotals', 'columnSubtotals'];

// Keep the original three-key shape for flat pivots, including handoff files.
export function pivotSettings(value = {}) {
  if (!value || typeof value !== 'object' || Array.isArray(value)
    || Object.keys(value).some(key => !options.includes(key) || value[key] === undefined)) return null;
  const { rowTotals = true, columnTotals = true, grandTotal = true } = value;
  const { rowLevels = 1, columnLevels = 1, rowSubtotals = rowLevels === 2, columnSubtotals = columnLevels === 2 } = value;
  if (![rowLevels, columnLevels].every(n => n === 1 || n === 2)
    || ![rowTotals, columnTotals, grandTotal, rowSubtotals, columnSubtotals].every(toggle => typeof toggle === 'boolean')
    || rowSubtotals && rowLevels === 1 || columnSubtotals && columnLevels === 1) return null;
  const totals = { rowTotals, columnTotals, grandTotal };
  return rowLevels === 1 && columnLevels === 1 ? totals : { ...totals, rowLevels, columnLevels, rowSubtotals, columnSubtotals };
}

export function validPivotFields(dimensions, settings) {
  return dimensions.length === (settings.rowLevels ?? 1) + (settings.columnLevels ?? 1)
    && dimensions.every(field => field?.table && field.column && (!field.aggregate || field.aggregate === 'none'))
    && new Set(dimensions.map(fieldKey)).size === dimensions.length;
}

// These are ordered wire names, never display labels or source field names.
const flat = ['row', 'column', 'value', 'rowTotal', 'columnTotal', 'grandTotal', 'rowCount', 'columnCount',
  'cellPresent', 'rowIsNull', 'columnIsNull', 'valueIsNull', 'rowTotalIsNull', 'columnTotalIsNull',
  'grandTotalIsNull', 'oversized', 'occupiedCount'];
const extra = ['rowChild', 'columnChild', 'rowSubtotal', 'columnSubtotal', 'groupSubtotal', 'rowSubtotalTotal', 'columnSubtotalTotal'];
const nested = [...flat, ...extra, ...extra.map(name => name + 'IsNull')];
const validLabel = label => typeof label === 'string' && label.trim();

function validProjection(tile, { plan, columns }, settings, outputs) {
  const pivot = plan?.pivot;
  if (!pivot || plan.drill || plan.drillComponents || plan.timeAnalysis || tile.timeAnalysis || tile.comparison
    || tile.measures?.length || !settings || !validPivotFields(tile.dimensions, settings)
    || columns.length !== outputs.length || plan.outputLabels?.length !== outputs.length
    || !outputs.every((name, i) => plan.outputLabels[i] === name)) return false;
  // A shared report has no measure pin. Use only the authorized display
  // labels and ordered output, never the author's private definition.
  const measure = plan.measure;
  if (measure) {
    const additivity = pivotAdditivity(measure.aggregate);
    if (!tile.measure || measure.id !== tile.measure.id || measure.modelRevision !== tile.measure.modelRevision
      || measure.outputIndex !== 2 || measure.calculation || !additivity
      || (measure.additivity !== undefined && measure.additivity !== additivity)) return false;
  }
  return options.every(key => settings[key] === pivot[key])
    && pivot.maxRows === 100 && pivot.maxColumns === 32 && pivot.maxCells === 1000
    && [pivot.rowLabel, pivot.columnLabel, pivot.measureLabel].every(validLabel)
    && (pivot.rowLevels === 2 ? validLabel(pivot.rowChildLabel) : pivot.rowChildLabel === undefined)
    && (pivot.columnLevels === 2 ? validLabel(pivot.columnChildLabel) : pivot.columnChildLabel === undefined);
}

function validValue(value, flag, enabled, dimension) {
  if (!enabled) return value === null && flag === 0;
  if (flag !== Number(value === null)) return false;
  if (value === null || Number.isFinite(value)) return true;
  if (dimension) return typeof value === 'string' || typeof value === 'boolean';
  // Preserve exact decimals and integers supplied as strings.
  return typeof value === 'string' && /^[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:e[+-]?\d+)?$/i.test(value);
}

// Intern each tuple once. A parent subtotal uses its own key, even when
// a real child is NULL. Arrival order can interleave several parents.
function member(groups, prefix, index, parent, child, nested, total, subtotalTotal) {
  if (!groups.has(parent)) groups.set(parent, {
    id: prefix + 'g' + groups.size, key: [parent], value: parent, total: subtotalTotal, leaves: new Map(),
  });
  const group = groups.get(parent);
  if (!group.leaves.has(child)) group.leaves.set(child, {
    id: prefix + index, key: nested ? [parent, child] : parent, value: nested ? child : parent, total,
  });
  return [group, group.leaves.get(child)];
}

function put(row, column, value, repeated = false) {
  row.cells ||= new Map();
  if (row.cells.has(column.key)) return repeated && row.cells.get(column.key) === value;
  row.cells.set(column.key, value);
  return true;
}

// One record per occupied leaf pair. Never compute a subtotal from a preview.
export function pivotMatrix(tile, result) {
  const settings = pivotSettings(tile.pivot);
  const outputs = settings?.rowLevels ? nested : flat;
  if (!validProjection(tile, result, settings, outputs)) return null;
  const { pivot } = result.plan;
  const rows = new Map(), columns = new Map(), rowGroups = new Map(), columnGroups = new Map();
  const first = result.rows[0];
  if (!result.rows.length) return { pivot, rows, columns, rowGroups, columnGroups };
  if (!Array.isArray(first)) return null;
  const rowCount = first[6], columnCount = first[7], occupiedCount = first[16];
  if (![rowCount, columnCount, occupiedCount].every(n => Number.isSafeInteger(n) && n > 0)
    || rowCount > pivot.maxRows || columnCount > pivot.maxColumns || rowCount * columnCount > pivot.maxCells
    || occupiedCount > rowCount * columnCount || occupiedCount < Math.max(rowCount, columnCount)
    || result.rows.length > occupiedCount) return null;
  const { rowSubtotals, columnSubtotals, rowTotals, columnTotals } = pivot;
  const enabled = [true, true, true, rowTotals, columnTotals, pivot.grandTotal];
  const levels = [pivot.rowLevels === 2, pivot.columnLevels === 2, rowSubtotals, columnSubtotals,
    rowSubtotals && columnSubtotals, rowSubtotals && rowTotals, columnSubtotals && columnTotals];
  for (const record of result.rows) {
    if (!Array.isArray(record) || record.length !== outputs.length
      || record[6] !== rowCount || record[7] !== columnCount || record[16] !== occupiedCount
      || record[8] !== 1 || record[15] !== 0 || record[5] !== first[5]
      || !enabled.every((on, i) => validValue(record[i], record[i + 9], on, i < 2))
      || outputs === nested && !levels.every((on, i) => validValue(record[i + 17], record[i + 24], on, i < 2))) return null;
    const [rowParent, columnParent, value, rowTotal, columnTotal] = record;
    const [rowChild, columnChild, rowSubtotal, columnSubtotal, groupSubtotal, rowGroupTotal, columnGroupTotal] = record.slice(17, 24);
    const [rowGroup, row] = member(rowGroups, 'r', rows.size, rowParent, rowChild, levels[0], rowTotal, rowGroupTotal);
    const [columnGroup, column] = member(columnGroups, 'c', columns.size, columnParent, columnChild, levels[1], columnTotal, columnGroupTotal);
    rows.set(row.key, row);
    columns.set(column.key, column.total);
    if (rows.size > rowCount || columns.size > columnCount || row.total !== rowTotal || column.total !== columnTotal
      || rowGroup.total !== rowGroupTotal || columnGroup.total !== columnGroupTotal || !put(row, column, value)
      || rowSubtotals && !put(rowGroup, column, rowSubtotal, true)
      || columnSubtotals && !put(row, columnGroup, columnSubtotal, true)
      || rowSubtotals && columnSubtotals && !put(rowGroup, columnGroup, groupSubtotal, true)) return null;
  }
  // A remaining record can introduce at most one new tuple on either axis.
  const remaining = occupiedCount - result.rows.length;
  if (rowCount - rows.size > remaining || columnCount - columns.size > remaining) return null;
  const partial = !result.complete || !!result.limitReached || !!result.error || remaining > 0;
  return { pivot, rows, columns, rowGroups, columnGroups, rowCount, columnCount, occupiedCount, grandTotal: first[5], partial };
}
