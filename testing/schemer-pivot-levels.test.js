import assert from 'node:assert/strict';
import test from 'node:test';
import { needsTileRepair, resultMeasureCount, tileErrors } from '../src/schemii/schemer/web/dashboard-state.js';
import { sameQuery } from '../src/schemii/schemer/web/dashboard-refresh.js';
import { pivotMatrix, pivotSelection, pivotSettings } from '../src/schemii/schemer/web/pivot.js';
import { pivotForFields } from '../src/schemii/schemer/web/pivot-editor.js';
import { levelsProjection, options } from './schemer-pivot-fixtures.mjs';

const field = column => ({ table: 'sales', column, aggregate: 'none' });
const dimensions = ['region', 'city', 'channel', 'device'].map(field);
const saved = { id: 'revenue', aggregate: 'sum', additivity: 'additive', input: field('amount'), visibility: 'visible', dimensions };
const model = { revision: 1, definition: { measures: [saved] } };
const tile = { kind: 'pivot', title: 'Revenue', dimensions, measure: { id: saved.id, modelRevision: 1 },
  measures: [], pivot: options, detailFields: [field('id')] };

test('levels default only applicable subtotals and normalize flat settings', () => {
  assert.deepEqual(pivotSettings({ rowLevels: 2, columnLevels: 2 }), options);
  assert.deepEqual(pivotSettings({ rowLevels: 1, columnLevels: 1, rowSubtotals: false }), pivotSettings());
  assert.deepEqual(pivotForFields(options, 2), pivotSettings());
  assert.deepEqual(pivotForFields(pivotSettings(), 3), pivotSettings({ rowLevels: 2 }));
  assert.deepEqual(pivotForFields(pivotSettings(), 4), options);
  for (const invalid of [{ rowLevels: '2' }, { columnLevels: 0 }, { rowLevels: 3 }, { rowSubtotals: true },
    { columnSubtotals: true }, { columnLevels: 2, rowSubtotals: 0 }, { rowLevels: 2, columnSubtotals: null }, { extra: false }]) {
    assert.equal(pivotSettings(invalid), null);
    assert.equal(needsTileRepair({ ...tile, pivot: invalid }, model), true);
  }
  assert.deepEqual(tileErrors(tile, model), []);
  assert.equal(needsTileRepair(tile, model), false);
  for (const patch of [{ dimensions: dimensions.slice(0, 3) }, { dimensions: [...dimensions.slice(0, 3), dimensions[0]] },
    { dimensions: [...dimensions.slice(0, 3), field('id')] }, { detailFields: Array.from({ length: 60 }, (_, i) => field('d' + i)) }]) {
    assert.ok(tileErrors({ ...tile, ...patch }, model).length);
    assert.ok(needsTileRepair({ ...tile, ...patch }, model));
  }
  for (const key of ['rowSubtotals', 'columnSubtotals']) {
    assert.equal(sameQuery(tile, { ...tile, pivot: { ...options, [key]: false } }), false);
  }
});

test('mixed axes validate absent levels, disabled totals and genuine NULL independently', () => {
  for (const [levels, indices] of [[{ rowLevels: 2 }, [0, 1, 2]], [{ columnLevels: 2 }, [0, 2, 3]]]) {
    const pivot = pivotSettings(levels);
    const mixed = { ...tile, pivot, dimensions: indices.map(i => dimensions[i]) };
    const result = levelsProjection(pivot);
    assert.deepEqual(tileErrors(mixed, model), []);
    assert.equal(resultMeasureCount(mixed, result), 1);
    assert.deepEqual(result.rows[0].slice(24, 26), [Number(!!levels.rowLevels), 0]);
    const selection = pivotSelection(mixed, 'cell', levels.rowLevels ? ['North', null] : 'North',
      levels.columnLevels ? ['Online', 'App'] : 'Online');
    assert.deepEqual(selection.dimensions.map(d => d.value), indices.map(i => ['North', null, 'Online', 'App'][i]));
    result.rows[0][levels.rowLevels ? 25 : 24] = 1;
    assert.equal(pivotMatrix(mixed, result), null);
  }
  for (const key of ['rowTotals', 'columnTotals', 'rowSubtotals', 'columnSubtotals', 'grandTotal']) {
    const pivot = { ...options, [key]: false }, result = levelsProjection(pivot);
    assert.ok(pivotMatrix({ ...tile, pivot }, result));
    for (const index of { rowTotals: [3, 22], columnTotals: [4, 23], grandTotal: [5],
      rowSubtotals: [19, 21, 22], columnSubtotals: [20, 21, 23] }[key]) {
      const bad = structuredClone(result);
      bad.rows[0][index] = 1;
      assert.equal(pivotMatrix({ ...tile, pivot }, bad), null);
    }
  }
});

