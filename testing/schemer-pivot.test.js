import assert from 'node:assert/strict';
import test from 'node:test';
import { needsTileRepair, resultMeasureCount, tileErrors } from '../src/schemii/schemer/web/dashboard-state.js';
import { sameQuery } from '../src/schemii/schemer/web/dashboard-refresh.js';
import { pivotMatrix, pivotSelection, pivotSettings } from '../src/schemii/schemer/web/pivot.js';
import { ResultCache } from '../src/schemii/schemer/web/result-cache.js';

const field = column => ({ table: 'sales', column, aggregate: 'none' });
const dimensions = [field('region'), field('channel')];
const saved = { id: 'revenue', aggregate: 'sum', additivity: 'additive', input: field('amount'), visibility: 'visible', dimensions };
const model = { revision: 1, definition: { measures: [saved] } };
const tile = { kind: 'pivot', title: 'Revenue', dimensions, measure: { id: saved.id, modelRevision: 1 },
  measures: [], pivot: pivotSettings(), detailFields: [field('id')] };
const pivot = { ...tile.pivot, maxRows: 100, maxColumns: 32, maxCells: 1000,
  rowLabel: 'Region', columnLabel: 'Channel', measureLabel: 'Revenue' };
const outputLabels = ['row', 'column', 'value', 'rowTotal', 'columnTotal', 'grandTotal', 'rowCount', 'columnCount',
  'cellPresent', 'rowIsNull', 'columnIsNull', 'valueIsNull', 'rowTotalIsNull', 'columnTotalIsNull',
  'grandTotalIsNull', 'oversized', 'occupiedCount'];
const columns = outputLabels.map(name => ({ name }));
const result = { columns, plan: { pivot, outputLabels, drillAvailable: true }, complete: true, limitReached: false, rows: [
  [null, 'Web', 0, 0, 80, 80, 2, 2, 1, 1, 0, 0, 0, 0, 0, 0, 3],
  ['NULL', 'Web', 80, 80, 80, 80, 2, 2, 1, 0, 0, 0, 0, 0, 0, 0, 3],
  ['NULL', null, null, 80, null, 80, 2, 2, 1, 0, 1, 1, 0, 1, 0, 0, 3],
] };

test('authors pin one compatible saved measure and two ordered dimensions', () => {
  for (const [aggregate, additivity] of [['sum', 'additive'], ['count', 'additive'],
    ['avg', 'non_additive'], ['count_distinct', 'non_additive']]) {
    const source = { revision: 1, definition: { measures: [{ ...saved, aggregate, additivity }] } };
    assert.deepEqual(tileErrors(tile, source), []);
    assert.deepEqual(tileErrors({ ...tile, dimensions: dimensions.toReversed(), detailFields: [] }, source), []);
    assert.equal(needsTileRepair(tile, source), false);
    assert.equal(needsTileRepair(tile, { ...source, revision: 2 }), true);
    const measure = { ...tile.measure, aggregate, outputIndex: 2 };
    assert.equal(resultMeasureCount(tile, { ...result, plan: { ...result.plan, measure } }), 1);
  }
  for (const patch of [{ visibility: 'hidden' }, { aggregate: 'avg' }, { aggregate: 'count_distinct' },
    { additivity: 'non_additive' }, { aggregate: 'count', additivity: 'non_additive' }, { aggregate: 'avg', additivity: undefined },
    { aggregate: 'min', additivity: 'non_additive' }, { aggregate: 'max', additivity: 'non_additive' },
    { operation: 'ratio' }, { dimensions: [field('channel'), field('id')] }]) {
    const changed = { revision: 1, definition: { measures: [{ ...saved, ...patch }] } };
    assert.ok(tileErrors(tile, changed).length);
    assert.equal(needsTileRepair(tile, changed), true);
  }
  for (const patch of [{ measure: null }, { measures: [field('amount')] }, { timeAnalysis: {} }, { comparison: {} },
    { dimensions: [dimensions[0], dimensions[0]] }, { dimensions: dimensions.slice(1) }, { dimensions: [field('id'), dimensions[1]] },
    { pivot: { grandTotal: 1 } }, { pivot: { rowTotals: null } }, { pivot: { columnTotals: 'false' } }]) {
    assert.ok(tileErrors({ ...tile, ...patch }, model).length);
  }
  assert.deepEqual(pivotSettings({ rowTotals: false }), { rowTotals: false, columnTotals: true, grandTotal: true });
  assert.equal(sameQuery(tile, { ...tile, title: 'Renamed' }), true);
  for (const patch of [{ dimensions: dimensions.toReversed() }, { pivot: { ...tile.pivot, rowTotals: false } }, { kind: 'aggregate' }]) {
    assert.equal(sameQuery(tile, { ...tile, ...patch }), false);
  }
});

