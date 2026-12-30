// Offline, mounted Schemoo → Schemer flow. Run with node testing/schemer-handoff.mjs.
import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import { test } from 'node:test';
import { modelFromCatalog } from '#model/model-draft.js';
import { desktop, editor, expect, phone, table } from './model-editor-fixture.js';
import { offlineReport, savedModelImpact } from './schemer-fixture.mjs';

const apiPath = '/api/v1/schemer/dashboards';
const id = 'model_' + 'a'.repeat(32), modelPath = '/api/v1/schemoo/models/' + id;
const region = { table: 'orders', column: 'region' };
const units = {
  id: 'm-1', label: 'Units sold', visibility: 'visible', input: { table: 'orders', column: 'units', family: 'integer' },
  aggregate: 'sum', factKey: ['id'], requiredScopeIds: [], dimensions: [region], units: '', displayFormat: 'auto',
};
const share = {
  id: 'c-1', label: 'Share of sales', visibility: 'visible', units: '', displayFormat: 'percent',
  operation: 'percent_of_total', numeratorId: units.id, denominatorId: units.id, denominatorGrain: 'total', filterScope: 'filtered',
};
const button = (page, name) => page.getByRole('button', { name, exact: true });
async function pick(page, name, option) {
  await page.getByRole('combobox', { name, exact: true }).click();
  await page.getByRole('option', { name: option, exact: true }).click();
}
async function capture(page, target, name) {
  assert(await target.evaluate(node => node.scrollWidth <= node.clientWidth), name + ' should fit');
  await page.mouse.move(0, 0);
  if (process.env.SCHEMII_SCREENSHOTS) {
    await page.screenshot({ path: `${process.env.SCHEMII_SCREENSHOTS}/${name}-${page.viewportSize().width}.png` });
  }
}

