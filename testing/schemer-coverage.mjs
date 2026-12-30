// Routed Chromium only. Run with node testing/schemer-coverage.mjs [private capture directory].
import assert from 'node:assert/strict';
import { expect as baseExpect } from '@playwright/test';
import { offlineReport } from './schemer-fixture.mjs';

const expect = baseExpect.configure({ timeout: 1800 });
const api = '/api/v1/schemer/dashboards';
const period = { id: 'dates', label: 'Order dates', kind: 'required', requirement: 'required',
  alternatives: [{ id: 'window', label: 'Order dates', inputs: [
    { id: 'start', label: 'From', type: 'date', defaultValue: 'today - 30' },
    { id: 'end', label: 'Until', type: 'date' },
  ], conditions: [{ parameterId: 'start', operator: 'gte' }, { parameterId: 'end', operator: 'lt' }] }] };
const minimum = { id: 'minimum', label: 'Minimum order', kind: 'conditional', requirement: 'optional',
  alternatives: [{ id: 'min', inputs: [{ id: 'amount', label: 'Amount', type: 'integer' }],
    conditions: [{ parameterId: 'amount', operator: 'gte' }] }] };
const date = { table: 'o', column: 'ordered_at' };
const model = { id: 'm', revision: 1, name: 'Store', database: 'orders', namespace: 'public',
  definition: { scopes: [period, minimum], nodes: [{ id: 'o', label: 'Orders', table: 'orders' }] } };
const dashboard = { id: 'orders', modelId: 'm', revision: 1, modelRevision: 1, name: 'Order activity',
  optionalFilters: ['minimum'], selections: {
    dates: { alternativeId: 'window', values: { end: 'today' } },
    minimum: { alternativeId: 'min', active: false, values: { amount: '10' } },
  }, tiles: [
    { id: 'orders', title: 'Monthly orders', kind: 'bar', dimensions: [date],
      timeAnalysis: { ...date, granularity: 'month', timezone: 'America/Puerto_Rico', comparison: 'none' },
      measures: [{ table: 'o', column: 'id', aggregate: 'count' }] },
    { id: 'total', title: 'Qualifying sales', kind: 'kpi', dimensions: [], measures: [] },
  ] };
let edit = true, release, state = 'ready';
const runs = [], writes = [], unexpected = [];

function plan(id, choices) {
  const forced = id === 'total';
  const prompts = [];
  if (choices.dates) prompts.push({ scopeId: 'dates', requirement: 'required', applied: true,
    appliedInputIds: forced ? ['start'] : ['start', 'end'], unusedInputIds: forced ? ['end'] : [] });
  if (choices.minimum && (forced || choices.minimum.active)) prompts.push({ scopeId: 'minimum',
    requirement: forced ? 'required' : 'optional', applied: forced,
    appliedInputIds: forced ? ['amount'] : [], unusedInputIds: forced ? [] : ['amount'] });
  return { ...(forced && { scalar: true, outputLabels: ['Sales'] }),
    filterCoverage: state === 'missing' ? undefined : { policyApplied: true, prompts } };
}

async function response(route, path) {
  const ok = json => route.fulfill({ json });
  if (path === '/api/v1/auth/me') return ok({ user: { username: 'test' },
    capabilities: edit ? ['schemer:access', 'schemer:author', 'schemoo:access'] : ['schemer:access'] });
  if (path === api) return ok({ dashboards: [{ id: dashboard.id, name: dashboard.name, tileCount: dashboard.tiles.length }] });
  if (path === api + '/orders/context') return ok({ dashboard, model: edit ? model :
    { ...model, bindingKey: 'a'.repeat(64), definition: { scopes: model.definition.scopes } },
    permissions: { edit, drill: false, export: false }, ...(edit && { catalog: { tables: [] } }) });
  if (path === api + '/orders' && route.request().method() === 'PUT') {
    const patch = route.request().postDataJSON();
    writes.push(patch);
    if (patch.selections.dates.values.end === 'bad date') {
      return route.fulfill({ status: 422, json: { error: { code: 'invalid_dashboard_filter',
        message: 'Enter a calendar date.', details: { scopeId: 'dates', parameterId: 'end' } } } });
    }
    await new Promise(resolve => { release = resolve; });
    dashboard.selections = patch.selections;
    dashboard.revision++;
    return ok(dashboard);
  }
  if (path !== api + '/orders/executions/stream') {
    unexpected.push(path);
    return route.abort();
  }
  const body = route.request().postDataJSON();
  runs.push(body);
  const frames = [{ type: 'start', tiles: dashboard.tiles.map(({ id }) => ({ tileId: id, plan: plan(id, body.selections) })) }];
  for (const { id: tileId } of dashboard.tiles) {
    if (state === 'failed' && tileId === 'total') {
      frames.push({ type: 'error', tileId, message: 'Check the filter values.' });
      continue;
    }
    const monthly = tileId === 'orders';
    const columns = (monthly ? ['Month', 'Orders'] : ['Sales']).map(name => ({ name }));
    const rows = state === 'empty' ? [] : monthly ? [['2026-05-01', 43], ['2026-06-01', 72]] : [[1250]];
    frames.push({ type: 'rows', tileId, rows, columns }, { type: 'complete', tileId, rowCount: rows.length });
  }
  frames.push({ type: 'end' });
  return route.fulfill({ contentType: 'application/x-ndjson', body: frames.map(f => JSON.stringify(f)).join('\n') });
}

