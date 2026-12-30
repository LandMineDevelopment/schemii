import assert from 'node:assert/strict';
import { test } from 'node:test';
import { dashboardLink, parseTileLink } from '#model/dashboard-link.js';
import { checkAuthor, metricTile } from '../src/schemii/schemer/web/metric-handoff.js';

const modelId = 'model_' + 'a'.repeat(32);
const group = column => ({ table: 'sales', column });
const region = group('region'), channel = group('channel'), product = group('product');
const units = {
  id: 'units', label: 'Units sold', visibility: 'visible', factKey: ['id'],
  input: { ...group('quantity'), family: 'integer' }, aggregate: 'sum',
  dimensions: [region, product, channel], requiredScopeIds: ['completed'],
};
const orders = { ...units, id: 'orders', label: 'Orders', aggregate: 'count', dimensions: [channel, region] };
const ratio = {
  id: 'r&+/1', label: 'Units per order', visibility: 'visible', operation: 'ratio',
  numeratorId: 'units', denominatorId: 'orders', denominatorGrain: 'group', filterScope: 'filtered',
};
const model = { id: modelId, revision: 4, name: 'Private label', connectionId: 'private-connection',
  definition: { measures: [units, orders], calculations: [ratio], nodes: [{ id: 'sales', table: 'orders' }] } };
const draft = {
  measure: { id: ratio.id, modelRevision: 4 }, fields: [channel, region], root: 'sales',
  reportFilters: [{ label: 'secret', value: 'sample' }], selections: { completed: { values: { id: 123 } } },
  sql: 'SELECT 1', limit: 1,
};
const url = (changes = {}) => dashboardLink({ draft: { ...draft, ...changes }, model, ready: true });
const link = (changes = {}) => parseTileLink(new URL(url(changes), 'https://app.invalid').hash);

test('a revision-scoped link contains only IDs and restores the calculation’s ordered common dimensions', () => {
  assert.equal(url(), `/schemer#tile=${modelId}&revision=4&measure=r%26%2B%2F1&groups=%5B1%2C0%5D`);
  const tile = metricTile(link(), model);
  assert.equal(tile.title, ratio.label);
  assert.equal(tile.kind, 'aggregate');
  assert.deepEqual(tile.measure, draft.measure);
  assert.deepEqual(tile.dimensions, [channel, region].map(item => ({ ...item, aggregate: 'none' })));
  assert.deepEqual(tile.reportFilters, []);
  assert.deepEqual(tile.measures, []);
  assert.equal(tile.selections, undefined);
  assert.equal(tile.limit, 100);
  const total = metricTile(link({ fields: [], measure: { id: 'units', modelRevision: 4 } }), model);
  assert.equal(total.kind, 'kpi');
  assert.deepEqual(total.measure, { id: 'units', modelRevision: 4 });
});

test('dirty, unvalidated or stale previews and incompatible or duplicate groups cannot produce a link', () => {
  assert.throws(() => dashboardLink({ model, draft, definitionDirty: true }), /Save the model/);
  assert.throws(() => dashboardLink({ model, draft, ready: false }), /Check the preview/);
  assert.throws(() => url({ measure: { id: 'units', modelRevision: 3 } }), /revision 3/);
  for (const fields of [[product], [region, region], [{ ...region, aggregate: 'sum' }]]) {
    assert.throws(() => url({ fields }), /incompatible/);
  }
  assert.throws(() => url({ root: 'other' }), /fact table/);
  assert.throws(() => url({ measure: null }), /saved measure/);
});

test('rejects malformed, ambiguous or truncated routes without inferring a new target', () => {
  const valid = url().slice('/schemer'.length);
  for (const hash of ['#tile', valid.split('&groups')[0], valid + '&sql=1', valid + '&revision=4',
    valid.replace(modelId, '../other'), valid.replace('revision=4', 'revision=0'), valid.replace('revision=4', 'revision=9007199254740992'),
    ...['', '[1', '[1,1]', '[-1]', '[64]', '["a"]', '0', '[1.3]', '[01]']
      .map(value => valid.replace('%5B1%2C0%5D', encodeURIComponent(value)))]) {
    assert.throws(() => parseTileLink(hash), /invalid/);
  }
});

test('fresh model and field access must still match, without silently broadening or repinning', () => {
  assert.throws(() => metricTile(link(), { ...model, revision: 5 }), /v4.*v5/);
  assert.throws(() => metricTile(link(), { ...model, id: 'other' }), /different model/);
  const hidden = { ...model.definition, measures: [units, { ...orders, visibility: 'hidden' }] };
  assert.throws(() => metricTile(link(), { ...model, definition: hidden }), /unavailable/);
  assert.throws(() => metricTile({ ...link(), groups: [0, 2] }, model), /unavailable/);
  const catalog = { tables: [{ name: 'orders', columns: ['quantity', 'region', 'channel'].map(name => ({ name })) }] };
  assert.equal(metricTile(link(), model, catalog).dimensions.length, 2);
  const restricted = { ...model.definition, exposedFields: [units.input, channel] };
  assert.throws(() => metricTile(link(), { ...model, definition: restricted }, catalog), /unavailable/);
  catalog.tables[0].columns.shift();
  assert.throws(() => metricTile(link(), model, catalog), /unavailable/);
});

test('the same account must retain both author grants', () => {
  const account = { user: { id: 'owner' }, capabilities: ['schemoo:access', 'schemer:access', 'schemer:author'] };
  checkAuthor(account, 'owner');
  assert.throws(() => checkAuthor(account, 'viewer'), /author access/);
  for (const remove of account.capabilities) {
    assert.throws(() => checkAuthor({ ...account, capabilities: account.capabilities.filter(item => item !== remove) }, 'owner'), /author access/);
  }
});
