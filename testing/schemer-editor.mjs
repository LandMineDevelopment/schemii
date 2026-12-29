// Offline editor and library regression. Run with node testing/schemer-editor.mjs.
import assert from 'node:assert/strict';
import { expect } from '@playwright/test';
import { offlineReport } from './schemer-fixture.mjs';

const api = '/api/v1/schemer/dashboards';
const columns = [{ name: 'id', family: 'integer' }, { name: 'status', family: 'text' }, { name: 'spend', family: 'integer' }];
const catalog = { connectionId: 'archive', connectionRevision: 1, tables: [{ name: 'orders', columns }] };
const model = {
  id: 'm', name: 'Order books', connectionId: 'archive', revision: 1,
  connectionName: 'Archive', database: 'snapshot', namespace: 'main',
  definition: { scopes: [], nodes: [{ id: 'o', table: 'orders', label: 'Orders' }] },
};
const dashboard = { id: 'a', name: 'First dashboard', modelId: 'm', modelRevision: 1, revision: 1, selections: {}, tiles: [] };
let held, created, blocked = false, viewer = false, posts = 0;
async function response(route, path) {
  const ok = json => route.fulfill({ json });
  if (path === '/api/v1/auth/me') return ok({ user: { username: 'test' },
    capabilities: viewer ? ['schemer:access'] : ['schemer:access', 'schemer:author', 'schemoo:access'] });
  if (path === api && route.request().method() === 'POST') {
    posts++;
    created = { ...route.request().postDataJSON(), id: 'b', revision: 1 };
    blocked = true;
    return ok(created);
  }
  if (path === api) return ok({ dashboards: viewer && blocked ? [] : [dashboard, created].filter(Boolean)
    .map(({ id, name, tiles }) => ({ id, name, tileCount: tiles.length })) });
  if (path === api + '/a') {
    await new Promise(resolve => { held = resolve; });
    Object.assign(dashboard, route.request().postDataJSON(), { revision: dashboard.revision + 1 });
    return ok(dashboard);
  }
  if (path.endsWith('/context')) {
    if (blocked) return route.fulfill({ status: viewer ? 404 : 503, json: { error: { message: 'Cannot load.' } } });
    return ok({ dashboard: path.endsWith('/b/context') ? created : dashboard, model, catalog,
      permissions: { edit: !viewer, drill: false, export: false } });
  }
  if (path.endsWith('/executions/stream')) return route.fulfill({ body: '{"type":"start","tiles":[]}' });
  if (path === '/api/v1/schemoo/models') return ok({ models: [model] });
  if (path === '/api/v1/schemoo/models/m') return ok(model);
  return route.abort();
}

