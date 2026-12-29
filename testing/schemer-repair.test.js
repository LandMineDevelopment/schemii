// Run with node testing/schemer-repair.test.js [private capture directory].
import test from 'node:test';
import assert from 'node:assert/strict';
import { expect as playwrightExpect } from '@playwright/test';
import { offlineReport, savedModelImpact } from './schemer-fixture.mjs';

const expect = playwrightExpect.configure({ timeout: 1200 });
const api = '/api/v1/schemer/dashboards';
const field = (column, table = 'orders') => ({ table, column });
const catalog = { connectionId: 'archive', connectionRevision: 1, tables: [{ name: 'orders',
  columns: [{ name: 'id', family: 'integer' }, { name: 'status', family: 'text' }, { name: 'amount', family: 'integer' }] }] };
const scope = (id, label, kind, requirement = 'required') => ({ id, label, kind, requirement,
  alternatives: [{ id: 'active', inputs: [{ id: 'floor', label: 'Minimum', type: 'integer' }],
    conditions: [{ ...field('amount'), operator: 'gte', parameterId: 'floor' }] }] });
const model = { id: 'm', name: 'Orders', revision: 4, connectionId: 'archive', database: 'snapshot', namespace: 'main',
  definition: { nodes: [{ id: 'orders', table: 'orders', label: 'Orders' }],
    scopes: [scope('all', 'All orders', 'required'), scope('subset', 'Subset', 'conditional'),
      scope('extra', 'Priority orders', 'required', 'optional')],
    measures: [{ id: 'sales', label: 'Sales', visibility: 'visible', aggregate: 'sum',
      input: { ...field('amount'), family: 'integer' }, dimensions: [field('status')], requiredScopeIds: ['extra'] }] } };
const pin = { id: 'sales', modelRevision: 2 };
const old = { alternativeId: 'legacy', values: { previous: 'east' } };
const kpi = { id: 'k', title: 'Sales target', kind: 'kpi', dimensions: [], measures: [], detailFields: [], reportFilters: [],
  measure: pin };
const original = { id: 'a', name: 'Quarterly orders', revision: 7, modelId: 'm', modelRevision: 2,
  optionalFilters: ['old/region'], selections: { 'old/region': old, all: { alternativeId: 'active', values: { floor: '3', retired: 0 } } },
  tiles: [{ id: 'report', title: 'By status', kind: 'bar', dimensions: [field('region', 'stores')], measures: [],
    measure: pin, detailFields: [field('salesperson')], selections: { discontinued: old },
    reportFilters: [{ mode: 'rows', conditions: [{ ...field('state'), operator: 'eq', value: 'open' }] }] },
  { ...kpi, comparison: { kind: 'target', favorable: 'higher', value: '13.50' } },
  { ...kpi, id: 'inline', title: 'Orders processed' },
  { id: 'legacy', title: 'Old orders', kind: 'kpi', dimensions: [], detailFields: [], reportFilters: [],
    measures: [{ ...field('retired_column'), aggregate: 'sum' }] }] };

function impact() {
  const result = savedModelImpact(original, model);
  const entry = result.dashboards[0];
  const issue = (path, message) => ({ kind: 'repair', code: 'unavailable', path, message });
  entry.issues.push(issue('/selections/old~1region', 'Replace the old region filter.'));
  entry.tiles[0].issues.push(issue('/dimensions/0', 'Source removed.'), issue('/detailFields/0', 'Field removed.'),
    issue('/reportFilters/0/conditions/0', 'Choose another filter field.'), issue('/selections/discontinued', 'Replace this override.'));
  result.dashboards.push({ id: 'b', name: 'Other dashboard', issues: [issue('/tiles', 'Unrelated issue')], tiles: [] });
  return result;
}