await offlineReport(response, async page => {
  const button = name => page.getByRole('button', { name, exact: true });
  const toggle = button('Filters'), apply = button('Apply filters'), reset = button('Reset');
  const filters = page.locator('#slicer-panel'), coverage = page.locator('#tile-coverage');
  const dates = page.getByLabel('Order dates: Until');
  const active = page.getByRole('checkbox', { name: 'Activate Minimum order' });
  const amount = page.getByLabel('Minimum order: Amount');
  const summary = page.locator('#filter-summary'), kpi = page.locator('.kpi-value strong');
  async function capture(label) {
    await expect(kpi).toHaveText('1,250');
    assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth));
    if (process.argv[2]) await page.screenshot({ path: process.argv[2] + '/' + label + '.png', fullPage: true });
  }
  await expect(summary).toContainText('Required or fixed filters on 2 tiles');
  await expect(summary).toContainText('Minimum order applies even when off');
  await expect(filters).toBeHidden();
  await toggle.press('Enter');
  await expect(filters).toContainText('Apply saves these choices for everyone');
  await expect(dates).toHaveAccessibleDescription(/Before \(exclusive\).*UTC/);
  await expect(page.getByLabel('Order dates: From')).toHaveAccessibleDescription(/On or after \(inclusive\)/);
  await expect(active).not.toBeChecked();
  await expect(coverage).toContainText('Minimum order (required here) · Applied Amount');
  await expect(coverage).toContainText('Unused: Until');
  await expect(coverage).toContainText('America/Puerto_Rico for zoned timestamps');
  await expect(coverage).not.toContainText('today');
  await capture('editor-1440');
  await page.setViewportSize({ width: 390, height: 844 });
  await capture('editor-390');
  await page.setViewportSize({ width: 1440, height: 900 });

  await active.press('Space');
  await expect(active).toBeFocused();
  await amount.fill('invalid');
  await apply.press('Enter');
  await expect(amount).toBeFocused();
  await expect(amount).toHaveAttribute('aria-invalid', 'true');
  await expect(coverage).toContainText('Apply your changes');
  await toggle.press('Enter');
  await expect(summary).toContainText('Unapplied changes');
  await expect(summary).not.toContainText('invalid');
  await toggle.press('Enter');
  await reset.press('Enter');
  await expect(page.getByRole('dialog')).toContainText('Off · 10');
  await page.keyboard.press('Escape');
  await expect(reset).toBeFocused();
  await expect(amount).toHaveValue('invalid');
  assert.equal(runs.length, 1);
  assert.equal(writes.length, 0);

  await amount.fill('15');
  await apply.press('Enter');
  await expect(reset).toBeDisabled();
  await amount.fill('20');
  await expect.poll(() => typeof release).toBe('function');
  release();
  await expect(summary).toContainText('Amount: 15');
  await expect(amount).toHaveValue('20');
  await reset.press('Enter');
  await expect(page.getByRole('dialog')).toContainText('Amount: 15');
  await button('Restore filters').press('Enter');
  await expect(amount).toHaveValue('15');
  await expect(coverage).toContainText('Minimum order (optional) · Not applied');
  await expect(reset).toBeDisabled();
  assert.equal(writes.length, 1);
  assert.equal(writes[0].expectedRevision, 1);
  assert.deepEqual(runs.at(-1), { expectedRevision: 2, selections: dashboard.selections });
  await dates.fill('bad date');
  await apply.press('Enter');
  await expect(dates).toBeFocused();
  await expect(dates).toHaveAccessibleDescription(/UTC.*Enter a calendar date/);
  await reset.press('Enter');
  await button('Restore filters').press('Enter');
  await expect(dates).toHaveValue('today');
  await expect(dates).not.toHaveAttribute('aria-invalid', 'true');
  await expect(kpi).toBeVisible();
  assert.equal(writes.length, 2);

  edit = false;
  await page.setViewportSize({ width: 390, height: 844 });
  await page.reload();
  await toggle.press('Enter');
  await expect(filters).toContainText('Only you see these changes');
  await amount.fill('30');
  await active.press('Space');
  await apply.press('Enter');
  await expect(coverage).toContainText('Minimum order (required here) · Applied');
  await expect(amount).toHaveValue('30');
  await expect(reset).toBeEnabled();
  await capture('viewer-390');
  await toggle.press('Enter');
  await expect(summary).toContainText('Personal choices');
  await expect(summary).toContainText('Minimum order applies even when off');
  await capture('viewer-collapsed-390');
  await page.setViewportSize({ width: 1440, height: 900 });
  await toggle.press('Enter');
  await capture('viewer-1440');
  await page.setViewportSize({ width: 390, height: 844 });
  assert.deepEqual(runs.at(-1).selections.minimum, { active: false, alternativeId: 'min', values: { amount: '30' } });
  dashboard.selections.minimum.values.amount = '22';
  dashboard.selections.dates.values.end = 'today - 1';
  dashboard.revision++;
  await button('Refresh dashboard').press('Enter');
  await expect(dates).toHaveValue('today - 1');
  await expect(amount).toHaveValue('30');
  await reset.press('Enter');
  await expect(page.getByRole('dialog')).toContainText('Amount: 22');
  if (process.argv[2]) await page.screenshot({ path: process.argv[2] + '/reset-390.png' });
  await button('Restore filters').press('Enter');
  await expect(amount).toHaveValue('22');
  await expect(active).toBeChecked();
  await expect(reset).toBeDisabled();
  await expect(kpi).toBeVisible();
  assert.deepEqual(runs.at(-1), { expectedRevision: 3, selections: dashboard.selections });
  assert.equal(writes.length, 2);

  // An optional choice absent from the saved document stays inherited when
  // the viewer turns it on and back off before Apply.
  const savedMinimum = dashboard.selections.minimum;
  delete dashboard.selections.minimum;
  dashboard.revision++;
  await button('Refresh dashboard').press('Enter');
  await expect(active).not.toBeChecked();
  await active.press('Space');
  await active.press('Space');
  await apply.press('Enter');
  await expect(reset).toBeDisabled();
  await expect(summary).not.toContainText('Personal choices');
  dashboard.selections.minimum = savedMinimum;
  dashboard.revision++;
  await button('Refresh dashboard').press('Enter');
  await expect(active).toBeChecked();
  await expect(amount).toHaveValue('22');
  assert.equal(writes.length, 2);

  state = 'failed';
  await button('Refresh dashboard').press('Enter');
  await expect(coverage).toContainText('Refresh to check again');
  await expect(coverage).not.toContainText('required here');
  state = 'missing';
  await button('Refresh dashboard').press('Enter');
  await expect(coverage.locator('dd > span:first-child')).toHaveText(['Filter details unavailable', 'Filter details unavailable']);
  state = 'empty';
  model.definition.scopes = [];
  dashboard.optionalFilters = [];
  dashboard.selections = {};
  await button('Refresh dashboard').press('Enter');
  await expect(coverage).toContainText('No matching rows');
  await expect(coverage).toContainText('Required or fixed filters applied');
  await expect(apply).toBeHidden();
  await expect(filters).toContainText('No adjustable filters');
  dashboard.tiles = [];
  await button('Refresh dashboard').press('Enter');
  await expect(coverage).toContainText('No tiles to check yet');
  edit = true;
  model.definition.scopes = [{ ...period, label: 'Published', alternatives: [
    { id: 'fixed', label: 'Listed products', inputs: [],
      conditions: [{ table: 'o', column: 'status', operator: 'eq', value: 'private-literal' }] },
  ] }];
  await page.reload();
  await toggle.press('Enter');
  await expect(filters).toContainText('Listed products');
  await expect(filters).not.toContainText('private-literal');
  await expect(apply).toBeHidden();
  await expect(reset).toBeHidden();
  assert.deepEqual(unexpected, []);
  console.log('Editor and viewer coverage, reset, keyboard, refresh, failure and empty states passed.');
});
