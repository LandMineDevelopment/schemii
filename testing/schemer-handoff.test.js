import assert from 'node:assert/strict';
import { test } from 'node:test';
import { dashboardHandoff } from '../src/schemii/schemer/web/dashboard-handoff.js';

function fixture() {
  const target = { connectionId: 'private-connection', database: 'private-db', namespace: 'private-schema' };
  const region = { table: 'private-alias', column: 'private-region' };
  const date = { ...region, column: 'private-date' };
  const value = { ...region, column: 'private-sales', aggregate: 'sum' };
  const filter = { id: 'private-filter', kind: 'conditional', requirement: 'optional', alternatives: [{
    id: 'private-choice', label: 'private-label',
    inputs: [{ id: 'private-prompt', type: 'date', defaultValue: 'private-default' }],
    conditions: [{ ...date, operator: 'gte', parameterId: 'private-prompt', domain: { table: 'private-domain' } }],
  }] };
  const selections = { [filter.id]: { alternativeId: 'private-choice', active: true, values: { 'private-prompt': 'private-value' } } };
  const measure = { id: 'private-measure', label: 'private-label', units: 'private-unit', visibility: 'visible',
    input: { ...value, family: 'integer' }, aggregate: 'sum', dimensions: [region, date], timeField: date,
    factKey: ['private-key'], requiredScopeIds: [filter.id], displayFormat: 'number', additivity: 'additive' };
  const share = { id: 'private-share', operation: 'percent_of_total', visibility: 'visible', displayFormat: 'percent',
    numeratorId: measure.id, denominatorId: measure.id, denominatorGrain: 'total', filterScope: 'filtered' };
  const ratio = { ...share, id: 'private-ratio', operation: 'ratio', numeratorId: share.id, denominatorGrain: 'group' };
  const model = { ...target, id: 'private-model', ownerId: 'private-user', revision: 4, explore: { selections },
    definition: { scopes: [filter], measures: [measure, { ...measure, id: 'private-unused' }], calculations: [share, ratio] } };
  const tile = { kind: 'line', title: 'private-title', dimensions: [date], measures: [value], detailFields: [region],
    selections, limit: 80, reportFilters: [{ id: 'private-rule', label: 'private-label', mode: 'exists', conditions: [
      { ...region, operator: 'in', value: ['private-literal'], allowNull: true },
      { ...value, operator: 'gt', compareColumn: 'private-key' },
    ] }], sql: 'private-query', executionId: 'private-run', rows: [['private-sample']], notes: 'private-notes' };
  const pin = id => ({ id, modelRevision: model.revision });
  const tiles = [
    { ...tile, timeAnalysis: { ...date, granularity: 'week', timezone: 'America/Puerto_Rico',
      comparison: 'prior_year', weekStart: 'sunday', runningTotal: true, notes: 'private-note' } },
    { ...tile, kind: 'detail', dimensions: [], measures: [] },
    { ...tile, kind: 'bar', dimensions: [region] },
    { ...tile, kind: 'aggregate', dimensions: [region], measures: [], measure: pin(measure.id) },
    { ...tile, kind: 'donut', dimensions: [region], measures: [], measure: pin(share.id) },
    { ...tile, kind: 'kpi', dimensions: [], measures: [], measure: pin(ratio.id),
      comparison: { kind: 'target', favorable: 'lower', value: '8888.33' } },
    { ...tile, kind: 'pivot', dimensions: [date, region], measures: [], measure: pin(measure.id),
      pivot: { rowTotals: true, columnTotals: false, grandTotal: true } },
  ].map((item, i) => ({ ...item, id: 'private-tile-' + i }));
  const dashboard = { id: 'private-dashboard', name: 'private-name', ownerId: model.ownerId,
    revision: 7, modelId: model.id, modelRevision: 4, selections, optionalFilters: [filter.id], tiles };
  return { dashboard, model, catalog: { ...target, password: 'private-password' },
    permissions: { edit: true, grant: 'private-grant' } };
}