test('review, cancel and atomically replace fields, pins and filter overrides', async () => {
  const puts = [], reads = [];
  let dashboard = structuredClone(original), rejection;
  async function routeReport(route, path) {
    const ok = json => route.fulfill({ json });
    if (path === '/api/v1/auth/me') return ok({ user: { username: 'author' },
      capabilities: ['schemer:access', 'schemer:author', 'schemoo:access'] });
    if (path === api) return ok({ dashboards: [dashboard] });
    if (path === api + '/a/context') return ok({ dashboard, model, catalog, permissions: { edit: true, drill: true, export: true } });
    if (path === api + '/models/m/impact') {
      reads.push([route.request().method(), route.request().postDataJSON()]);
      return ok(impact());
    }
    if (path === api + '/a' && route.request().method() === 'PUT') {
      const body = route.request().postDataJSON();
      puts.push(body);
      if (rejection) return route.fulfill({ status: rejection, json: { error: { message: 'Check the updated filters.' } } });
      const { removedMeasureTileIds, removedComparisonTileIds, expectedRevision, ...saved } = body;
      dashboard = { ...dashboard, ...saved, revision: expectedRevision + 1 };
      return ok(dashboard);
    }
    if (path.endsWith('/executions/stream')) return route.fulfill({ body: '{"type":"start","tiles":[]}' });
    return route.abort();
  }
  await offlineReport(routeReport, async page => {
    const review = page.locator('.dashboard-repair[open]');
    const editor = page.locator('.tile-editor');
    const press = (host, name) => host.getByRole('button', { name, exact: true }).press('Enter');
    const choose = async (name, value) => {
      const input = editor.getByRole('combobox', { name, exact: true });
      await input.fill(value);
      await input.press('Enter');
    };
    async function capture(name) {
      assert.ok(await review.evaluate(dialog => [dialog, ...dialog.querySelectorAll('.repair-body, .repair-tile')].every(
        el => el.scrollWidth <= el.clientWidth && dialog.getBoundingClientRect().bottom <= innerHeight)));
      if (process.argv[2]) await page.screenshot({ path: process.argv[2] + '/' + name + '.png' });
    }
    await press(page, 'Filters');
    await page.locator('#slicers').getByLabel('All orders: Minimum').fill('6');
    await page.locator('#update-dashboard-model').press('Enter');
    await expect(review).toContainText('Replace the old region filter');
    await expect(review.getByRole('link', { name: 'Review model' })).toHaveAttribute('href', /\/schemoo\?model=m$/);
    for (const text of ['old/region', 'east', 'retired = 0', 'stores · region', 'salesperson', 'Report filter 1',
      'state', 'discontinued', 'Saved measure · Sales', 'Sales target', 'Orders processed']) await expect(review).toContainText(text);
    await expect(review).not.toContainText('Unrelated issue');
    await capture('review-1440');
    await review.getByLabel('All orders: Minimum').fill('12');
    await press(review, 'Remove Sales target');
    await press(review, 'Edit By status');
    await choose('Saved measure', 'Sales');
    await press(editor, 'Stage changes');
    await expect(editor.locator('footer [role=alert]')).toContainText('unavailable');
    page.on('dialog', dialog => void dialog.accept());
    await press(editor, 'Cancel');
    await press(review, 'Cancel');
    await expect(review).toHaveCount(0);
    await expect(page.locator('#slicers').getByLabel('All orders: Minimum')).toHaveValue('6');
    assert.deepEqual(dashboard, original);
    assert.equal(puts.length, 0);

    await page.setViewportSize({ width: 390, height: 844 });
    await page.locator('#update-dashboard-model').press('Enter');
    await expect(review.getByLabel('All orders: Minimum')).toHaveValue('6');
    await capture('review-390');
    await review.getByLabel('Offer Priority orders').check();
    await review.getByLabel('Activate Priority orders').check();
    await review.getByLabel('Priority orders: Minimum').fill('10');
    await press(review, 'Remove Sales target');
    await press(review, 'Undo Sales target');
    await press(review, 'Remove Sales target');
    await press(review, 'Repair tiles');
    await choose('Saved measure', 'Sales');
    await press(editor, 'Remove Dimensions 1');
    await choose('Add dimensions', 'status');
    await editor.getByRole('tab', { name: 'Drill-through columns' }).press('Enter');
    await press(editor, 'Remove Drill-through columns 1');
    await choose('Add drill-through columns', 'id');
    await editor.getByRole('tab', { name: 'Optional filters' }).press('Enter');
    await editor.getByLabel('Subset: Minimum').fill('17');
    await choose('Report filter 1 condition 1 field', 'status');
    await press(editor, 'Next repair');
    await choose('Saved measure', 'Inline fields');
    await choose('Add measures', 'id');
    await press(editor, 'Next repair');
    await expect(editor).toContainText('Unavailable');
    await press(editor, 'Remove Measures 1');
    await choose('Add measures', 'amount');
    await press(editor, 'Stage changes');
    await expect(review.getByRole('button', { name: 'Update to v4' })).toBeFocused();
    await page.keyboard.press('Enter');
    await page.evaluate(() => new Promise(requestAnimationFrame));
    await expect(review.getByLabel('Confirm removals for Quarterly orders')).toBeFocused();
    await page.keyboard.press('Space');
    await press(review, 'Update to v4');
    await expect(review.getByLabel('Confirm removals for By status')).toBeFocused();
    await page.keyboard.press('Space');
    assert.equal(puts.length, 0);
    rejection = 422;
    await press(review, 'Update to v4');
    await expect(review.getByRole('alert')).toContainText('Check the updated filters');
    await expect(review.getByLabel('Priority orders: Minimum')).toHaveValue('10');
    await expect(review).toContainText('Saved measure cleared');
    assert.deepEqual(dashboard, original);
    assert.equal(puts.length, 1);
    await capture('staged-390');
    await review.getByLabel('Priority orders: Minimum').fill('11');
    rejection = null;
    await press(review, 'Update to v4');
    await expect(review).toHaveCount(0);
    await expect(page.locator('#model-update')).toBeHidden();
    assert.deepEqual(reads, Array(2).fill(['POST', { expectedRevision: 4, dashboardId: dashboard.id }]));
    assert.equal(puts.length, 2);
    const saved = puts[1];
    assert.equal(saved.expectedRevision, 7);
    assert.equal(saved.modelRevision, 4);
    assert.deepEqual(saved.optionalFilters, ['extra']);
    assert.deepEqual(saved.selections, { all: { alternativeId: 'active', values: { floor: '6' } },
      extra: { alternativeId: 'active', active: true, values: { floor: '11' } } });
    assert.deepEqual(saved.removedMeasureTileIds, ['k']);
    assert.deepEqual(saved.removedComparisonTileIds, ['k']);
    const [report, inline, legacy] = saved.tiles;
    assert.deepEqual(saved.tiles.map(tile => tile.id), ['report', 'inline', 'legacy']);
    assert.equal(legacy.measures[0].column, 'amount');
    assert.deepEqual(report.measure, { id: 'sales', modelRevision: 4 });
    assert.deepEqual(report.dimensions, [{ ...field('status'), aggregate: 'none' }]);
    assert.deepEqual(report.detailFields, [{ ...field('id'), aggregate: 'none' }]);
    assert.deepEqual(report.selections, { subset: { alternativeId: 'active', values: { floor: '17' } } });
    assert.deepEqual(report.reportFilters[0].conditions, [{ ...field('status'), operator: 'eq', value: 'open' }]);
    assert.equal(inline.measure, null);
    assert.deepEqual(inline.measures, [{ ...field('id'), aggregate: 'count' }]);
  });
});

