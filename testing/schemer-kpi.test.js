import assert from 'node:assert/strict';
import test from 'node:test';
import { compareKpi, comparisonError } from '../src/schemii/schemer/web/kpi-comparison.js';
import { tileErrors } from '../src/schemii/schemer/web/dashboard-state.js';
import { sameQuery } from '../src/schemii/schemer/web/dashboard-refresh.js';

const target = { kind: 'target', value: '0.30', favorable: 'higher' };
const baseline = { kind: 'baseline', value: '-20', favorable: 'lower' };

test('compare the one raw value exactly, including decimal strings beyond safe integer precision', () => {
  assert.deepEqual(compareKpi(0.4, target), {
    actual: '0.4', reference: '0.3', difference: '+0.1', percent: '+33.33%', outcome: 'favorable',
  });
  const large = compareKpi('9007199254740993.0002', { ...target, value: '9007199254740993.0001' });
  assert.equal(large.difference, '+0.0001');
  assert.equal(large.percent, '<0.01% higher');
  assert.equal(large.outcome, 'favorable');
  assert.notEqual(large.actual, large.reference);
  assert.equal(compareKpi('3.00E-1', target).outcome, 'equal');
  assert.equal(compareKpi(1e-7, { ...target, value: '.0000002' }).difference, '-0.0000001');
  assert.equal(compareKpi('1e+2', { ...target, value: '+100' }).difference, '0');
});

test('relative variance uses the magnitude of the reference and never flips the signed change', () => {
  assert.deepEqual(compareKpi(-25, baseline), {
    actual: '-25', reference: '-20', difference: '-5', percent: '-25%', outcome: 'favorable',
  });
  assert.equal(compareKpi(-15, baseline).outcome, 'unfavorable');
  assert.equal(compareKpi(-15, baseline).percent, '+25%');
  assert.equal(compareKpi(-20, baseline).outcome, 'equal');
  assert.equal(compareKpi(-20, baseline).percent, '0%');
  assert.equal(compareKpi('-20.001', baseline).percent, '-0.01%');
  assert.equal(compareKpi(0, target).percent, '-100%');
  for (const value of ['0', '-.0', '+0.000']) {
    const zero = { ...target, value };
    assert.equal(compareKpi(0, zero).outcome, 'equal');
    assert.equal(compareKpi(0, zero).percent, null);
    assert.equal(compareKpi(-5, zero).percent, null);
    assert.equal(compareKpi(-5, zero).difference, '-5');
  }
});

test('missing, nonnumeric, ambiguous and unbounded values cannot signal performance', () => {
  for (const value of [null, undefined, true, '', ' ', '2,000', '0x10', '1%', '1e99999', 'NaN', Infinity,
    NaN, -Infinity, 2 ** 53, '9'.repeat(1025), ['0']]) {
    assert.equal(compareKpi(value, target), null);
  }
  for (const value of ['1e2', 1, '1\n', '9'.repeat(129), '1.', '1 000', '−2']) {
    assert.ok(comparisonError({ ...target, value }));
    assert.equal(compareKpi(0, { ...target, value }), null);
  }
  assert.ok(comparisonError({ ...target, favorable: '' }));
  assert.ok(comparisonError({ ...target, kind: 'invalid' }));
});

test('only numeric results may be compared and comparison edits invalidate retained rows', () => {
  const field = { table: 'o', column: 'name', aggregate: 'min' };
  const saved = { ...field, id: 'first', visibility: 'visible', input: { ...field, family: 'text' } };
  const model = { revision: 1, definition: { nodes: [{ id: 'o', table: 'orders' }], measures: [saved] } };
  const catalog = { tables: [{ name: 'orders', columns: [{ name: 'name', family: 'text' }] }] };
  const tile = { kind: 'kpi', title: 'Orders', measures: [field], dimensions: [] };
  const errors = patch => tileErrors({ ...tile, ...patch }, model, catalog).join(' ');
  assert.equal(errors({}), '');
  assert.match(errors({ comparison: target }), /numeric/);
  assert.match(errors({ comparison: target, measures: [], measure: { id: 'first', modelRevision: 1 } }), /numeric/);
  const compared = { ...tile, comparison: target, measures: [{ ...field, aggregate: 'count' }] };
  assert.equal(errors(compared), '');
  for (const comparison of [null, baseline, { ...target, favorable: 'lower' }, { ...target, value: '0.31' }]) {
    assert.equal(sameQuery(compared, { ...compared, comparison }), false);
  }
});
