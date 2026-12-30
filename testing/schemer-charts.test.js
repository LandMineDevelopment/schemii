import assert from 'node:assert/strict';
import test from 'node:test';
import { linePath, lineSeries, lineTicks, measureTicks } from '../src/schemii/schemer/web/chart-dimensions.js';
import { completeDrillRoles, needsTileRepair, tileErrors, resultMeasureCount, visibleMeasures, drillSourceCount } from '../src/schemii/schemer/web/dashboard-state.js';
import { timeSeries } from '../src/schemii/schemer/web/time-analysis.js';
import { chartNotice, chartPreview } from '../src/schemii/schemer/web/chart-preview.js';

test('the 2,000-mark prefix counts displayed series and keeps complete groups in query order', () => {
  const result = { rows: Array.from({ length: 2000 }, (_, i) => [i, i]), complete: true };
  const tile = { kind: 'line', dimensions: [{}], measures: [{}], timeAnalysis: { comparison: 'previous_period' } };
  const preview = metric => chartPreview({ ...tile, measures: timeSeries(tile, metric) }, result);
  assert.equal(preview('change'), result);
  assert.equal(chartNotice('line', result, true), '');
  result.rows.push([null, 999999]);
  for (const [metric, size] of [['values', 1000], ['percent', 2000]]) {
    const visible = preview(metric);
    assert.equal(visible.rows.length, size);
    assert.equal(visible.rows.at(-1), result.rows[size - 1]);
    assert.equal(visible.cachedRows, 2001);
    assert.equal(visible.visualTruncated, true);
    assert.match(chartNotice('line', visible, true), /mark limit.*fresh query/);
    assert.doesNotMatch(chartNotice('line', visible, false), /Server|incomplete|Download|CSV/);
  }
  assert.deepEqual(result.rows.at(-1), [null, 999999]);
});

test('partial groups describe query order and the donut denominator independently of the chart cap', () => {
  const notice = state => chartNotice('donut', { rows: [[1, 3], [2, 7]], columns: [{ name: 'private.source' }], ...state }, false);
  for (const [state, expected] of [
    [{ loading: true }, /Loading/], [{ error: 'private.error' }, /interrupted/],
    [{ limitReached: true, reason: 'byte_limit' }, /Server preview/],
    [{ limitReached: true, reason: 'database_limit' }, /Database limit/],
    [{ limitReached: true, reason: 'browser_budget' }, /Browser cache limit/],
  ]) {
    const text = notice(state);
    assert.match(text, expected);
    assert.match(text, /first 2 groups.*left to right.*ascending.*nulls last.*displayed groups/);
    assert.doesNotMatch(text, /mark limit|private|top|Download|CSV/i);
  }
});