test('tuple groups remain distinct across interleaved parents and partial streams', () => {
  const result = levelsProjection(options, 'partial');
  const matrix = pivotMatrix({ ...tile, measure: undefined }, result);
  assert.equal(matrix.partial, true);
  assert.deepEqual([...matrix.rows.keys()], [['North', null], ['South', 'Bay'], ['North', 'Bay']]);
  const north = matrix.rowGroups.get('North'), online = matrix.columnGroups.get('Online');
  assert.equal(north.leaves.get('Bay').cells.has(online.leaves.get('App').key), false);
  assert.equal(north.cells.get(online.leaves.get('App').key), 5);
  assert.equal(north.cells.get(online.key), 19);
  assert.equal(matrix.rowGroups.get('South').cells.get(online.key), null);
  assert.equal(north.cells.has(matrix.columnGroups.get('Retail').key), false);
  assert.equal(pivotMatrix(tile, { ...result, rows: [] }).rows.size, 0);
});

test('reject mismatched nested wire shape, flags, group values and leaf cardinality', () => {
  const result = levelsProjection();
  for (const change of [
    r => { delete r.plan.pivot.columnChildLabel; }, r => { r.plan.pivot.rowChildLabel = ' '; },
    r => { r.plan.pivot.rowSubtotals = false; }, r => { r.plan.outputLabels[17] = 'columnChild'; },
    r => { r.columns.pop(); }, r => { r.rows[0].pop(); }, r => { r.rows[1] = r.rows[0]; },
    r => { r.rows.pop(); for (const record of r.rows) record[6] = 5; },
    ...[6, 7].map(index => r => { for (const record of r.rows) record[index] = 2; }),
    ...[17, 18].map(index => r => { r.rows[1][index] = {}; }),
    ...[19, 20, 21, 22, 23].map(index => r => { r.rows[0][index] = 123; }),
    ...[24, 25, 26, 27, 28, 29, 30].map(index => r => { r.rows[0][index] ^= 1; }),
  ]) {
    const bad = structuredClone(result);
    change(bad);
    assert.equal(resultMeasureCount(tile, bad), 0, String(change));
  }
  const wide = levelsProjection(options, 'wide');
  assert.equal(pivotMatrix(tile, wide).columns.size, 32);
  const partial = { ...wide, rows: wide.rows.slice(0, 1) };
  for (const [rows, columns, valid] of [[100, 10, true], [101, 9, false], [31, 32, true], [32, 32, false], [30, 33, false]]) {
    partial.rows[0][6] = rows;
    partial.rows[0][7] = columns;
    partial.rows[0][16] = rows * columns;
    assert.equal(!!pivotMatrix(tile, partial), valid);
  }
});

test('each subtotal drill carries exactly the ordered dimensions at that grain', () => {
  const values = [null, 'Bay', 'Online', null];
  const scopes = { cell: [0, 1, 2, 3], row: [0, 1], column: [2, 3], grand: [], rowSubtotal: [0, 2, 3],
    columnSubtotal: [0, 1, 2], groupSubtotal: [0, 2], rowSubtotalTotal: [0], columnSubtotalTotal: [2] };
  for (const [pivotScope, indices] of Object.entries(scopes)) {
    assert.deepEqual(pivotSelection(tile, pivotScope, values.slice(0, 2), values.slice(2)), {
      pivotScope, measureIndex: 0, dimensions: indices.map(i => ({ table: 'sales', column: dimensions[i].column, value: values[i] })),
    });
  }
});

test('nested author previews use the returned aggregate even when only one leaf is cached', () => {
  for (const aggregate of ['avg', 'count_distinct']) {
    const measure = { ...saved, aggregate, additivity: 'non_additive' };
    assert.deepEqual(tileErrors(tile, { ...model, definition: { measures: [measure] } }), []);
    const result = levelsProjection(options, 'partial');
    result.plan.measure = { ...tile.measure, aggregate, outputIndex: 2 };
    result.rows = result.rows.slice(0, 1);
    const matrix = pivotMatrix(tile, result);
    assert.equal(matrix.partial, true);
    assert.equal(matrix.grandTotal, 39);
    assert.equal(matrix.rowGroups.get('North').cells.get(matrix.columnGroups.get('Online').key), 19);
    result.plan.measure.additivity = 'additive';
    assert.equal(pivotMatrix(tile, result), null);
  }
});
