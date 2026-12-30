import assert from 'node:assert/strict';
import test from 'node:test';
import { appliedFilterSummary, createSlicerDraft, filterIssues } from '../src/schemii/schemer/web/filter-summary.js';

const start = { id: 'min', label: 'Start at', type: 'integer', defaultValue: '1' };
const range = { id: 'range', inputs: [start], conditions: [{ parameterId: start.id, operator: 'gte' }] };
const first = { id: 'first', label: 'First order', kind: 'required', alternatives: [range] };

test('invalid drafts point to the input and leave the previous selection and summary intact', () => {
  const model = { definition: { scopes: [first] } };
  const dashboard = { selections: { first: { values: { min: '555' } } } };
  const draft = createSlicerDraft(model, dashboard);
  draft.selections.first.values.min = 'bad';
  assert.deepEqual(filterIssues(draft), [{ key: '["first","min"]', message: 'First order: Start at requires a whole number.' }]);
  assert.deepEqual(appliedFilterSummary(draft.scopes, dashboard.selections), ['First order · Start at: 555']);
  assert.deepEqual(filterIssues(createSlicerDraft(model, dashboard)), []);
  for (const min of ['', null, 0, ' -1 ', '+9007199254740993']) {
    draft.selections.first.values.min = min;
    assert.deepEqual(filterIssues(draft), []);
  }
});

test('only active, bound inputs need a value and every integer in a list is checked', () => {
  const scope = { ...first, requirement: 'optional', alternatives: [
    { ...range, inputs: [{ ...start, defaultValue: '' }], conditions: [{ parameterId: 'min', operator: 'in' }] },
    { id: 'fixed', conditions: [{ fixed: true }], inputs: [] },
  ] };
  const selection = { values: { min: ['3', '2.5'] } };
  const draft = { scopes: [scope], selections: { first: selection } };
  assert.deepEqual(filterIssues(draft), []);
  selection.active = true;
  assert.match(filterIssues(draft)[0].message, /whole number/);
  selection.values.min = [];
  assert.match(filterIssues(draft)[0].message, /Choose a value/);
  selection.alternativeId = 'fixed';
  assert.deepEqual(filterIssues(draft), []);
});

test('an explicit model update uses the corrected draft only for the displayed revision', async () => {
  const { modelRevisionPatch, dashboardUpdate } = await import('../src/schemii/schemer/web/dashboard-state.js');
  const model = { id: 'orders', revision: 2, definition: { scopes: [first] } };
  const dashboard = { id: 'orders', revision: 4, modelRevision: 1, selections: { first: { values: { min: 'bad' } } } };
  const draft = createSlicerDraft(model, dashboard);
  draft.selections.first.values.min = '556';
  const patch = context => modelRevisionPatch(dashboard, model, context, draft.selections);
  const body = dashboardUpdate(dashboard, patch({ dashboard, model }));
  assert.deepEqual([body.expectedRevision, body.modelRevision, body.selections.first.values.min], [4, 2, '556']);
  assert.equal(dashboard.selections.first.values.min, 'bad');
  assert.throws(() => patch({ dashboard, model: { ...model, revision: 3 } }), /Refresh/);
});

test('viewer refresh keeps only personal overrides with the same filter contract', async () => {
  const { refreshedSelections } = await import('../src/schemii/schemer/web/dashboard-refresh.js');
  const second = { ...first, id: 'second', requirement: 'optional', bindingKey: 'v1' };
  const model = { definition: { scopes: [first, second] } };
  const saved = { first: { values: { min: '1' } }, second: { active: true, values: { min: '4' } } };
  const previous = { modelId: 'orders', selections: structuredClone(saved) };
  const next = { modelId: 'orders', optionalFilters: ['second'], selections: { first: { values: { min: '2' } } } };
  const refresh = () => refreshedSelections(previous, model, next, { definition: { scopes: [first, second] } }, saved);
  assert.deepEqual(refresh(), next.selections);
  previous.selections.second.values.min = '12';
  const merged = refresh();
  assert.deepEqual(merged, { ...next.selections, second: previous.selections.second });
  merged.second.values.min = '20';
  assert.equal(previous.selections.second.values.min, '12');
  assert.equal(saved.second.values.min, '4');
  const changed = { definition: { scopes: [first, { ...second, bindingKey: 'v2' }] } };
  assert.deepEqual(refreshedSelections(previous, model, next, changed, saved), next.selections);
  next.optionalFilters = [];
  assert.deepEqual(refresh(), next.selections);
});