test('editing another tile preserves current visible calculation pins', () => {
  const tile = { kind: 'bar', dimensions: [{ table: 'orders', column: 'region' }], measures: [],
    measure: { id: 'share', modelRevision: 4 } };
  const sales = { id: 'sales', label: 'Sales', visibility: 'visible', aggregate: 'sum',
    input: { table: 'orders', column: 'sales', family: 'numeric' }, factKey: ['id'], additivity: 'additive',
    dimensions: tile.dimensions, requiredScopeIds: [] };
  const calculation = { id: 'share', label: 'Sales share', visibility: 'visible', operation: 'percent_of_total',
    numeratorId: sales.id, denominatorId: sales.id, denominatorGrain: 'total', filterScope: 'filtered' };
  const model = { revision: 4, definition: { measures: [sales], calculations: [calculation] } };
  assert.equal(needsTileRepair(tile, model), false);
  assert.equal(needsTileRepair(tile, { ...model, revision: 5 }), true);
  sales.visibility = 'hidden';
  assert.equal(needsTileRepair(tile, model), true);
  sales.visibility = 'visible';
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

test('nested saved calculations share dimensions and filter prompts, with one input per distinct base measure', () => {
  const fields = Array.from({ length: 64 }, (_, i) => ({ table: 'o', column: String(i) }));
  const sales = { id: 'sales', label: 'Sales', visibility: 'visible', aggregate: 'sum', input: { ...fields[0], family: 'numeric' },
    factKey: ['id'], additivity: 'additive', requiredScopeIds: ['open'], dimensions: fields };
  const orders = { ...sales, aggregate: 'count', id: 'orders', label: 'Orders', dimensions: fields.slice(1) };
  const ratio = { id: 'average', label: 'Average', operation: 'ratio', denominatorGrain: 'group', filterScope: 'filtered',
    numeratorId: sales.id, denominatorId: orders.id, visibility: 'visible' };
  const share = { ...ratio, id: 'share', label: 'Share', operation: 'percent_of_total', denominatorGrain: 'total',
    numeratorId: ratio.id, denominatorId: ratio.id };
  const model = { revision: 3, definition: { measures: [sales, orders], calculations: [share, ratio] } };
  const tile = { title: 'Shares', kind: 'bar', dimensions: fields.slice(1), measures: [], measure: { id: 'share', modelRevision: 3 } };
  const resolved = visibleMeasures(model).find(entry => entry.id === 'share');
  assert.deepEqual(resolved.dimensions, orders.dimensions);
  assert.deepEqual(resolved.requiredScopeIds, ['open']);
  assert.deepEqual(resolved.components, [sales, orders]);
  assert.equal(drillSourceCount(tile, resolved), 64);
  assert.match(tileErrors(tile, model).join(' '), /62 dimensions/);
  tile.dimensions.pop();
  assert.deepEqual(tileErrors(tile, model), []);
  tile.dimensions = [fields[0]];
  assert.equal(needsTileRepair(tile, model), true);
  assert.match(tileErrors(tile, model).join(' '), /incompatible/);
  for (const changes of [{ visibility: 'hidden' }, { numeratorId: 'missing' }, { numeratorId: share.id }, { denominatorGrain: 'total' }]) {
    model.definition.calculations = [share, { ...ratio, ...changes }];
    assert.deepEqual(visibleMeasures(model), [sales, orders]);
  }
});

test('the editor reserves both group and total operands of nested calculations', () => {
  const dimensions = Array.from({ length: 63 }, (_, i) => ({ table: 'fact', column: String(i) }));
  const measures = ['won', 'attempts'].map(id => ({ id, visibility: 'visible', aggregate: 'sum', dimensions,
    factKey: ['id'], requiredScopeIds: [], input: { table: 'fact', column: id, family: 'integer' } }));
  const rate = { id: 'rate', visibility: 'visible', operation: 'ratio', denominatorGrain: 'group',
    numeratorId: 'won', denominatorId: 'attempts', filterScope: 'filtered' };
  const share = { ...rate, id: 'share', operation: 'percent_of_total', denominatorGrain: 'total', denominatorId: 'won' };
  for (const [denominatorId, limit] of [['won', 62], ['rate', 61]]) {
    const result = { ...rate, id: 'result', numeratorId: 'share', denominatorId };
    const model = { revision: 3, definition: { measures, calculations: [share, rate, result] } };
    const tile = { title: 'Share', kind: 'bar', dimensions: dimensions.slice(0, limit), measures: [],
      measure: { id: 'result', modelRevision: 3 } };
    assert.deepEqual(tileErrors(tile, model), []);
    assert.equal(needsTileRepair(tile, model), false);
    tile.dimensions.push(dimensions[limit]);
    assert.ok(tileErrors(tile, model).some(error => error.includes(limit + ' dimensions')));
    assert.equal(needsTileRepair(tile, model), true);
  }
});

test('a composite drill requires distinct, labeled choices from the matching preview', () => {
  const tile = { kind: 'kpi', dimensions: [], measures: [], measure: { id: 'share', modelRevision: 2 } };
  const choice = { componentIndex: 0, label: 'Sales', role: 'Numerator and denominator', grain: 'total' };
  const calculation = { operation: 'percent_of_total', numeratorId: 'sales', denominatorId: 'sales',
    denominatorGrain: 'total', filterScope: 'filtered' };
  const plan = { outputLabels: ['Share'], drillAvailable: true, measure: { ...tile.measure, calculation, outputIndex: 0 } };
  const count = (drillComponents, changes) => resultMeasureCount(tile, { plan: { ...plan, drillComponents, ...changes }, columns: [{}] });
  assert.equal(count([choice]), 1);
  assert.equal(count([choice], { measure: { ...plan.measure, modelRevision: 3 } }), 0);
  assert.equal(count([choice], { measure: { ...tile.measure, outputIndex: 0, aggregate: 'sum' } }), 0);
  assert.equal(count(undefined, { drillAvailable: false }), 1);
  for (const options of [undefined, [], [null], [choice, choice], [{ ...choice, grain: 'other' }],
    [{ ...choice, componentIndex: 1 }], [{ ...choice, componentIndex: '0' }], [{ ...choice, role: '' }]]) assert.equal(count(options), 0);
  assert.equal(resultMeasureCount({ ...tile, measure: null, measures: [{}] },
    { plan: { drillComponents: [choice] }, columns: [{}] }), 0);
});

test('incomplete component paths cannot enable contributing records, including nested operands', () => {
  const complete = (...roles) => completeDrillRoles(roles.map(role => ({ role })));
  assert.equal(complete('Numerator and denominator'), true);
  assert.equal(complete('Numerator', 'Denominator / Numerator', 'Denominator / Denominator'), true);
  assert.equal(complete('Numerator'), false);
  assert.equal(complete('Numerator', 'Denominator / Denominator'), false);
  assert.equal(complete('Numerator', 'Numerator'), false);
  assert.equal(complete('Numerator', 'Denominator', 'Numerator and denominator'), false);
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