await offlineReport(response, async page => {
  const button = name => page.getByRole('button', { name, exact: true });
  const choose = async (name, value) => {
    const input = page.getByRole('combobox', { name, exact: true });
    await input.fill(value);
    await input.press('Enter');
  };
  async function finishSave() {
    const busy = page.locator('dialog[aria-busy=true]');
    await expect(busy).toBeVisible();
    await expect(busy.locator('input:enabled, button:enabled')).toHaveCount(0);
    await page.keyboard.press('Escape');
    await expect(busy).toContainText('Saving…');
    await expect.poll(() => typeof held).toBe('function');
    held(); held = null;
    await expect(busy).toHaveCount(0);
  }

  let prompts = 0;
  page.on('dialog', dialog => { prompts++; void dialog.accept(); });
  await expect(page.locator('#dashboard-source')).toHaveText('Order books · Archive.main');
  await button('Add tile').click();
  await page.keyboard.press('Escape');
  await expect(page.locator('.tile-editor')).toHaveCount(0);
  assert.equal(prompts, 0);
  await button('Add tile').click();
  await page.getByLabel('Tile title').fill('Status');
  await choose('Add dimensions', 'status');
  await expect(page.locator('.field-output')).toBeFocused();
  await page.keyboard.press('Tab');
  await expect(button('Remove Dimensions 1')).toBeFocused();
  await expect(page.locator('.field-output button')).toHaveCount(1);
  await choose('Add measures', 'id');
  await page.getByRole('tab', { name: 'Drill-through columns' }).press('Enter');
  await choose('Add drill-through columns', 'id');
  await expect(page.locator('.tile-editor-body')).toContainText('2 of 64 distinct');
  await button('Turn off drill and clear columns').press('Enter');
  await expect(page.getByRole('tab', { name: 'Drill-through columns' })).toBeFocused();
  await expect(page.locator('.tile-editor-body')).toContainText('No drill');
  await button('Apply & run').click();
  await finishSave();
  assert.deepEqual(dashboard.tiles[0].detailFields, []);
  await expect(button('Retry tile')).toBeVisible();
  await expect(page.locator('.tile-error')).not.toContainText('Refresh');

  // A saved grouped summary can be repaired without discarding its definition.
  model.definition.nodes.push({ id: 'summary', label: 'By order', table: 'orders',
    derivation: { kind: 'aggregate', source: 'o', groupBy: ['id'],
      outputs: [{ id: 'amount', label: 'Amount', operation: 'sum', column: 'spend' }] } });
  dashboard.tiles.push({ id: 'old', kind: 'kpi', title: 'Spend', dimensions: [], reportFilters: [],
    measures: [{ table: 'summary', column: 'amount', aggregate: 'none' }] });
  dashboard.tiles.push({ ...dashboard.tiles[1], id: 'by-order', title: 'By order' });
  await page.reload();
  await button('Edit Spend').press('Enter');
  await button('Next repair').press('Enter');
  await expect(page.locator('.tile-editor [role=alert]')).toContainText('aggregation report');
  assert.equal(held, null);
  if (process.argv[2]) await page.screenshot({ path: process.argv[2] + '/legacy.png' });
  await page.setViewportSize({ width: 390, height: 844 });
  await button('Remove Measures 1').press('Enter');
  await choose('Add measures', 'spend');
  await choose('Measure 1 aggregation', 'Sum');
  await expect(page.locator('.tile-editor [role=alert]')).toBeEmpty();
  if (process.argv[2]) await page.screenshot({ path: process.argv[2] + '/repair.png' });
  await button('Next repair').press('Enter');
  await expect(page.getByRole('textbox', { name: 'Tile title' })).toHaveValue('By order');
  assert.equal(held, null);
  await choose('Analytics view', 'Aggregation report');
  await button('Apply & run').press('Enter');
  await finishSave();
  assert.deepEqual(dashboard.tiles[1].measures, [{ table: 'o', column: 'spend', aggregate: 'sum' }]);
  assert.equal(dashboard.tiles[2].kind, 'aggregate');
  assert.equal(dashboard.tiles[2].measures[0].aggregate, 'none');
  await page.setViewportSize({ width: 1440, height: 900 });

  // A compatible model update and all legacy repairs must share one guarded PUT.
  const repaired = structuredClone(dashboard.tiles);
  model.revision = 2;
  dashboard.tiles[2].kind = 'kpi';
  const extra = Array.from({ length: 63 }, (_, i) => ({ name: 'extra' + i, family: 'text' }));
  columns.push(...extra);
  dashboard.tiles[0].detailFields = extra.map(({ name }) => ({ table: 'o', column: name, aggregate: 'none' }));
  const update = page.locator('#update-dashboard-model');
  const submit = page.locator('.tile-editor').getByRole('button', { name: 'Update to v2' });
  async function repairForUpdate() {
    await update.press('Enter');
    await page.getByRole('tab', { name: 'Drill-through columns' }).press('Enter');
    await button('Turn off drill and clear columns').press('Enter');
    await button('Next repair').press('Enter');
    await expect(page.getByLabel('Tile title')).toHaveValue('By order');
    await choose('Analytics view', 'Aggregation report');
    assert.equal(held, null);
  }
  await page.reload();
  await button('Edit By order').press('Enter');
  await expect(update).toBeFocused();
  await repairForUpdate();
  dashboard.revision++; // A competing save after the repair dialog opened.
  const original = structuredClone(dashboard);
  await submit.press('Enter');
  await expect(page.locator('.tile-editor [role=alert]')).toContainText('Refresh before updating');
  await button('Cancel').press('Enter');
  await expect(page.locator('.tile-editor')).toHaveCount(0);
  assert.equal(held, null);
  assert.deepEqual(dashboard, original);
  await page.reload();
  await repairForUpdate();
  if (process.argv[2]) await page.screenshot({ path: process.argv[2] + '/update.png' });
  await submit.press('Enter');
  await finishSave();
  assert.equal(dashboard.expectedRevision, original.revision);
  assert.equal(dashboard.revision, original.revision + 1);
  assert.equal(dashboard.modelRevision, 2);
  assert.deepEqual(dashboard.tiles, repaired);
  await expect(update).toBeHidden();

  await button('Rename dashboard').click();
  await page.getByLabel('Dashboard name').fill('Current dashboard');
  await button('Save name').click();
  await finishSave();
  await expect(page.locator('#dashboard-name')).toHaveText('Current dashboard');
  await button('Create dashboard').click();
  await page.getByLabel('Dashboard name').fill('Archive list');
  await choose('Schemoo model', 'Order books');
  await page.locator('.dashboard-dialog .primary').click();
  await expect(page.locator('#notice')).toContainText('Saved “Archive list”');
  await expect(page.locator('.dashboard-link[aria-current]')).toContainText('Archive list');
  await page.setViewportSize({ width: 390, height: 844 });
  await expect(page.locator('.dashboard-link[aria-current]')).toBeInViewport({ ratio: 1 });
  blocked = false;
  await button('Retry').click();
  await expect(page.locator('#dashboard-name')).toHaveText('Archive list');
  assert.equal(posts, 1);
  const gap = await page.evaluate(() => document.querySelector('.dashboard-heading').getBoundingClientRect().top
    - document.querySelector('.dashboard-library').getBoundingClientRect().bottom);
  assert.ok(gap > 0 && gap < 30);

  // Retiring the session between a model read and the create command
  // must close the editor without sending another dashboard mutation.
  await button('Create dashboard').click();
  await page.getByLabel('Dashboard name').fill('Retired draft');
  await choose('Schemoo model', 'Order books');
  await page.route('**/api/v1/schemoo/models/m', async route => {
    await page.evaluate(() => window.dispatchEvent(new Event('schemii:sessionchange')));
    await route.fulfill({ json: model });
  }, { times: 1 });
  await page.locator('.dashboard-dialog .primary').click();
  await expect(page.locator('.dashboard-dialog')).toHaveCount(0);
  await page.waitForLoadState('networkidle');
  assert.equal(posts, 1);

  viewer = true; created = null;
  await page.goto('https://schemer.invalid/schemer');
  await expect(button('Refresh dashboard')).toBeVisible();
  blocked = true;
  await button('Refresh dashboard').click();
  await expect(button('Refresh library')).toBeVisible();
  await expect(page.locator('#dashboard-list')).toContainText('No reports are currently available.');
  blocked = false;
  await button('Refresh library').click();
  await expect(page.locator('#dashboard-name')).toHaveText('Current dashboard');
  console.log('Editor saves, keyboard flow, library recovery, mobile layout and restored viewer access passed.');
});
