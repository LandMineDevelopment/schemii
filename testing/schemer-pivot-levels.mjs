// Shared offline frames for the Node projection and mounted dashboard checks.
// Parents interleave and share child names. Each tuple has its own totals.
const fields = ['rowChild', 'columnChild', 'rowSubtotal', 'columnSubtotal', 'groupSubtotal', 'rowSubtotalTotal', 'columnSubtotalTotal'];
const outputLabels = ['row', 'column', 'value', 'rowTotal', 'columnTotal', 'grandTotal', 'rowCount', 'columnCount',
  'cellPresent', 'rowIsNull', 'columnIsNull', 'valueIsNull', 'rowTotalIsNull', 'columnTotalIsNull',
  'grandTotalIsNull', 'oversized', 'occupiedCount', ...fields, ...fields.map(field => field + 'IsNull')];
const columns = outputLabels.map(name => ({ name }));
export const options = { rowTotals: true, columnTotals: true, grandTotal: true, rowLevels: 2, columnLevels: 2,
  rowSubtotals: true, columnSubtotals: true };

const cells = [
  ['North', 'Online', 10, 10, 14, 39, null, null, 14, 10, 19, 19, 19],
  ['South', 'Retail', 20, 20, 20, 39, 'Bay', 'App', 20, 20, 20, 20, 20],
  ['North', 'Online',  0, 10,  5, 39, null, 'App', 5, 10, 19, 19, 19],
  ['South', 'Online', null, 20, 14, 39, 'Bay', null, null, null, null, 20, 19],
  ['North', 'Online',  4,  9, 14, 39, 'Bay', null, 14, 9, 19, 19, 19],
  ['North', 'Online',  5,  9,  5, 39, 'Bay', 'App', 5, 9, 19, 19, 19],
];

export function levelsProjection(settings = options, mode = 'complete') {
  const pivot = { ...settings, maxRows: 100, maxColumns: 32, maxCells: 1000,
    rowLabel: 'Region', columnLabel: 'Channel', measureLabel: 'Net sales' };
  if (pivot.rowLevels === 2) pivot.rowChildLabel = 'City';
  if (pivot.columnLevels === 2) pivot.columnChildLabel = 'Device';
  const plan = { outputLabels, pivot, drillAvailable: true, filterCoverage: { prompts: [], policyApplied: false } };
  const { rowTotals, columnTotals, grandTotal, rowSubtotals, columnSubtotals } = pivot;
  const use = [true, true, true, rowTotals, columnTotals, grandTotal, !!pivot.rowChildLabel, !!pivot.columnChildLabel,
    rowSubtotals, columnSubtotals, rowSubtotals && columnSubtotals, rowSubtotals && rowTotals, columnSubtotals && columnTotals];
  function record(values, rows, cols, occupied) {
    const data = values.map((v, i) => use[i] ? v : null);
    const flags = values.map((v, i) => Number(use[i] && v === null));
    return [...data.slice(0, 6), rows, cols, 1, ...flags.slice(0, 6), 0, occupied, ...data.slice(6), ...flags.slice(6)];
  }
  let rows;
  if (mode === 'wide') {
    rows = Array.from({ length: 32 * 30 }, (_, i) => {
      const r = Math.floor(i / 32), c = i % 32;
      return record(['Region ' + Math.floor(r / 5), 'Channel ' + Math.floor(c / 4), 1, 32, 30, 960,
        'City ' + r % 5, 'Device ' + c % 4, 5, 4, 20, 160, 120], 30, 32, 960);
    });
  } else if (pivot.rowLevels === 1 || pivot.columnLevels === 1) {
    rows = [record(['North', 'Online', 10, 10, 10, 10, null, 'App', 10, 10, 10, 10, 10], 1, 1, 1)];
  } else rows = cells.map(values => record(values, 3, 3, cells.length));
  if (mode === 'partial') rows.pop();
  return { columns, plan, rows, complete: true, limitReached: mode === 'partial' };
}
