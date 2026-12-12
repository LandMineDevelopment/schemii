import test from 'node:test';
import assert from 'node:assert/strict';
import { refreshedSelections, staleModelMessage, viewerRequestSelections } from '../../src/schemii/schemer/web/dashboard-refresh.js';

const scope = (id, requirement = 'optional') => ({ id, kind: 'required', requirement, alternatives: [{ id: 'a', inputs: [{ id: 'value', type: 'text' }] }] });
const selection = value => ({ alternativeId: 'a', active: true, values: { value } });
const model = scopes => ({ definition: { scopes } });

test('applying a different viewer alternative submits only its inputs and leaves the draft intact', () => {
  const region = scope('region');
  region.alternatives.push({ id: 'byId', inputs: [{ id: 'id' }] });
  const selections = { region: { alternativeId: 'byId', active: true, values: { value: 'east', id: 2 } } };
  const applied = viewerRequestSelections([region], selections);
  assert.deepEqual(applied.region, { alternativeId: 'byId', active: true, values: { id: 2 } });
  assert.equal(selections.region.values.value, 'east');
});

test('refresh keeps compatible viewer filters and accepts new server defaults', () => {
  const scopes = [scope('region'), scope('required', 'required'), scope('new')];
  const previous = { modelId: 'm', selections: { region: selection('east'), required: selection('one') } };
  const next = { modelId: 'm', optionalFilters: ['region', 'new'], selections: { region: selection('west'), new: selection('default') } };
  const result = refreshedSelections(previous, model(scopes.slice(0, 2)), next, model(scopes));
  assert.deepEqual(result, { ...previous.selections, new: selection('default') });
  result.region.values.value = 'changed';
  assert.equal(previous.selections.region.values.value, 'east');
});

test('refresh drops removed filters and resets changed filter contracts or source models', () => {
  const before = [scope('removed'), scope('changed'), scope('unoffered')];
  const after = [scope('changed'), scope('unoffered')];
  after[0].alternatives[0].inputs[0].type = 'number';
  const previous = { modelId: 'm', selections: Object.fromEntries(before.map(s => [s.id, selection('old')])) };
  const next = { modelId: 'm', optionalFilters: ['changed'], selections: { changed: selection(42) } };
  assert.deepEqual(refreshedSelections(previous, model(before), next, model(after)), next.selections);
  assert.deepEqual(refreshedSelections(previous, model(before), { ...next, modelId: 'other' }, model(before)), next.selections);
});

test('identical visible controls reset only the viewer selection whose binding changed', () => {
  const before = [{ ...scope('region'), bindingKey: 'old' }, { ...scope('area'), bindingKey: 'same' }];
  const after = [{ ...scope('region'), bindingKey: 'new' }, before[1]];
  const previous = { modelId: 'm', selections: { region: selection('east'), area: selection('north') } };
  const next = { modelId: 'm', optionalFilters: ['region', 'area'], selections: { region: selection('west') } };
  assert.deepEqual(refreshedSelections(previous, model(before), next, model(after)),
    { ...next.selections, area: previous.selections.area });
});

test('stale report guidance gives viewers an achievable recovery step', () => {
  assert.match(staleModelMessage(false), /owner.*refresh/);
  assert.match(staleModelMessage(true), /Schemoo/);
});