test('coverage identifies forced, defaulted, unused and literal filters using only prompt labels', async () => {
  const { tileCoverage } = await import('../src/schemii/schemer/web/filter-coverage.js');
  const optional = { ...first, requirement: 'optional' };
  const fixed = { ...first, id: 'fixed', label: 'In stock',
    alternatives: [{ id: 'yes', inputs: [], conditions: [{ fixed: true }] }] };
  const prompts = [
    { scopeId: first.id, requirement: 'required', applied: true, appliedInputIds: ['min'], unusedInputIds: [] },
    { scopeId: fixed.id, requirement: 'required', applied: true, appliedInputIds: [], unusedInputIds: [] },
  ];
  const plan = { filterCoverage: { policyApplied: true, prompts } };
  const cache = { complete: true, rows: [], plan };
  const coverage = () => tileCoverage(cache, [optional, fixed], {});
  assert.deepEqual(coverage(), { empty: true, policy: true, forced: ['First order'], effects: [
    'First order (required here) · Applied Start at', 'In stock (required) · Applied',
  ] });
  Object.assign(prompts[0], { requirement: 'optional', applied: false, appliedInputIds: [], unusedInputIds: ['min'] });
  assert.match(coverage().effects[0], /optional\) · Not applied · Unused: Start at/);
  prompts[0].unusedInputIds = ['not-exposed'];
  assert.deepEqual(coverage(), { status: 'Filter details unavailable' });
  prompts[0].scopeId = 'hidden';
  assert.deepEqual(coverage(), { status: 'Filter details unavailable' });
  delete plan.filterCoverage;
  assert.deepEqual(coverage(), { status: 'Filter details unavailable' });
});

test('reset preview includes inactive prompts without unbound data or hidden choices', () => {
  const optional = { ...first, requirement: 'optional' };
  const selections = { first: { active: false, values: { min: '7', hidden: 'never' } }, hidden: { values: { min: 'never' } } };
  assert.deepEqual(appliedFilterSummary([optional], selections), []);
  assert.deepEqual(appliedFilterSummary([optional], selections, new Map(), true), ['First order · Start at: Off · 7']);
});

test('viewer refresh compares the selected alternative, activation and effective inputs', async () => {
  const { refreshedSelections } = await import('../src/schemii/schemer/web/dashboard-refresh.js');
  const other = { ...range, id: 'other', inputs: [{ ...start, id: 'max' }] };
  const scope = { ...first, requirement: 'optional', alternatives: [range, other] };
  const model = { definition: { scopes: [scope] } };
  const saved = { first: { alternativeId: 'range', values: { min: '1' } } };
  const previous = { modelId: 'm', selections: structuredClone(saved) };
  const next = { modelId: 'm', optionalFilters: ['first'], selections: {
    first: { active: true, alternativeId: 'range', values: { min: '9' } },
  } };
  const refresh = base => refreshedSelections(previous, model, next, model, base);
  const choice = previous.selections.first;
  choice.alternativeId = 'other';
  choice.values.max = '8';
  assert.deepEqual(refresh(saved), previous.selections);
  choice.alternativeId = 'range';
  assert.deepEqual(refresh(saved), next.selections);
  choice.active = false;
  assert.deepEqual(refresh({}), next.selections);
  choice.values = {};
  assert.deepEqual(refresh({}), next.selections);
  choice.active = true;
  assert.deepEqual(refresh({}), previous.selections);
  choice.active = false;
  choice.values.min = '2'; // A measure can force a prompt that is off on the dashboard.
  assert.deepEqual(refresh({}), previous.selections);
});