test('insufficient impact, competing writes and permission changes cannot advance the displayed revision', async () => {
  const dashboard = { ...original, tiles: [], optionalFilters: [], selections: {} };
  const extra = scope('extra', 'Priority orders', 'required', 'optional');
  extra.alternatives[0].inputs[0].domain = field('amount');
  const source = { ...model, definition: { ...model.definition, scopes: [extra] } };
  let coverage = 'unavailable', stale = false, edit = true, writes = 0, lookups = 0;
  await offlineReport((route, path) => {
    const ok = json => route.fulfill({ json });
    if (path === '/api/v1/auth/me') return ok({ user: { username: 'author' }, capabilities: ['schemer:access', 'schemer:author'] });
    if (path === api) return ok({ dashboards: [dashboard] });
    if (path === api + '/a/context') return ok({ dashboard, model: source, catalog, permissions: { edit, drill: false, export: false } });
    if (path.endsWith('/impact')) {
      const response = savedModelImpact(dashboard, source);
      if (route.request().postDataJSON().dashboardId !== dashboard.id) response.dashboards = [];
      if (stale) response.targetRevision++;
      return ok({ ...response, dashboardCoverage: coverage });
    }
    if (path.endsWith('/parameter-values')) {
      if (dashboard.optionalFilters.includes('extra')) return ok({ rows: [[12]] });
      lookups++;
      return route.fulfill({ status: 403, json: { error: { code: 'report_parameter_forbidden' } } });
    }
    if (path === api + '/a') {
      writes++;
      dashboard.revision++;
      return route.fulfill({ status: 409, json: { error: { code: 'dashboard_revision_conflict', message: 'Reload before saving.' } } });
    }
    return route.abort();
  }, async page => {
    const update = page.getByRole('button', { name: 'Update to v4', exact: true });
    const review = page.locator('.dashboard-repair[open]');
    const alert = review.getByRole('alert');
    const save = review.getByRole('button', { name: 'Update to v4' });
    await update.press('Enter');
    await expect(alert).toContainText('could not be checked');
    await expect(save).toBeHidden();
    await page.keyboard.press('Escape');
    coverage = 'complete'; stale = true;
    await update.press('Enter');
    await expect(alert).toContainText('Refresh before updating');
    await expect(save).toBeHidden();
    await page.keyboard.press('Escape');
    coverage = 'partial'; stale = false;
    await update.press('Enter');
    await expect(review).toContainText('Only part');
    await expect(review.getByRole('link')).toHaveCount(0);
    await review.getByText('Dashboard filters', { exact: true }).click();
    await review.getByLabel('Offer Priority orders').check();
    await review.getByLabel('Activate Priority orders').check();
    const input = review.getByRole('combobox', { name: 'Priority orders: Minimum' });
    await input.press('ArrowDown');
    await expect(page.getByText('Save the dashboard update before browsing', { exact: false })).toBeVisible();
    assert.equal(lookups, 0);
    if (process.argv[2]) await page.screenshot({ path: process.argv[2] + '/deferred-filter.png' });
    await input.press('Escape');
    await expect(review.getByLabel('Offer Priority orders')).toBeChecked();
    await save.press('Enter');
    await expect(alert).toContainText('Reload before saving');
    await expect(page.locator('#model-update-message')).toContainText('v2');
    await save.press('Enter');
    await expect(alert).toContainText('Refresh before updating');
    assert.equal(writes, 1);
    page.once('dialog', dialog => dialog.accept());
    await page.keyboard.press('Escape');
    await expect(review).toHaveCount(0);
    dashboard.optionalFilters = ['extra'];
    dashboard.selections = { extra: { alternativeId: 'active', active: true, values: { floor: '6' } } };
    await page.reload();
    await update.press('Enter');
    await expect(save).toBeVisible();
    await review.getByText('Dashboard filters', { exact: true }).click();
    await input.press('ArrowDown');
    await expect(page.getByRole('option', { name: '12', exact: true })).toBeVisible();
    await input.press('Enter');
    await expect(input).toHaveValue('12');
    let warning;
    page.once('dialog', dialog => { warning = dialog.message(); return dialog.dismiss(); });
    await review.getByRole('button', { name: 'Cancel' }).click();
    assert.equal(warning, 'Discard your dashboard repairs?');
    await expect(review).toBeVisible();
    edit = false;
    await save.press('Enter');
    await expect(review).toHaveCount(0);
    await expect(page.locator('#dashboard-content')).toBeHidden();
    assert.equal(writes, 1);
  });
});
