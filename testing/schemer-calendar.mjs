// Offline routed Chromium. Run with node testing/schemer-calendar.mjs [private capture directory].
import assert from 'node:assert/strict';
import { expect as baseExpect } from '@playwright/test';
import { offlineReport } from './schemer-fixture.mjs';

const expect = baseExpect.configure({ timeout: 1600 });
const api = '/api/v1/schemer/dashboards';
const period = { id: 'orders', label: 'Order dates', kind: 'required', requirement: 'required',
  alternatives: [{ id: 'dates', label: 'Date range', inputs: [
    { id: 'start', label: 'From', type: 'date', defaultValue: 'today - 7' },
    { id: 'end', label: 'Until', type: 'date' },
  ], conditions: [{ parameterId: 'start', operator: 'gte' }, { parameterId: 'end', operator: 'lt' }] },
  { id: 'all', label: 'All dates', inputs: [], conditions: [] }] };
const delivery = { id: 'delivery', label: 'Delivery dates', kind: 'conditional', requirement: 'optional',
  alternatives: [{ id: 'dates', inputs: [
    { id: 'end', label: 'Through', type: 'date' }, { id: 'start', label: 'From', type: 'date' },
  ], conditions: [{ parameterId: 'end', operator: 'lte' }, { parameterId: 'start', operator: 'gte' }] }] };
const model = { id: 'm', revision: 1, name: 'Store', database: 'orders', namespace: 'public',
  definition: { scopes: [period, delivery] }, dateWindows: [period, delivery].map(scope => ({
    scopeId: scope.id, alternativeId: 'dates', startId: 'start', endId: 'end', endExclusive: scope === period,
  })) };
const dashboard = { id: 'report', modelId: 'm', revision: 1, modelRevision: 1, name: 'Order activity',
  optionalFilters: ['delivery'], selections: { orders: { alternativeId: 'dates', values: { end: 'today' } } },
  tiles: [{ id: 'total', title: 'Orders received', kind: 'kpi', dimensions: [], measures: [] }] };
let edit = true;
const runs = [], writes = [], unexpected = [];

function response(route, path) {
  const ok = json => route.fulfill({ json });
  if (path === '/api/v1/auth/me') return ok({ user: { username: 'test' },
    capabilities: edit ? ['schemer:access', 'schemer:author', 'schemoo:access'] : ['schemer:access'] });
  if (path === api) return ok({ dashboards: [{ id: dashboard.id, name: dashboard.name, tileCount: 1 }] });
  if (path === api + '/report/context') return ok({ dashboard, model: edit ? model : { ...model, bindingKey: 'a'.repeat(64) },
    permissions: { edit, drill: false, export: false }, catalog: edit ? { tables: [] } : {} });
  if (path === api + '/report' && route.request().method() === 'PUT') {
    const patch = route.request().postDataJSON();
    writes.push(patch);
    dashboard.selections = patch.selections;
    dashboard.revision++;
    return ok(dashboard);
  }
  if (path !== api + '/report/executions/stream') {
    unexpected.push(path);
    return route.abort();
  }
  const body = route.request().postDataJSON();
  runs.push(body);
  const prompts = model.definition.scopes.filter(scope => scope === period || body.selections[scope.id]?.active)
    .map(scope => ({ scopeId: scope.id, requirement: scope.requirement, applied: true,
      appliedInputIds: ['start', 'end'], unusedInputIds: [] }));
  const plan = { scalar: true, outputLabels: ['Orders'], filterCoverage: { policyApplied: false, prompts } };
  const tileId = 'total';
  const frames = [{ type: 'start', tiles: [{ tileId, plan }] },
    { type: 'rows', tileId, rows: [[1250]], columns: [{ name: 'Orders' }] },
    { type: 'complete', tileId, rowCount: 1 }, { type: 'end' }];
  return route.fulfill({ contentType: 'application/x-ndjson', body: frames.map(f => JSON.stringify(f)).join('\n') });
}