test('shared pivot keeps NULL keys, text, zero, missing and actual NULL aggregates separate', () => {
  const shared = { ...tile, measure: undefined, detailFields: [] };
  const matrix = pivotMatrix(shared, result);
  assert.equal(resultMeasureCount(shared, result), 1);
  assert.equal(matrix.rows.get(null).cells.get('Web'), 0);
  assert.equal(matrix.rows.get(null).cells.has(null), false);
  assert.equal(matrix.rows.get('NULL').cells.get(null), null);
  assert.equal(matrix.columns.get(null), null);
  assert.equal(matrix.partial, false);
  assert.equal(pivotMatrix(tile, { ...result, rows: [] }).rows.size, 0);
  const disabled = { ...tile.pivot, columnTotals: false };
  const rows = result.rows.map(row => { const copy = [...row]; copy[4] = null; copy[13] = 0; return copy; });
  const hidden = { ...result, rows, plan: { outputLabels, pivot: { ...pivot, ...disabled } } };
  assert.ok(pivotMatrix({ ...tile, pivot: disabled }, hidden));
  rows[2][13] = 1;
  assert.equal(pivotMatrix({ ...tile, pivot: disabled }, hidden), null);
});

test('short stream stays partial and retains complete source totals', async () => {
  const cache = new ResultCache({ start(emit) {
    emit({ type: 'start', plan: result.plan });
    emit({ type: 'rows', columns, rows: result.rows.slice(0, 1) });
    emit({ type: 'complete', rowCount: 1, limitReached: false });
  } });
  const preview = await cache.loadMore();
  assert.equal(preview.limitReached, true);
  const matrix = pivotMatrix(tile, preview);
  assert.equal(matrix.partial, true);
  assert.equal(matrix.columns.get('Web'), 80);
  assert.equal(matrix.grandTotal, 80);
  assert.equal(pivotMatrix(tile, { ...result, complete: false }).partial, true);
  assert.equal(pivotMatrix(tile, { ...result, limitReached: true }).partial, true);
  cache.fail(Object.assign(new Error('Bad final page'), { code: 'invalid_pivot_result' }));
  assert.equal(cache.snapshot().rows.length, 0);
  assert.equal(cache.budget.rows, 0);
  cache.dispose();
});

test('mismatched or oversized projections cannot enable drill or cached export', () => {
  const measure = { ...tile.measure, outputIndex: 2, aggregate: 'avg' };
  for (const patch of [{ aggregate: 'min' }, { aggregate: 'max' }, { calculation: {} }, { outputIndex: 1 },
    { id: 'other' }, { modelRevision: 2 }, { additivity: 'additive' }, { aggregate: 'count_distinct', additivity: 'additive' }]) {
    const plan = { ...result.plan, measure: { ...measure, ...patch } };
    assert.equal(resultMeasureCount(tile, { ...result, plan }), 0);
  }
  for (const plan of [{}, { pivot, outputLabels: outputLabels.toReversed() }, { pivot: { ...pivot, grandTotal: false } }, { pivot, drill: true },
    { pivot, drillComponents: [] }]) {
    assert.equal(resultMeasureCount(tile, { ...result, plan: { outputLabels, ...plan } }), 0);
  }
  assert.equal(resultMeasureCount(tile, { ...result, columns: columns.slice(0, 16) }), 0);
  for (const [index, value] of [[2, 'NaN'], [2, false], [8, 0], [9, 0], [11, 1], [15, 1], [16, 2], [7, 33], [6, 101], [4, 90], [5, 90]]) {
    const changed = structuredClone(result);
    changed.rows[0][index] = value;
    assert.equal(pivotMatrix(tile, changed), null);
  }
  assert.equal(pivotMatrix(tile, { ...result, rows: [result.rows[0], result.rows[0]] }), null);
});

test('drill scope chooses exactly its ordered axes, including a real NULL value', () => {
  const row = { table: 'sales', column: 'region', value: null };
  const column = { table: 'sales', column: 'channel', value: 'Web' };
  for (const [pivotScope, dimensions] of [['cell', [row, column]], ['row', [row]], ['column', [column]], ['grand', []]]) {
    assert.deepEqual(pivotSelection(tile, pivotScope, null, 'Web'), { dimensions, measureIndex: 0, pivotScope });
  }
});