for (const viewport of [desktop, phone]) test(`Explore starts an unsaved pinned tile at ${viewport.width}px`, async t => {
  const orders = table('orders', ['id', 'region', 'units']);
  orders.columns[2].family = orders.columns[2].dataType = 'integer';
  const { page, api, $ } = await editor(t, { tables: [orders] });
  const context = page.context();
  await context.setOffline(true);
  context.setDefaultTimeout(1800);
  await page.setViewportSize(viewport);
  const model = { ...modelFromCatalog('Sales', 'source', 'main', api.catalog),
    id, database: api.catalog.database, revision: 3, layoutRevision: 1, exploreRevision: 2 };
  Object.assign(model.definition, { measures: [units], calculations: [share] });
  model.definition.scopes = [{ id: 'minimum', label: 'Minimum units', kind: 'required', requirement: 'required',
    alternatives: [{ id: 'above', label: 'At least', inputs: [{ id: 'count', label: 'Count', type: 'integer', defaultValue: '1' }],
      conditions: [{ table: 'orders', column: 'units', operator: 'gte', parameterId: 'count' }] }] }];
  model.explore.selections = { minimum: { alternativeId: 'above', values: { count: '4321' } } };
  Object.assign(model.explore, { fields: [], limit: 1, reportFilters: [{
    id: 'east', label: 'Private region', mode: 'rows', conditions: [{ ...region, operator: 'eq', value: 'East' }],
  }] });
  api.models = [model];
  const selected = viewport === phone ? units : share;
  const pin = { id: selected.id, modelRevision: 3 };
  const writes = [], reads = [], errors = [];
  let failContext = false, modelRevoked = false, maximumTiles = 20;
  const dashboard = { id: 'owned', ownerId: 'me', name: 'Order report', modelId: id,
    modelRevision: 3, revision: 8, tiles: [], selections: {} };
  const other = { ...dashboard, id: 'another', name: 'Another report' };
  let destinations = [dashboard, other], created, viewer = false, edit = true;
  await page.route('**' + modelPath + '**', route => {
    const req = route.request();
    const path = new URL(req.url()).pathname;
    if (req.method() === 'GET') return route.fulfill({ json: path.endsWith('/previews') ? { previews: [] } : model });
    if (!path.endsWith('/validate')) { errors.push(path); return route.abort(); }
    const { explore } = req.postDataJSON();
    const plan = api.validate().json;
    if (explore.measure) {
      const { operation, numeratorId, denominatorId, denominatorGrain, filterScope } = selected;
      plan.measure = {
        ...pin, label: selected.label, units: selected.units, displayFormat: selected.displayFormat,
        outputIndex: explore.fields.length, grain: { table: 'orders', keyCount: 1 },
        effectiveScopes: [{ id: 'minimum', alternativeId: 'above' }],
        ...(operation ? { calculation: { operation, numeratorId, denominatorId, denominatorGrain, filterScope },
          componentIds: [units.id], dimensions: units.dimensions } : { aggregate: units.aggregate }),
      };
    }
    return route.fulfill({ json: plan });
  });
  await context.route('**/*', route => {
    const req = route.request(), path = new URL(req.url()).pathname;
    const ok = json => route.fulfill({ json });
    const mounts = { '/assets/common/': 'common/web/assets/', '/schemoo-assets/': 'schemoo/web/', '/schemer-assets/': 'schemer/web/' };
    for (const [prefix, root] of Object.entries(mounts)) {
      if (path.startsWith(prefix)) return route.fulfill({ path: 'src/schemii/' + root + path.slice(prefix.length) });
    }
    if (path === '/schemer') return route.fulfill({ path: 'src/schemii/schemer/web/index.html' });
    if (path.endsWith('/auth/me')) return ok({ user: { username: 'tester', id: 'me' },
      capabilities: viewer ? ['schemer:access'] : modelRevoked ? ['schemer:access', 'schemer:author'] : api.capabilities });
    if (path === apiPath + '/models/' + id + '/impact') return ok(savedModelImpact(dashboard, model));
    if (path === '/api/v1/common/query-controls') return ok({ id: 'ctl_' + 'a'.repeat(32) });
    if (path.startsWith('/api/v1/common/query-controls/')) return ok({ state: 'confirmed' });
    if (path.endsWith('/executions/stream')) return route.fulfill({ body: '{"type":"start","tiles":[]}' });
    if (req.method() !== 'GET') {
      const body = req.postDataJSON();
      writes.push({ path, method: req.method(), body });
      if (path === apiPath && req.method() === 'POST') {
        created = { ...body, id: 'created', ownerId: 'me', revision: 1 };
        return ok(created);
      }
      if (path === apiPath + '/owned' && req.method() === 'PUT') return ok({ ...dashboard, ...body, revision: 9 });
      return route.abort();
    }
    reads.push(path);
    if (path === apiPath) return ok({ dashboards: [...destinations, { id: 'shared', name: 'View only' }]
      .map(({ name, id }) => ({ id, name, tileCount: 0 })) });
    if (path === modelPath) return ok(model);
    if (path === modelPath + '/dependencies') return ok({ dashboards: destinations.map(({ id, name }) => ({ id, name })) });
    if (path.endsWith('/context') && failContext) {
      failContext = false;
      return route.fulfill({ status: 503, json: { error: { code: 'unavailable', message: 'Temporarily unavailable.' } } });
    }
    if (path.endsWith('/context')) return ok({ maximumTiles, dashboard: path.includes('/created/') ? created : dashboard,
      model, catalog: api.catalog, permissions: { edit, drill: false, export: false } });
    if (path.endsWith('/ai/status')) return ok({ providers: [] });
    return route.abort();
  });
  await context.addInitScript(() => { window.originalUrl = location.href; });
  context.on('page', tab => tab.on('pageerror', error => errors.push(error.message)));
  await page.goto('https://model.invalid/schemoo?model=' + id);
  await $('#show-explore').click();
  await pick(page, 'Saved measure', selected.label);
  await pick(page, 'Grouping field', 'orders · region');
  await button(page, 'Add grouping field').click();
  await page.keyboard.press('Escape');
  await expect($('#run')).toBeEnabled();
  const action = button(page, 'Use in dashboard');
  await action.scrollIntoViewIfNeeded();
  await capture(page, $('#explore-pane'), 'explore');

  const route = `https://model.invalid/schemer#tile=${id}&revision=3&measure=${selected.id}&groups=%5B0%5D`;
  async function open(url) {
    const [tab] = await Promise.all([context.waitForEvent('page'), url
      ? page.evaluate(url => window.open(url, '_blank', 'noopener'), url) : action.click()]);
    await tab.setViewportSize(viewport);
    await tab.waitForLoadState();
    assert.equal(await tab.evaluate(() => window.originalUrl), url || route);
    assert.equal(await tab.evaluate(() => window.opener), null);
    return tab;
  }
  const tab = await open();
  const review = tab.getByRole('dialog', { name: 'Use in dashboard' });
  await expect(review).toContainText(selected.label);
  await expect(review).toContainText('orders · region');
  await expect(review).toContainText('Explore filters stay');
  await expect(review).not.toContainText('East');
  await expect(review).not.toContainText('4321');
  await expect(tab).toHaveURL('https://model.invalid/schemer');
  await tab.getByRole('combobox', { name: 'Your dashboard' }).click();
  await expect(tab.getByRole('option')).toHaveCount(2);
  await tab.getByRole('option', { name: dashboard.name }).click();
  await capture(tab, review, 'review');
  assert.deepEqual(writes, []);
  assert(!reads.some(path => path.endsWith('/context')));
  await button(tab, 'Start tile').click();
  const tile = tab.locator('.tile-editor');
  await expect(tile.getByLabel('Tile title')).toHaveValue(selected.label);
  await expect(tile.locator('.tile-measure')).toContainText('model v3');
  await expect(tile.locator('.field-output')).toContainText('orders · region');
  const back = tile.getByRole('link', { name: /Open saved model/ });
  await expect(back).toHaveAttribute('href', '/schemoo?model=' + id);
  await expect(back).toHaveAttribute('target', '_blank');
  await capture(tab, tile, 'tile');
  assert.deepEqual(writes, []);
  await tile.getByLabel('Tile title').fill('My draft');
  await tab.evaluate(hash => { location.hash = hash; }, new URL(route).hash);
  await expect(tab.locator('#notice')).toContainText('new tab');
  await expect(tile.getByLabel('Tile title')).toHaveValue('My draft');
  if (viewport === desktop) {
    await button(tab, 'Apply & run').click();
    await expect(tile).toHaveCount(0);
    assert.equal(writes.length, 1);
    const { method, body } = writes.pop();
    assert.equal(method, 'PUT');
    assert.equal(body.expectedRevision, 8);
    assert.deepEqual(body.selections, {});
    assert.deepEqual(body.tiles[0].measure, pin);
    assert.deepEqual(body.tiles[0].dimensions, [{ ...region, aggregate: 'none' }]);
    assert.deepEqual(body.tiles[0].reportFilters, []);
    assert.deepEqual(body.tiles[0].selections, {});
  } else {
    tab.once('dialog', dialog => dialog.accept());
    await button(tab, 'Cancel').click();
    await expect(tile).toHaveCount(0);
    assert.deepEqual(writes, []);
  }
  await tab.close();
  await expect($('#draft-status')).toContainText('unsaved', { ignoreCase: true });
  await expect($('.preview-output')).toContainText('region');
  await $('#model-name').fill('Unsaved rename');
  await expect(action).toHaveCount(0);

  if (viewport === phone) {
    destinations = [];
    const abandon = await open(route);
    await button(abandon, 'New dashboard').click();
    await abandon.getByLabel('Dashboard name').fill('Discard this');
    await abandon.keyboard.press('Escape');
    await expect(abandon.locator('#notice')).toContainText('creation canceled');
    await abandon.close();
    const fresh = await open(route);
    await expect(fresh.getByRole('dialog')).toContainText('no dashboards');
    await button(fresh, 'New dashboard').click();
    const create = fresh.getByRole('dialog', { name: 'Create dashboard' });
    await expect(create).toContainText('Sales v3');
    await create.getByLabel('Dashboard name').fill('Regional sales');
    model.revision++;
    await button(create, 'Create dashboard').click();
    await expect(create.getByRole('alert')).toContainText('now v4');
    assert.deepEqual(writes, []);
    model.revision--;
    failContext = true;
    await button(create, 'Create dashboard').click();
    await expect(fresh.locator('#notice')).toContainText('Saved “Regional sales”');
    await button(fresh, 'Retry').click();
    await expect(fresh.locator('.tile-editor')).toContainText('orders · region');
    assert.deepEqual(writes, [{ path: apiPath, method: 'POST', body: { name: 'Regional sales',
      modelId: id, modelRevision: 3, optionalFilters: [], selections: {}, tiles: [] } }]);
    await button(fresh, 'Cancel').click();
    await expect(fresh.locator('.tile-editor')).toHaveCount(0);
    await expect(fresh.locator('#dashboard-name')).toHaveText('Regional sales');
    assert.equal(writes.length, 1);
    await fresh.close();
  } else {
    destinations = [dashboard];
    maximumTiles = 1;
    dashboard.tiles = [{ id: 'existing', kind: 'kpi', title: 'Existing', measures: [], measure: pin,
      dimensions: [], detailFields: [], selections: {}, reportFilters: [], limit: 100 }];
    const full = await open(route);
    await button(full, 'Start tile').click();
    await expect(full.locator('#notice')).toContainText('full');
    await expect(full.locator('.tile-editor')).toHaveCount(0);
    assert.deepEqual(writes, []);
    await full.close();
    maximumTiles = 20;
    dashboard.tiles = [];
    const canceled = await open(route);
    await button(canceled, 'Cancel').click();
    await expect(canceled.locator('#notice')).toContainText('canceled');
    await expect(canceled).toHaveURL('https://model.invalid/schemer');
    await canceled.close();
    const broken = await open(route + '&extra=bad');
    await expect(broken.locator('#notice')).toContainText('invalid');
    await broken.close();
    const stale = await open(route.replace('revision=3', 'revision=2'));
    await expect(stale.getByRole('dialog')).toContainText('now v3');
    await expect(button(stale, 'Start tile')).toHaveCount(0);
    await stale.close();
    const deferred = await open(route);
    failContext = true;
    await button(deferred, 'Start tile').click();
    await expect(button(deferred, 'Retry')).toBeVisible();
    modelRevoked = true;
    await button(deferred, 'Retry').click();
    await expect(deferred.locator('#notice')).toContainText('author access');
    await expect(deferred.locator('.tile-editor')).toHaveCount(0);
    assert.deepEqual(writes, []);
    await deferred.close();
    modelRevoked = false;
    const revoked = await open(route);
    await expect(button(revoked, 'Start tile')).toBeEnabled();
    viewer = true;
    await button(revoked, 'Start tile').click();
    await expect(revoked.getByRole('dialog')).toContainText('author access');
    await revoked.close();
    const count = reads.filter(path => path.startsWith(modelPath)).length;
    const denied = await open(route);
    await expect(denied.locator('#notice')).toContainText('author access');
    assert.equal(reads.filter(path => path.startsWith(modelPath)).length, count);
    await denied.close();
    viewer = false;
    edit = false;
    const readOnly = await open(route);
    await button(readOnly, 'Start tile').click();
    await expect(readOnly.locator('#notice')).toContainText('edit access');
    await expect(readOnly.locator('.tile-editor')).toHaveCount(0);
    await readOnly.close();
    edit = true;
    dashboard.ownerId = 'another-owner';
    const foreign = await open(route);
    await button(foreign, 'Start tile').click();
    await expect(foreign.locator('#notice')).toContainText('edit access');
    await expect(foreign.locator('.tile-editor')).toHaveCount(0);
    await foreign.close();
    dashboard.ownerId = 'me';
    dashboard.modelRevision = 2;
    const repair = await open(route);
    await button(repair, 'Start tile').click();
    await expect(repair.locator('#update-dashboard-model')).toBeFocused();
    await expect(repair.locator('#review-dashboard-model')).toHaveAttribute('target', '_blank');
    await expect(repair.locator('.tile-editor')).toHaveCount(0);
    await repair.locator('#update-dashboard-model').click();
    await expect(repair.locator('.dashboard-repair')).toContainText('Review model');
    await repair.keyboard.press('Escape');
    await repair.close();
    const impact = await open('https://model.invalid/schemer?dashboard=owned');
    await expect(impact.locator('#dashboard-name')).toHaveText(dashboard.name);
    await expect(impact.getByRole('dialog')).toHaveCount(0);
    await impact.close();
    assert.deepEqual(writes, []);
  }
  assert.deepEqual(errors, []);
});

