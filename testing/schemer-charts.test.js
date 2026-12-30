import assert from 'node:assert/strict';
import test from 'node:test';
import { linePath, lineSeries, lineTicks, measureTicks } from '../src/schemii/schemer/web/chart-dimensions.js';
import { needsTileRepair, tileErrors, resultMeasureCount } from '../src/schemii/schemer/web/dashboard-state.js';
import { timeSeries } from '../src/schemii/schemer/web/time-analysis.js';

test('editing another tile preserves current visible calculation pins', () => {
  const tile = { kind: 'bar', dimensions: [{ table: 'orders', column: 'region' }], measures: [],
    measure: { id: 'share', modelRevision: 4 } };
  const calculation = { id: 'share', visibility: 'visible', operation: 'percent_of_total' };
  const model = { revision: 4, definition: { calculations: [calculation] } };
  assert.equal(needsTileRepair(tile, model), false);
  assert.equal(needsTileRepair(tile, { ...model, revision: 5 }), true);
  calculation.visibility = 'hidden';
  assert.equal(needsTileRepair(tile, model), true);
});

test('a model measure takes one output and one distinct input even when the input is a drill column', () => {
  const fields = Array.from({ length: 65 }, (_, index) => ({ table: 'o', column: String(index) }));
  const measure = { id: 'spend', visibility: 'visible', aggregate: 'sum', input: fields[0], dimensions: fields.slice(1) };
  const model = { revision: 2, definition: { measures: [measure] } };
  const tile = { title: 'Sales', kind: 'bar', dimensions: fields.slice(1, 64), measure: { id: 'spend', modelRevision: 2 },
    detailFields: [fields[0]] };
  const issues = changes => tileErrors({ ...tile, ...changes }, model).join(' ');
  assert.equal(issues({}), '');
  assert.equal(issues({ kind: 'kpi', dimensions: [], measures: [] }), '');
  assert.match(issues({ dimensions: fields.slice(1) }), /64 output/);
  assert.match(issues({ detailFields: [fields[64]] }), /64 distinct/);
  assert.match(issues({ dimensions: [fields[0]] }), /incompatible/);
  assert.match(issues({ timeAnalysis: fields[1] }), /time analysis/);
  assert.match(issues({ measures: [fields[1]] }), /inline measures/);
  assert.equal(needsTileRepair(tile, model), false);
  assert.equal(needsTileRepair(tile, { ...model, revision: 3 }), true);
  measure.aggregate = 'min';
  measure.input = { ...fields[0], family: 'text' };
  assert.match(issues({}), /numeric measure/);
  assert.equal(issues({ kind: 'aggregate' }), '');
  measure.visibility = 'hidden';
  assert.match(issues({}), /choose a saved measure again/i);
});

test('a redacted measure needs one labeled result after the dimensions and never implies count ticks', () => {
  const tile = { kind: 'line', dimensions: [{ table: 'o', column: 'day' }], measures: [] };
  const result = { plan: { outputLabels: ['Day', 'Sales'] }, columns: [{ name: 'Day' }, { name: 'Sales' }] };
  assert.deepEqual(timeSeries(tile, 'values', resultMeasureCount(tile, result)), [{ column: 1, drill: 0 }]);
  assert.deepEqual(measureTicks(tile, 'values', 0, 1), [0, .25, .5, .75, 1]);
  for (const outputLabels of [undefined, ['Sales'], ['Day', ''], ['Day', 'Sales', 'More']]) {
    assert.equal(resultMeasureCount(tile, { ...result, plan: { outputLabels } }), 0);
  }
  assert.equal(resultMeasureCount(tile, { ...result, columns: [] }), 0);
  assert.equal(resultMeasureCount(tile, { ...result, plan: { ...result.plan, measure: { id: 'other' } } }), 0);
});

test('count ticks keep whole units on both axes without rounding percentages or continuous measures', () => {
  const tile = { measures: [{ aggregate: 'count' }, { aggregate: 'count_distinct' }] };
  assert.deepEqual(measureTicks(tile, 'values', 0, 50), [0, 10, 20, 30, 40, 50]);
  assert.deepEqual(measureTicks(tile, 'values', 0, 1), [0, 1]);
  assert.deepEqual(measureTicks(tile, 'values', 0, 5, 2), [0, 5]);
  assert.deepEqual(measureTicks(tile, 'running', 0, 6, 2), [0, 3, 6]);
  assert.deepEqual(measureTicks(tile, 'change', -2, 1), [-2, -1, 0, 1]);
  assert.deepEqual(measureTicks(tile, 'percent', 0, 1), [0, .25, .5, .75, 1]);
  tile.measures.push({ aggregate: 'avg' });
  assert.deepEqual(measureTicks(tile, 'values', 0, 5, 2), [0, 2.5, 5]);
});

const field = { table: 'orders', column: 'ordered_at' };
const tile = { dimensions: [field], timeAnalysis: { ...field, granularity: 'month' } };
const path = (series, index) => linePath(series[index].points, series[index].column, x => x, y => y).trim();

test('absence of May breaks the period line without adding a row or a comparison mark', () => {
  const rows = [['2026-03-01', 49, 45], ['2026-04-01', 15, 49], ['2026-06-01', 4, null]];
  const { axis, series } = lineSeries(tile, { rows, columns: [] }, [{ column: 1, drill: 0 }, { column: 2, drill: null }]);
  assert.equal(path(series, 0), 'M0,49 L1,15 M3,4');
  assert.equal(path(series, 1), 'M0,45 L1,49');
  assert.equal(series[0].points.at(-1).row, rows[2]);
  assert.equal(axis.length, rows.length);
});

test('calendar gaps use the configured bucket unit and stay sparse even across centuries', () => {
  for (const [granularity, dates, expected] of [
    ['day', ['2024-02-28', '2024-02-29', '2024-03-02'], [0, 1, 3]],
    ['week', ['2026-03-01', '2026-03-08', '2026-03-22'], [0, 1, 3]],
    ['month', ['2025-12-01', '2026-01-01', '2026-03-01'], [0, 1, 3]],
    ['year', ['0001-01-01', '9999-01-01'], [0, 9998]],
  ]) {
    const grouped = { ...tile, timeAnalysis: { ...field, granularity } };
    const { axis } = lineSeries(grouped, { rows: dates.map(value => [value, 1]), columns: [] }, [{ column: 1 }]);
    assert.deepEqual(axis.map(point => point.index), expected);
  }
});

test('date-like categories stay categorical when a different dimension is grouped by time', () => {
  const grouped = { ...tile, dimensions: [{ table: 'orders', column: 'code' }, field] };
  const rows = [['2026-01-01', '2024-01-01', 2], ['2026-06-01', '2024-01-01', 3]];
  const { series } = lineSeries(grouped, { rows, columns: [] }, [{ column: 2 }]);
  assert.equal(path(series, 0), 'M0,2 L1,3');
});

test('tick labels keep both endpoints and leave enough space for the full date', () => {
  const axis = Array.from({ length: 13 }, (_, index) => ({ index })).filter(({ index }) => index !== 11);
  for (const width of [180, 240, 480, 1200]) {
    const ticks = lineTicks(axis, width);
    assert.equal(ticks[0], axis[0]);
    assert.equal(ticks.at(-1), axis.at(-1));
    for (let i = 1; i < ticks.length; i++) assert.ok((ticks[i].index - ticks[i - 1].index) * width / 12 >= 88);
  }
  assert.deepEqual(lineTicks([axis[0]], 240), [axis[0]]);
});
