import assert from 'node:assert/strict';
import test from 'node:test';
import { markSelection, needsTileRepair, resultMeasureCount, tileErrors } from '../src/schemii/schemer/web/dashboard-state.js';
import { timeSeries } from '../src/schemii/schemer/web/time-analysis.js';
import { tileSnapshot } from '../src/schemii/schemer/web/snapshot-status.js';

const field = (column, table = 'o') => ({ table, column });
const date = field('ordered'), other = field('ordered', 'delivery'), region = field('region');
const sales = { id: 'sales', visibility: 'visible', input: { ...field('amount'), family: 'numeric' }, aggregate: 'sum',
  dimensions: [date, other, region], timeField: date, additivity: 'additive', factKey: ['id'], requiredScopeIds: [] };
const share = { id: 'share', operation: 'percent_of_total', visibility: 'visible', numeratorId: sales.id,
  denominatorId: sales.id, filterScope: 'filtered', denominatorGrain: 'total' };
const catalog = { tables: [{ name: 'orders', columns: [
  { name: 'ordered', family: 'timestamp' }, { name: 'region', family: 'text' }, { name: 'amount', family: 'numeric' },
] }] };
const model = (changes = {}) => ({ revision: 2, definition: {
  nodes: ['o', 'delivery'].map(id => ({ id, table: 'orders' })),
  measures: [{ ...sales, ...changes }], calculations: [share],
} });
const time = { ...date, granularity: 'month', timezone: 'America/Puerto_Rico', weekStart: 'monday',
  comparison: 'previous_period', runningTotal: true };
const tile = { kind: 'aggregate', title: 'Sales', dimensions: [region, date], measures: [],
  measure: { id: sales.id, modelRevision: 2 }, timeAnalysis: time };
const errors = (changes, source) => tileErrors({ ...tile, ...changes }, model(source), catalog).join(' ');

test('a pinned trend requires an approved calendar dimension and a current, visible numeric base measure', () => {
  assert.equal(errors({}), '');
  assert.equal(needsTileRepair(tile, model()), false);
  assert.match(errors({ measure: { ...tile.measure, modelRevision: 1 } }), /again/);
  assert.match(errors({}, { visibility: 'hidden' }), /again/);
  assert.match(errors({ measure: { ...tile.measure, id: share.id } }), /Calculations/);
  assert.match(errors({ measures: [{ ...region, aggregate: 'count' }] }), /inline measures/);
  assert.match(errors({ kind: 'kpi' }), /grouped view/);
  assert.match(errors({ dimensions: [region] }), /included/);
  assert.match(errors({}, { dimensions: [region] }), /incompatible/);
  assert.match(errors({}, { aggregate: 'min', input: { ...region, family: 'text' } }), /numeric/);
  const alternate = { dimensions: [other], timeAnalysis: { ...time, ...other } };
  assert.match(errors(alternate), /time field/);
  assert.equal(errors(alternate, { timeField: null }), '');
  assert.match(errors({ timeAnalysis: { ...time, ...region } }, { timeField: null }), /date or timestamp/);
  assert.match(errors({ timeAnalysis: { ...time, timezone: 'Invalid/Zone' } }), /time zone/);
  const restricted = model();
  restricted.definition.exposedFields = [region, sales.input];
  assert.match(tileErrors(tile, restricted, catalog).join(' '), /date or timestamp/);
});

test('counts accept text inputs, but only explicitly additive sums and counts can accumulate', () => {
  const count = { aggregate: 'count', input: { ...region, family: 'text' } };
  assert.equal(errors({}, count), '');
  for (const change of [{ additivity: undefined }, { additivity: 'non_additive' }, { ...count, additivity: 'non_additive' },
    { aggregate: 'avg' }, { ...count, aggregate: 'count_distinct' }]) {
    assert.match(errors({}, change), /additive/);
    assert.equal(needsTileRepair(tile, model(change)), true);
    assert.equal(errors({ timeAnalysis: { ...time, runningTotal: false } }, change), '');
  }
});

test('the 64-column cap counts each saved trend output in the editor and repair queue', () => {
  const fields = [date, ...Array.from({ length: 63 }, (_, i) => field('group' + i))];
  const source = model({ dimensions: fields });
  for (const [comparison, runningTotal, limit] of [
    ['none', false, 63], ['none', true, 62], ['prior_year', false, 60], ['previous_period', true, 59],
  ]) {
    const current = { ...tile, timeAnalysis: { ...time, comparison, runningTotal }, dimensions: fields.slice(0, limit) };
    assert.deepEqual(tileErrors(current, source, catalog), []);
    assert.equal(needsTileRepair(current, source), false);
    current.dimensions.push(fields[limit]);
    assert.match(tileErrors(current, source, catalog).join(' '), /64 output/);
    assert.equal(needsTileRepair(current, source), true);
  }
});

