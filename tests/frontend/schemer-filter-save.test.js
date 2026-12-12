import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import vm from 'node:vm';
import { dashboardUpdate } from '../../src/schemii/schemer/web/dashboard-state.js';
import { DashboardStreams } from '../../src/schemii/schemer/web/dashboard-streams.js';
import { summaryOf, viewerRequestSelections } from '../../src/schemii/schemer/web/dashboard-refresh.js';
import { lostAccess } from '../../src/schemii/schemer/web/result-cache.js';
import { appliedFilterSummary, createSlicerDraft, missingValues } from '../../src/schemii/schemer/web/filter-summary.js';

const source = readFileSync(new URL('../../src/schemii/schemer/web/studio.js', import.meta.url), 'utf8');
const deferred = () => {
  let resolve, reject;
  const promise = new Promise((yes, no) => { resolve = yes; reject = no; });
  return { promise, resolve, reject };
};

function fixture({ useSlicers = false } = {}) {
  const nodes = [], ids = new Map(), writes = [], notices = [], renders = [];
  function element(tag, options = {}, children = []) {
    const node = {
      tag, ...options, textContent: options.text || '', children: [...children], open: false,
      append(...items) { this.children.push(...items); },
      replaceChildren(...items) { this.children = items; },
      setAttribute() {}, classList: { add() {}, remove() {} },
      querySelector() { return nodes.find(item => item.textContent === 'Cancel'); },
      showModal() { this.open = true; },
      close() { this.open = false; this.onclose?.(); },
      remove() { this.removed = true; },
    };
    nodes.push(node); return node;
  }
  const document = {
    addEventListener() {},
    getElementById(id) { if (!ids.has(id)) ids.set(id, element('div')); return ids.get(id); },
    querySelector() { return element('div'); },
    body: element('body'),
  };
  Object.defineProperty(document.getElementById('notice'), 'textContent', { set: value => notices.push(value) });
  const original = { id: 'dashboard-A', revision: 7, name: 'A', modelId: 'model', modelRevision: 2,
    optionalFilters: ['filter-a', 'filter-b'], selections: { 'filter-a': { active: true }, 'filter-b': { active: true }, required: { active: true } }, tiles: [] };
  const model = { id: 'model', revision: 2, definition: { scopes: [
    { id: 'filter-a', requirement: 'optional' }, { id: 'filter-b', requirement: 'optional' }, { id: 'required', kind: 'required', requirement: 'required' },
  ] } };
  const context = vm.createContext({
    document, window: { addEventListener() {} }, structuredClone, URLSearchParams,
    DashboardStreams, createTileGrid: () => ({}), summaryOf, viewerRequestSelections, lostAccess, AbortController,
    element, dashboardUpdate, appliedFilterSummary, createSlicerDraft, missingValues, currentAccount: () => new Promise(() => {}),
    disposeSelects() {}, renderParameterValues(_, controls) { context.controls = controls; },
    createProductAssistant: () => ({}), CacheBudget: class {}, initializeUi() {}, installProductNavigation() {},
    createIconButton: ({ label }) => element('button', { text: label }),
    requestJson: async (url, options) => {
      writes.push({ url, ...structuredClone(options) });
      return { ...original, ...options.body, revision: 8 };
    },
    original, sourceModel: model, renders, notices,
  });
  // Execute the complete studio module with imports supplied above. Rendering
  // and startup are replaced at their boundaries; the installed dialog handlers,
  // saving lock, dashboard persistence and revision payload run unchanged.
  vm.runInContext(source.replace(/^import .*;\n/gm, ''), context);
  vm.runInContext(`
    dashboard = original; model = sourceModel; library = [original];
    renderLibrary = () => {}; renderHeading = () => {};
    renderTiles = () => renders.push('tiles');
    runAll = async () => renders.push('run');
  `, context);
  if (!useSlicers) vm.runInContext("renderSlicers = () => renders.push('slicers');", context);
  const dialog = () => nodes.find(item => item.tag === 'dialog');
  const button = label => nodes.find(item => item.textContent === label);
  const open = () => document.getElementById('manage-dashboard-filters').onclick();
  const save = () => button('Save available filters').onclick();
  const switchDashboard = (id = 'dashboard-B', revision = 1) => vm.runInContext(`dashboard = { ...dashboard, id: ${JSON.stringify(id)}, revision: ${revision} };`, context);
  const stop = deferred();
  context.stop = stop;
  vm.runInContext('stopRuns = () => stop.promise;', context);
  return { context, nodes, writes, notices, renders, ids, original, model, dialog, button, open, save, switchDashboard, stop };
}