test('A handoff is deterministic under renaming and contains only local bindings and structural settings', () => {
  const context = fixture();
  const file = dashboardHandoff(context);
  const bytes = JSON.stringify(file);
  assert.doesNotMatch(bytes, /private-|8888|ownerId|executionId|defaultValue|alternativeId|password/);
  const renamed = JSON.parse(JSON.stringify(context).replaceAll('private-', 'changed-').replace('8888.33', '199'));
  renamed.dashboard.selections = {};
  assert.equal(JSON.stringify(dashboardHandoff(renamed)), bytes);
  assert.equal(file.version, 1);
  assert.ok(file.requiresRebinding && file.requiresRevalidation && file.requiresReauthorization && file.requiresResave);
  assert.deepEqual(file.tiles.map(item => item.kind), ['line', 'detail', 'bar', 'aggregate', 'donut', 'kpi', 'pivot']);
  const [line, detail, bar, aggregate, donut, kpi, pivot] = file.tiles;
  assert.deepEqual(pivot.pivot, { rowTotals: true, columnTotals: false, grandTotal: true });
  assert.deepEqual(pivot.measure, aggregate.measure);
  assert.deepEqual(pivot.dimensions, [line.dimensions[0], bar.dimensions[0]]);
  assert.deepEqual(line.timeAnalysis, { field: line.dimensions[0], granularity: 'week', timezone: 'America/Puerto_Rico',
    weekStart: 'sunday', comparison: 'prior_year', runningTotal: true });
  assert.deepEqual(bar.dimensions, detail.detailFields);
  assert.notDeepEqual(bar.dimensions, line.dimensions);
  const [base, share, ratio] = file.measures;
  assert.equal(file.measures.length, 3);
  assert.deepEqual(aggregate.measure, { ref: base.ref, modelRevision: 4 });
  assert.deepEqual(line.measures, [{ field: base.input, aggregate: 'sum' }]);
  assert.deepEqual([donut.measure.ref, kpi.measure.ref], [share.ref, ratio.ref]);
  assert.deepEqual([ratio.numerator, ratio.denominator, share.numerator, share.denominator], [share.ref, base.ref, base.ref, base.ref]);
  assert.equal(share.displayFormat, 'percent');
  assert.equal(share.denominatorGrain, 'total');
  assert.deepEqual(kpi.comparison, { kind: 'target', favorable: 'lower', requiresValue: true });
  assert.deepEqual(base.requiredFilters, file.optionalFilters);
  assert.deepEqual(base.requiredFilters, [file.scopes[0].ref]);
  const alt = file.scopes[0].alternatives[0];
  assert.equal(alt.conditions[0].input, alt.inputs[0].ref);
  assert.deepEqual(alt.conditions[0].field, base.timeField);
  assert.deepEqual(line.reportFilters, [{ mode: 'exists', conditions: [
    { field: bar.dimensions[0], operator: 'in', allowNull: true, requiresValue: true },
    { field: base.input, operator: 'gt', allowNull: false, compareField: base.factKey[0] },
  ] }]);
});

test('Pivot handoff retains the non-additive operation, ordered axes and total settings', () => {
  for (const aggregate of ['avg', 'count_distinct']) {
    const context = fixture();
    const tile = context.dashboard.tiles.at(-1);
    context.dashboard.tiles = [tile];
    const measure = context.model.definition.measures[0];
    Object.assign(measure, { aggregate, additivity: 'non_additive' });
    const file = dashboardHandoff(context);
    const [base] = file.measures, [pivot] = file.tiles;
    assert.equal(base.aggregate, aggregate);
    assert.equal(base.additivity, 'non_additive');
    assert.deepEqual(pivot.measure, { ref: base.ref, modelRevision: 4 });
    assert.deepEqual(pivot.dimensions, base.dimensions.toReversed());
    assert.deepEqual(pivot.pivot, tile.pivot);
    assert.doesNotMatch(JSON.stringify(file), /private-/);
    measure.additivity = 'additive';
    assert.throws(() => dashboardHandoff(context), /Review the saved tiles/);
  }
});

test('Refuse stale, unavailable or ambiguous bindings and unrecognized output values', () => {
  for (const change of [
    c => { c.permissions.edit = false; }, c => { c.model.ownerId = 'another'; },
    c => { c.catalog.database = 'other'; }, c => { c.dashboard.modelRevision--; },
    c => { c.dashboard.tiles[4].measure.modelRevision--; }, c => { c.model.definition.measures[0].visibility = 'hidden'; },
    c => { c.model.definition.calculations[0].numeratorId = 'missing'; },
    c => { c.model.definition.calculations[1].numeratorId = 'private-ratio'; },
    c => { c.dashboard.tiles[0].kind = 'private'; }, c => { c.dashboard.tiles[0].limit = 'private'; },
    c => { c.dashboard.tiles[0].timeAnalysis.timezone = 'private'; },
    c => { c.dashboard.tiles[6].pivot.extra = 'private'; },
    c => { c.dashboard.tiles[6].measure = c.dashboard.tiles[4].measure; },
    c => { c.dashboard.tiles[6].dimensions.pop(); },
    c => { c.model.definition.calculations[0].displayFormat = 'private'; },
    c => { c.dashboard.tiles[1].reportFilters[0].conditions[0].operator = 'private'; },
  ]) {
    const context = fixture();
    change(context);
    assert.throws(() => dashboardHandoff(context), String(change));
  }
});

test('nested pivot handoff preserves only the ordered bindings and independent totals', () => {
  const context = fixture(), measure = context.model.definition.measures[0], tile = context.dashboard.tiles[6];
  const [region, date] = measure.dimensions;
  const city = { ...region, column: 'private-city' }, channel = { ...region, column: 'private-channel' };
  measure.dimensions = [region, date, city, channel];
  tile.dimensions = [date, channel, region, city];
  tile.pivot = { ...tile.pivot, rowLevels: 2, columnLevels: 2, rowSubtotals: false };
  const file = dashboardHandoff(context);
  assert.deepEqual(file.tiles[6].pivot, { ...tile.pivot, columnSubtotals: true });
  assert.deepEqual(file.tiles[6].dimensions, [1, 3, 0, 2].map(i => file.measures[0].dimensions[i]));
  assert.doesNotMatch(JSON.stringify(file), /private-/);
  tile.pivot.columnLevels = 1;
  assert.throws(() => dashboardHandoff(context));
});