test('author and shared trends require the exact period, base and computed projection', () => {
  const outputLabels = ['Region', 'Month', 'Sales', 'Previous', 'Change', 'Change (%)', 'Running total'];
  const columns = outputLabels.map(name => ({ name }));
  const computedOutputs = ['comparison', 'change', 'percent_change', 'running_total']
    .map((kind, i) => ({ kind, measureIndex: 0, outputIndex: i + 3 }));
  for (const current of [tile, { ...tile, measure: undefined }]) {
    const plan = { timeAnalysis: { ...time }, timeDimensionIndex: 1, computedOutputs, outputLabels,
      measure: current.measure && { ...current.measure, aggregate: 'sum', outputIndex: 2 } };
    const count = changes => resultMeasureCount(current, { columns, plan: { ...plan, ...changes } });
    assert.equal(count({}), 1);
    const rows = [['East', '2026-03-01', 0, null, null, null, 0], ['East', '2026-03-08', 4, '0E-8', 4, null, 4]];
    const data = { columns, plan, rows, complete: true };
    assert.equal(tileSnapshot(current, data, data).comparison,
      '1 missing previous-period value · 1 zero baseline (% unavailable)');
    assert.equal(tileSnapshot(current, data, { ...data, plan: { ...plan, computedOutputs: [] } }).comparison, '');
    assert.equal(count({ measure: current.measure ? undefined : { ...tile.measure, outputIndex: 2 } }), 0);
    for (const invalid of [{ timeAnalysis: undefined }, { timeAnalysis: { ...time, timezone: 'UTC' } },
      { timeDimensionIndex: 0 }, { computedOutputs: undefined }, { computedOutputs: computedOutputs.slice(1) },
      { computedOutputs: [...computedOutputs].reverse() }, { drillComponents: [] }, { outputLabels: outputLabels.slice(1) },
      { measure: { ...tile.measure, outputIndex: 2, calculation: share } }]) assert.equal(count(invalid), 0);
    for (const bad of [{ measureIndex: 1 }, { outputIndex: 2 }, { kind: 'comparison' }]) {
      assert.equal(count({ computedOutputs: computedOutputs.map((item, i) => i === 1 ? { ...item, ...bad } : item) }), 0);
    }
    assert.deepEqual(timeSeries(current, 'values', count({})), [{ column: 2, drill: 0 }, { column: 3, drill: null }]);
    for (const [metric, column] of [['change', 4], ['percent', 5], ['running', 6]]) {
      assert.deepEqual(timeSeries(current, metric, count({})), [{ column, drill: null }]);
    }
    assert.deepEqual(markSelection(current, [null, '2026-02-01', 10, 8, 2, 25, 18], 0),
      { dimensions: [{ ...region, value: null }, { ...date, value: '2026-02-01' }], measureIndex: 0 });
  }
});

test('date grouping alone and running totals without a comparison have no comparison series', () => {
  for (const runningTotal of [false, true]) {
    const timeAnalysis = { ...time, comparison: 'none', runningTotal };
    const current = { ...tile, timeAnalysis };
    const outputLabels = ['Region', 'Month', 'Sales'];
    const computedOutputs = [];
    if (runningTotal) {
      outputLabels.push('Running total');
      computedOutputs.push({ kind: 'running_total', outputIndex: 3, measureIndex: 0 });
    }
    const plan = { measure: { ...tile.measure, aggregate: 'sum', outputIndex: 2 }, outputLabels,
      timeAnalysis, timeDimensionIndex: 1, computedOutputs };
    assert.equal(resultMeasureCount(current, { plan, columns: outputLabels.map(name => ({ name })) }), 1);
    assert.deepEqual(timeSeries(current), [{ column: 2, drill: 0 }]);
    if (runningTotal) assert.deepEqual(timeSeries(current, 'running'), [{ column: 3, drill: null }]);
  }
});

test('inline comparisons retain a separate computed block per measure and their original drill indexes', () => {
  const inline = { ...tile, measure: null, measures: [{ ...sales.input, aggregate: 'avg' }, { ...region, aggregate: 'count' }] };
  assert.equal(errors(inline), '');
  assert.deepEqual(timeSeries(inline), [
    { column: 2, drill: 0 }, { column: 4, drill: null }, { column: 3, drill: 1 }, { column: 8, drill: null },
  ]);
  assert.deepEqual(timeSeries(inline, 'running'), [{ column: 7, drill: null }, { column: 11, drill: null }]);
});