test('available-filter save owns the saving lock and cannot close while streams stop', async () => {
  const f = fixture(); f.open();
  const pending = f.save();
  assert.equal(f.ids.get('create-dashboard').disabled, true);
  f.button('Close dashboard filters').onclick({ stopPropagation() {} });
  f.button('Cancel').onclick();
  let prevented = false;
  f.dialog().oncancel({ preventDefault() { prevented = true; } });
  assert.equal(prevented, true);
  assert.equal(f.dialog().open, true);
  await f.save();
  assert.equal(f.writes.length, 0);
  f.stop.resolve(); await pending;
  assert.equal(f.writes.length, 1);
  assert.equal(f.writes[0].url, '/api/v1/schemer/dashboards/dashboard-A');
  assert.equal(f.writes[0].body.expectedRevision, 7);
  assert.equal(f.ids.get('create-dashboard').disabled, false);
  assert.equal(f.dialog().open, false);
});

for (const replacement of ['other dashboard', 'new revision']) {
  test(`available-filter save abandons a stale ${replacement} after stream shutdown`, async () => {
    const f = fixture(); f.open();
    const pending = f.save();
    f.switchDashboard(replacement === 'other dashboard' ? 'dashboard-B' : 'dashboard-A', 9);
    f.stop.resolve(); await pending;
    assert.equal(f.writes.length, 0);
    assert.deepEqual(f.renders, []);
    assert.equal(f.ids.get('create-dashboard').disabled, false);
  });
}

test('a closed filter dialog cannot resume a delayed save', async () => {
  const f = fixture(); f.open();
  const pending = f.save();
  f.dialog().close();
  f.stop.resolve(); await pending;
  assert.equal(f.writes.length, 0);
});

test('filter save snapshots choices and preserves required selections', async () => {
  const f = fixture(); f.open();
  const checkbox = f.nodes.find(item => item.attrs?.['aria-label'] === 'Offer filter-b');
  checkbox.checked = false; checkbox.onchange();
  const pending = f.save();
  f.stop.resolve(); await pending;
  assert.deepEqual(f.writes[0].body.optionalFilters, ['filter-a']);
  assert.deepEqual(f.writes[0].body.selections, { 'filter-a': { active: true }, required: { active: true } });
  assert.deepEqual(f.renders, ['slicers', 'tiles', 'run']);
  assert.equal(f.notices.at(-1), 'Available dashboard filters saved.');
});

test('failed filter persistence restores controls and can retry without losing choices', async () => {
  const f = fixture(); f.open();
  let attempts = 0;
  f.context.requestJson = async (url, options) => {
    f.writes.push({ url, ...structuredClone(options) });
    if (++attempts === 1) throw new Error('Revision conflict. Reopen this dashboard.');
    return { ...f.original, ...options.body, revision: 8 };
  };
  const pending = f.save(); f.stop.resolve(); await pending;
  assert.equal(f.dialog().open, true);
  assert.equal(f.button('Save available filters').disabled, false);
  assert.equal(f.ids.get('create-dashboard').disabled, false);
  assert.equal(f.nodes.find(item => item.attrs?.role === 'alert').textContent, 'Revision conflict. Reopen this dashboard.');
  assert.deepEqual(f.renders, []);
  await f.save();
  assert.equal(f.writes.length, 2);
  assert.deepEqual(f.writes[1].body, f.writes[0].body);
  assert.equal(f.dialog().open, false);
});

test('filter dialog rejects a dashboard replaced before Save is pressed', async () => {
  const f = fixture(); f.open(); f.switchDashboard();
  await f.save();
  assert.equal(f.writes.length, 0);
  assert.match(f.nodes.find(item => item.attrs?.role === 'alert').textContent, /Close this dialog and reopen/);
});