await offlineReport(response, async page => {
  await page.clock.setFixedTime(new Date('2024-03-01T02:00:00Z'));
  const button = name => page.getByRole('button', { name, exact: true });
  const toggle = button('Filters'), apply = button('Apply filters'), reset = button('Reset');
  const kpi = page.locator('.kpi-value strong'), summary = page.locator('#selection-summary');
  const start = page.getByLabel('Order dates: From'), end = page.getByLabel('Order dates: Until');
  const alternative = page.getByRole('combobox', { name: 'Alternative for Order dates' });
  const active = page.getByRole('checkbox', { name: 'Activate Delivery dates' });
  const shortcuts = page.locator('.calendar-presets summary');
  const orders = shortcuts.filter({ hasText: 'End date excluded' });
  const zone = page.getByRole('combobox', { name: 'Shortcut time zone for Order dates' });
  async function choose(control, text) {
    await control.fill(text);
    await control.press('Enter');
  }
  async function capture(width) {
    await expect(kpi).toHaveText('1,250');
    await expect(zone).toBeVisible();
    await expect(page.locator('#tile-coverage')).toContainText('Applied From, Until');
    assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth));
    if (process.argv[2]) await page.screenshot({ path: process.argv[2] + '/calendar-' + width + '.png', fullPage: true });
  }

  await expect(kpi).toHaveText('1,250');
  await toggle.press('Enter');
  await expect(shortcuts).toHaveCount(1);
  await orders.press('Enter');
  await expect(zone).toHaveValue(/^Local/);
  await choose(zone, 'America/Los Angeles');
  await expect(zone).toHaveValue(/America\/Los Angeles/);
  await expect(start).toHaveValue('');
  await expect(start).toHaveAttribute('placeholder', 'Default: today - 7');
  await expect(reset).toBeDisabled();
  await button('Last 7 days for Order dates').press('Enter');
  await expect(start).toBeFocused();
  await expect(start).toHaveValue('2024-02-23');
  await expect(end).toHaveValue('2024-03-01');
  await expect(summary).toContainText('today - 7 until today');
  await expect(summary).toContainText('Unapplied changes');
  await end.fill('2024-02-23');
  await apply.press('Enter');
  await expect(end).toBeFocused();
  await expect(end).toHaveAccessibleDescription(/Before \(exclusive\).*UTC.*end date is excluded/);
  assert.deepEqual([runs.length, writes.length], [1, 0]);
  await button('Last 7 days for Order dates').press('Enter');
  await expect(end).not.toHaveAttribute('aria-invalid', 'true');
  await apply.press('Enter');
  await capture(1440);
  assert.equal(writes.length, 1);
  assert.deepEqual(writes[0].selections, { orders: { alternativeId: 'dates', values: { start: '2024-02-23', end: '2024-03-01' } } });
  assert.doesNotMatch(JSON.stringify(writes[0]), /dateWindow|America|definition|timeZone/);
  assert.deepEqual(runs.at(-1), { expectedRevision: 2, selections: dashboard.selections });

  edit = false;
  await page.setViewportSize({ width: 390, height: 844 });
  await page.reload();
  await expect(kpi).toHaveText('1,250');
  await toggle.press('Enter');
  await orders.press('Enter');
  await capture(390);
  await choose(alternative, 'All dates');
  await expect(shortcuts).toHaveCount(0);
  await choose(alternative, 'Date range');
  await expect(shortcuts).toHaveCount(1);
  await active.press('Space');
  await expect(shortcuts).toHaveCount(2);
  await shortcuts.filter({ hasText: 'Both dates included' }).press('Enter');
  await choose(page.getByRole('combobox', { name: 'Shortcut time zone for Delivery dates' }), 'UTC');
  await button('Today for Delivery dates').press('Enter');
  await expect(page.getByLabel('Delivery dates: From')).toBeFocused();
  await orders.press('Enter');
  await choose(zone, 'UTC');
  await button('Last 30 days for Order dates').press('Enter');
  await expect(start).toHaveValue('2024-02-01');
  await expect(end).toHaveValue('2024-03-02');
  await apply.press('Enter');
  await expect(kpi).toHaveText('1,250');
  assert.deepEqual(runs.at(-1).selections, {
    orders: { alternativeId: 'dates', values: { start: '2024-02-01', end: '2024-03-02' } },
    delivery: { alternativeId: 'dates', active: true, values: { start: '2024-03-01', end: '2024-03-01' } },
  });
  await toggle.press('Enter');
  await expect(summary).toContainText('Personal choices');
  await expect(summary).toContainText('through 2024-03-01');
  await toggle.press('Enter');
  await reset.press('Enter');
  await expect(page.getByRole('dialog')).toContainText('until 2024-03-01 (end excluded)');
  await button('Restore filters').press('Enter');
  await expect(start).toHaveValue('2024-02-23');
  await expect(active).not.toBeChecked();
  await expect(kpi).toHaveText('1,250');
  assert.equal(writes.length, 1);
  assert.deepEqual(runs.at(-1).selections, dashboard.selections);
  assert.deepEqual(unexpected, []);
  console.log('Calendar shortcuts, validation, editor Apply, personal choices and Reset passed at 1440 and 390.');
});
