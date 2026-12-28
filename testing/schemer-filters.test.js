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