test('a late persistence response cannot redraw a replacement dashboard', async () => {
  const f = fixture(), response = deferred(); f.open();
  f.context.requestJson = async (url, options) => { f.writes.push({ url, ...structuredClone(options) }); return response.promise; };
  const pending = f.save(); f.stop.resolve();
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(f.writes.length, 1);
  f.switchDashboard();
  response.resolve({ ...f.original, revision: 8 }); await pending;
  assert.equal(vm.runInContext('dashboard.id', f.context), 'dashboard-B');
  assert.deepEqual(f.renders, []);
  assert.deepEqual(f.notices, []);
});

test('filter save releases its saving lock before result streams finish', async () => {
  const f = fixture(), refresh = deferred(); f.open();
  f.context.refresh = refresh;
  vm.runInContext('runAll = () => refresh.promise;', f.context);
  const pending = f.save(); f.stop.resolve();
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(f.dialog().open, false);
  assert.equal(f.ids.get('create-dashboard').disabled, false);
  refresh.resolve(); await pending;
});

test('failed stream shutdown preserves dashboard filters and releases dialog controls', async () => {
  const f = fixture(); f.open();
  const pending = f.save(); f.stop.reject(new Error('Could not close the query.')); await pending;
  assert.equal(f.writes.length, 0);
  assert.equal(f.dialog().open, true);
  assert.equal(f.button('Save available filters').disabled, false);
  assert.equal(f.ids.get('create-dashboard').disabled, false);
  assert.equal(f.nodes.find(item => item.attrs?.role === 'alert').textContent, 'Could not close the query.');
});

function slicerFixture({ edit = true } = {}) {
  const f = fixture({ useSlicers: true });
  f.stop.resolve();
  for (const scope of f.model.definition.scopes) {
    scope.alternatives = [{ id: 'default', conditions: [{ parameterId: 'region' }], inputs: [{ id: 'region' }] }];
  }
  f.original.selections.required.values = { region: 'HQ' };
  f.original.selections['filter-a'].active = f.original.selections['filter-b'].active = false;
  vm.runInContext(`permissions.edit = ${edit}; renderSlicers();`, f.context);
  const responses = [];
  f.context.requestJson = (url, options) => {
    const response = deferred();
    responses.push(response);
    f.writes.push({ url, ...structuredClone(options) });
    return response.promise;
  };
  return {
    ...f, responses,
    change(value) {
      const { draft, onChange } = f.context.controls;
      draft.selections.required = { ...draft.selections.required, values: { region: value } };
      onChange();
    },
    apply: () => f.ids.get('apply-slicers').onclick(),
    resolve(index = 0) {
      const { body } = f.writes[index];
      responses[index].resolve({ ...f.original, selections: structuredClone(body.selections), revision: body.expectedRevision + 1 });
    },
    summary: () => f.ids.get('filter-summary').children.map(node => node.textContent),
    dirty: () => vm.runInContext('slicersDirty', f.context),
    value: () => f.context.controls.draft.selections.required.values.region,
  };
}

test('repeated filter edits keep the controls and reuse the applied summary until Apply', async () => {
  const f = slicerFixture();
  const controls = f.context.controls;
  f.change('');
  await f.apply();
  assert.match(f.ids.get('slicer-status').textContent, /^Choose /);
  assert.equal(f.writes.length, 0);
  const summary = f.ids.get('filter-summary').children;
  f.change('North');
  assert.match(f.ids.get('slicer-status').textContent, /Filters changed.*Apply/);
  assert.equal(f.ids.get('filter-summary').children, summary);
  const pending = f.apply();
  f.resolve(); await pending;
  assert.equal(f.context.controls, controls);
  assert.deepEqual(f.summary(), ['Applied', 'Filter: North']);
  vm.runInContext("refreshDashboard = () => renders.push('refresh')", f.context);
  await f.apply();
  assert.equal(f.writes.length, 1);
  assert.equal(f.renders.at(-1), 'refresh');
});