test('Dashboard configuration uses a fresh owner context and never runs or saves', async () => {
  const source = { connectionId: 'source', database: 'private-db', namespace: 'main' };
  const dashboard = { id: 'owned', name: 'Regional sales', revision: 8, modelId: id, modelRevision: 3,
    ownerId: 'tester', selections: {}, tiles: [{ id: 'regional', title: 'Units by region', kind: 'bar',
      dimensions: [region], measures: [{ ...units.input, aggregate: 'sum' }], detailFields: [], limit: 100,
      reportFilters: [{ mode: 'rows', conditions: [{ ...region, operator: 'ne', value: 'private-value' }] }] }] };
  const saved = { dashboard, permissions: { edit: true, export: false, drill: false },
    model: { ...source, id, ownerId: 'tester', name: 'Orders', revision: 3, definition: { scopes: [] } },
    catalog: { ...source, connectionRevision: 2, fingerprint: 'private-fingerprint', tables: [], relationships: [] } };
  const frames = [{ type: 'start', tiles: [{ tileId: 'regional', plan: { sql: 'private-sql' } }] },
    { type: 'rows', tileId: 'regional', columns: [{ name: 'Region' }, { name: 'Units' }],
      rows: [['North', 542], ['East', 430], ['West', 315], ['South', 264]] },
    { type: 'complete', tileId: 'regional', rowCount: 4 }, { type: 'end' }];
  let context = saved, pause, failure, author = true;
  await offlineReport(async (route, path) => {
    const ok = json => route.fulfill({ json });
    if (path.endsWith('/auth/me')) return ok({ user: { id: 'tester', username: 'tester' },
      capabilities: author ? ['schemer:access', 'schemer:author'] : ['schemer:access'] });
    if (path === apiPath) return ok({ dashboards: [{ id: dashboard.id, name: dashboard.name, tileCount: 1 }] });
    if (path === apiPath + '/owned/context') {
      if (pause) await pause;
      if (failure) return route.fulfill({ status: failure, json: { error: { message: 'private-error' } } });
      return ok(context);
    }
    if (path.endsWith('/executions/stream')) return route.fulfill({ body: frames.map(row => JSON.stringify(row)).join('\n') });
    if (path.endsWith('/ai/status')) return ok({ providers: [] });
    return route.abort();
  }, async page => {
    const action = button(page, 'Download dashboard configuration');
    const dialog = page.getByRole('dialog', { name: 'Dashboard handoff' });
    const confirm = button(page, 'Download JSON');
    const downloads = [], requests = [];
    await expect(page.locator('.tile-status')).toContainText(/\bcomplete\b/i);
    page.on('download', file => downloads.push(file));
    page.on('request', request => {
      const url = new URL(request.url());
      if (url.pathname.startsWith('/api/')) requests.push([request.method(), url.pathname + url.search]);
    });
    for (const viewport of [desktop, phone]) {
      await page.setViewportSize(viewport);
      await capture(page, page.locator('.dashboard-tools'), 'handoff-tools');
      await action.press('Enter');
      await expect(dialog).toContainText('Saved revision 8');
      await expect(dialog).toContainText('reauthorize');
      await expect(confirm).toBeInViewport({ ratio: 1 });
      await capture(page, dialog, 'handoff-dialog');
      await page.keyboard.press('Escape');
      await expect(action).toBeFocused();
    }
    assert.deepEqual(requests, []);
    await action.click();
    let resume;
    pause = new Promise(resolve => { resume = resolve; });
    await Promise.all([page.waitForRequest('**/owned/context?*'), confirm.press('Enter')]);
    await expect(confirm).toBeDisabled();
    await page.keyboard.press('Escape');
    await expect(action).toBeFocused();
    resume(); pause = null;
    await action.press('Enter');
    failure = 503;
    await confirm.press('Enter');
    await expect(dialog.getByRole('status')).toContainText('Try again');
    await expect(confirm).toBeFocused();
    failure = null;
    const [download] = await Promise.all([page.waitForEvent('download'), confirm.press('Enter')]);
    assert.equal(download.suggestedFilename(), 'dashboard-configuration.json');
    const data = await readFile(await download.path(), 'utf8');
    assert.doesNotMatch(data, /private-|owned|tester|Regional sales|orders|North|542/);
    assert.equal(JSON.parse(data).tiles[0].kind, 'bar');
    await expect(action).toBeFocused();
    assert.deepEqual(requests, Array(3).fill(['GET', apiPath + '/owned/context?includeDashboard=true']));

    for (const change of [
      c => { c.dashboard.revision++; }, c => { c.model.revision++; }, c => { c.dashboard.ownerId = 'another'; },
      c => { c.catalog.tables.push({ name: 'different' }); }, c => { c.model.definition.scopes.push({}); },
      c => { c.permissions.edit = false; },
      () => { failure = 403; },
    ]) {
      await action.press('Enter');
      context = structuredClone(saved);
      change(context);
      await confirm.press('Enter');
      await expect(dialog).toHaveCount(0);
      await expect(action).toBeHidden();
      context = saved; failure = null;
      await page.reload();
      await expect(action).toBeVisible();
    }
    await action.press('Enter');
    pause = new Promise(resolve => { resume = resolve; });
    await Promise.all([page.waitForRequest('**/owned/context?*'), confirm.press('Enter')]);
    await page.evaluate(() => window.dispatchEvent(new Event('schemii:sessionchange')));
    await expect(dialog).toHaveCount(0);
    await expect(action).toBeHidden();
    resume(); pause = null;
    author = false;
    context = { ...saved, permissions: { edit: false, export: true, drill: true } };
    await page.reload();
    await expect(page.locator('#dashboard-status')).toContainText('View only');
    await expect(action).toBeHidden();
    assert.equal(downloads.length, 1);
  });
});
