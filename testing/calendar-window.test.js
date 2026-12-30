import test from 'node:test';
import assert from 'node:assert/strict';
import { calendarWindow, matchedWindow } from '../src/schemii/schemer/web/calendar-window.js';
import { appliedFilterSummary, createSlicerDraft, filterIssues } from '../src/schemii/schemer/web/filter-summary.js';

test('shortcuts span calendar days at the selected midnight including leap year and DST', () => {
  const instant = new Date('2024-03-01T02:00:00Z');
  assert.deepEqual(calendarWindow(1, 'UTC', true, instant), ['2024-03-01', '2024-03-02']);
  assert.deepEqual(calendarWindow(1, 'America/Puerto_Rico', false, instant), ['2024-02-29', '2024-02-29']);
  assert.deepEqual(calendarWindow(7, 'America/New_York', true, new Date('2024-03-11T03:30:00Z')), ['2024-03-04', '2024-03-11']);
  assert.deepEqual(calendarWindow(30, 'Pacific/Auckland', false, new Date('2025-12-31T11:30:00Z')), ['2025-12-03', '2026-01-01']);
  assert.throws(() => calendarWindow(1, 'Unknown/Time', false, instant), RangeError);
});

const window = { scopeId: 'period', alternativeId: 'dates', startId: 'a', endId: 'b', endExclusive: true };
const option = { id: 'dates',
  inputs: [{ id: 'b', type: 'date' }, { id: 'a', type: 'date', defaultValue: 'today - 7' }],
  conditions: [{ parameterId: 'a', operator: 'gte' }, { parameterId: 'b', operator: 'lt' }] };
const scope = { id: 'period', label: 'Orders', kind: 'required', alternatives: [option] };

test('requires an explicit server match for the visible prompts and their operators', () => {
  const match = (change, alternative = option) => matchedWindow([{ ...window, ...change }], 'period', alternative);
  assert.deepEqual(match({}), window);
  assert.equal(matchedWindow(undefined, 'period', option), undefined);
  for (const change of [{ scopeId: 'other' }, { alternativeId: 'other' }, { endId: 'a' },
    { endId: 'hidden' }, { endExclusive: false }, { endExclusive: undefined }]) {
    assert.equal(match(change), undefined);
  }
  assert.equal(match({}, { ...option, inputs: [option.inputs[1]] }), undefined);
  assert.equal(match({}, { ...option, inputs: [{ ...option.inputs[0], domain: {} }, option.inputs[1]] }), undefined);
});

test('bound-specific errors use effective values without changing defaults or saved selections', () => {
  const model = { definition: { scopes: [scope] }, dateWindows: [window] };
  const dashboard = { selections: { period: { values: { b: 'today' } } } };
  const draft = createSlicerDraft(model, dashboard);
  const check = (a, b) => {
    draft.selections.period.values = { a, b };
    return filterIssues(draft);
  };
  for (const start of ['', 'TODAY - 6 Days', 'today+1', ' 2024-02-29 ']) assert.deepEqual(check(start, 'today'), []);
  assert.match(check('2025-02-29', 'today')[0].message, /valid date/);
  assert.equal(check('bad date', '2024-12-31')[0].key, '["period","a"]');
  assert.equal(check('2024-11-05', '2024-11-01')[0].key, '["period","b"]');
  assert.match(check('2024-11-05', '2024-11-05')[0].message, /excluded/);
  assert.equal(check('2024-11-05', '')[0].key, '["period","b"]');
  assert.deepEqual(dashboard.selections.period.values, { b: 'today' });
  assert.match(appliedFilterSummary(draft.scopes, dashboard.selections)[0], /today - 7 until today .*excluded.*UTC/);
  assert.equal(option.dateWindow, undefined);
});

test('inclusive bounds allow one day and inactive optional filters are left alone', () => {
  const inclusive = { ...option, conditions: [option.conditions[0], { parameterId: 'b', operator: 'lte' }] };
  const model = { definition: { scopes: [{ ...scope, requirement: 'optional', alternatives: [inclusive] }] },
    dateWindows: [{ ...window, endExclusive: false }] };
  const draft = createSlicerDraft(model, { optionalFilters: ['period'], selections: {} });
  const selection = draft.selections.period = { values: { a: '2024-02-29', b: '2024-02-28' } };
  assert.deepEqual(filterIssues(draft), []);
  selection.active = true;
  assert.match(filterIssues(draft)[0].message, /on or after/);
  selection.values.b = selection.values.a;
  assert.deepEqual(filterIssues(draft), []);
  assert.match(appliedFilterSummary(draft.scopes, draft.selections)[0], /2024-02-29 through 2024-02-29/);
});

test('refresh keeps a personal date range only while the same calendar proof holds', async () => {
  const { refreshedSelections } = await import('../src/schemii/schemer/web/dashboard-refresh.js');
  const model = { definition: { scopes: [scope] }, dateWindows: [window] };
  const previous = { modelId: 'orders', selections: { period: { values: { a: '2024-02-29', b: '2024-03-01' } } } };
  const next = { modelId: 'orders', selections: { period: { values: { a: 'today - 7', b: 'today' } } } };
  const refresh = dateWindows => refreshedSelections(previous, model, next, { ...model, dateWindows }, {});
  assert.deepEqual(refresh([]), next.selections);
  assert.deepEqual(refresh([{ ...window, endExclusive: false }]), next.selections);
  assert.deepEqual(refresh([{ ...window, scopeId: 'other' }, window]), previous.selections);
});