test('Apply saves a snapshot and leaves newer filter edits in place for the next revision', async () => {
  const f = slicerFixture();
  f.change('North');
  const controls = f.context.controls;
  const pending = f.apply();
  assert.equal(f.ids.get('apply-slicers').disabled, true);
  f.change('South');
  await f.apply();
  assert.equal(f.writes.length, 1);
  assert.equal(f.writes[0].body.selections.required.values.region, 'North');
  f.resolve(); await pending;
  assert.equal(f.context.controls, controls);
  assert.equal(f.value(), 'South');
  assert.equal(f.dirty(), true);
  assert.deepEqual(f.summary(), ['Applied', 'Filter: North', 'Unapplied changes']);
  assert.equal(f.ids.get('apply-slicers').disabled, false);
  assert.match(f.ids.get('slicer-status').textContent, /Apply/);
  assert.equal(f.renders.includes('run'), false);

  const latest = f.apply();
  assert.equal(f.writes[1].body.expectedRevision, 8);
  assert.equal(f.writes[1].body.selections.required.values.region, 'South');
  f.resolve(1); await latest;
  assert.equal(f.dirty(), false);
  assert.deepEqual(f.summary(), ['Applied', 'Filter: South']);
  assert.equal(f.renders.filter(render => render === 'run').length, 1);
});

test('a failed Apply retains the latest draft, saved summary and revision for explicit retry', async () => {
  const f = slicerFixture();
  f.change('North');
  const pending = f.apply();
  f.change('South');
  f.responses[0].reject(new Error('Could not save filters.'));
  await pending;
  assert.equal(f.notices.at(-1), 'Could not save filters.');
  assert.equal(f.ids.get('apply-slicers').disabled, false);
  assert.equal(f.value(), 'South');
  assert.equal(f.dirty(), true);
  assert.deepEqual(f.summary(), ['Applied', 'Filter: HQ', 'Unapplied changes']);
  assert.equal(f.renders.includes('run'), false);
  const retry = f.apply();
  assert.equal(f.writes[1].body.expectedRevision, 7);
  assert.equal(f.writes[1].body.selections.required.values.region, 'South');
  f.resolve(1); await retry;
  assert.deepEqual(f.summary(), ['Applied', 'Filter: South']);
  assert.equal(f.notices.at(-1), '');
});

for (const outcome of ['success', 'failure']) {
  test(`a late Apply ${outcome} cannot reset or run a different dashboard`, async () => {
    const f = slicerFixture();
    f.change('North');
    const pending = f.apply();
    f.switchDashboard();
    vm.runInContext('renderSlicers();', f.context);
    f.change('New draft');
    const before = [...f.renders];
    if (outcome === 'success') f.resolve();
    else f.responses[0].reject(new Error('Old dashboard unavailable'));
    await pending;
    assert.equal(vm.runInContext('dashboard.id', f.context), 'dashboard-B');
    assert.equal(f.value(), 'New draft');
    assert.equal(f.dirty(), true);
    assert.deepEqual(f.renders, before);
    assert.deepEqual(f.notices, []);
    assert.equal(f.ids.get('apply-slicers').disabled, false);
  });
}

test('viewer Apply still updates the local dashboard without a write', async () => {
  const f = slicerFixture({ edit: false });
  f.change('Branch');
  await f.apply();
  assert.equal(f.writes.length, 0);
  assert.deepEqual(f.summary(), ['Applied', 'Filter: Branch']);
  assert.equal(f.dirty(), false);
  assert.equal(f.renders.at(-1), 'run');
});

test('a matching schema fingerprint cannot authorize a different report connection or column grant', async () => {
  const f = fixture();
  const catalog = { connectionId: 'current', connectionRevision: 3, fingerprint: 'unchanged',
    tables: [{ name: 'orders', columns: [{ name: 'amount' }] }] };
  f.context.sourceCatalog = catalog;
  vm.runInContext('catalog = sourceCatalog; streams.view = { dashboard };', f.context);
  const verify = () => vm.runInContext('verifyScope(streams.view, session.signal)', f.context);
  for (const edit of [false, true]) {
    const permissions = { edit, drill: true, export: true };
    vm.runInContext(`permissions = ${JSON.stringify(permissions)};`, f.context);
    const paired = { dashboard: f.original, model: f.model, permissions, catalog };
    f.context.requestJson = async () => paired;
    await verify();
    for (const change of [{ connectionId: 'reassigned' }, { connectionRevision: 4 },
      { tables: [{ name: 'orders', columns: [] }] }, { connectionRevision: undefined }]) {
      paired.catalog = { ...catalog, ...change };
      await assert.rejects(verify(), { code: 'report_source_mismatch' });
    }
  }
});
