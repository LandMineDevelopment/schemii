// Offline editor and library regression. Run with node testing/schemer-editor.mjs.
import assert from 'node:assert/strict';
import { expect } from '@playwright/test';
import { offlineReport, savedModelImpact } from './schemer-fixture.mjs';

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
const updates = [];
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
  if (path === api + '/models/m/impact') return ok(savedModelImpact(dashboard, model));
  if (path === api + '/a') {
    const payload = route.request().postDataJSON();
    updates.push(payload);
    await new Promise(resolve => { held = resolve; });
    const { removedMeasureTileIds, removedComparisonTileIds, ...saved } = structuredClone(payload);
    for (const tile of saved.tiles) {
      if (tile.measure === null) delete tile.measure;
      if (tile.comparison === null) delete tile.comparison;
    }
    Object.assign(dashboard, saved, { revision: dashboard.revision + 1 });
    return ok(dashboard);
  }
  if (path.endsWith('/context')) {
    if (blocked) return route.fulfill({ status: viewer ? 404 : 503, json: { error: { message: 'Cannot load.' } } });
    return ok({ maximumTiles: 20, dashboard: path.endsWith('/b/context') ? created : dashboard, model, catalog,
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
    await expect(busy.locator('input:enabled, button:enabled, select:enabled')).toHaveCount(0);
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
  const review = page.locator('.dashboard-repair');
  const submit = review.getByRole('button', { name: 'Update to v2' });
  async function startRepairs() {
    await expect(update).toBeVisible();
    await update.press('Enter');
    await expect(review.getByRole('button', { name: 'Repair tiles' })).toBeFocused();
    await page.keyboard.press('Enter');
  }
  async function repairForUpdate() {
    await startRepairs();
    await page.getByRole('tab', { name: 'Drill-through columns' }).press('Enter');
    await button('Turn off drill and clear columns').press('Enter');
    await button('Next repair').press('Enter');
    await expect(page.getByLabel('Tile title')).toHaveValue('By order');
    await choose('Analytics view', 'Aggregation report');
    await button('Stage changes').press('Enter');
    assert.equal(held, null);
  }
  await page.reload();
  await button('Edit By order').press('Enter');
  await expect(update).toBeFocused();
  await repairForUpdate();
  dashboard.revision++; // A competing save after the repair dialog opened.
  const original = structuredClone(dashboard);
  await submit.press('Enter');
  await expect(review.getByRole('alert')).toContainText('Refresh before updating');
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

  const kind = page.getByRole('combobox', { name: 'Compare with' });
  const direction = page.getByRole('combobox', { name: 'Favorable direction' });
  const value = page.getByLabel('Baseline value');
  const alert = page.locator('.tile-editor [role=alert]');
  await button('Edit Spend').press('Enter');
  await kind.selectOption('baseline');
  await value.fill('1,000');
  await button('Apply & run').press('Enter');
  await expect(alert).toContainText('decimal');
  assert.equal(held, null);
  await value.fill('-9007199254740993.250');
  await expect(alert).toContainText('higher or lower');
  await direction.selectOption('lower');
  await expect(alert).toBeEmpty();
  await button('Apply & run').press('Enter');
  await finishSave();
  assert.deepEqual(dashboard.tiles[1].comparison, { kind: 'baseline', favorable: 'lower', value: '-9007199254740993.250' });
  await button('Edit Spend').press('Enter');
  await choose('Analytics view', 'Aggregation report');
  await expect(page.locator('.tile-editor .ui-dialog__actions .primary')).toBeDisabled();
  await page.locator('.ui-confirmation').getByText('Cancel').click();
  await expect(page.getByRole('combobox', { name: 'Analytics view' })).toHaveValue('KPI');
  await expect(value).toHaveValue('-9007199254740993.250');
  await kind.selectOption('');
  await expect(direction).toHaveCount(0);
  await button('Apply & run').press('Enter');
  await finishSave();
  assert.equal(updates.at(-1).tiles[1].comparison, null);
  assert.equal(dashboard.tiles[1].comparison, undefined);

  await button('Rename dashboard').click();
  await page.getByLabel('Dashboard name').fill('Current dashboard');
  await button('Save name').click();
  await finishSave();
  await expect(page.locator('#dashboard-name')).toHaveText('Current dashboard');

  const field = column => ({ table: 'o', column });
  const date = field('ordered_at');
  columns.push({ name: date.column, family: 'date' });
  const measure = { id: 'sales', label: 'Net sales', aggregate: 'sum', visibility: 'visible', factKey: ['id'], additivity: 'additive',
    input: { ...field('spend'), family: 'integer' }, dimensions: [field('status'), date], requiredScopeIds: ['minimum'] };
  model.definition.measures = [measure, { ...measure, id: 'hidden', label: 'Secret', visibility: 'hidden' }];
  model.definition.scopes = [{ id: 'minimum', label: 'Minimum order', kind: 'required', requirement: 'optional',
    alternatives: [{ id: 'above', inputs: [{ id: 'amount', label: 'Amount', type: 'integer' }],
      conditions: [{ ...field('spend'), operator: 'gte', parameterId: 'amount' }] }] }];
  dashboard.optionalFilters = ['minimum'];
  const prompt = { minimum: { alternativeId: 'above', active: false, values: { amount: '5' } } };
  dashboard.selections = structuredClone(prompt);
  dashboard.tiles.length = 1;
  const filters = [{ mode: 'rows', conditions: [{ ...field('status'), operator: 'eq', value: 'paid' }] }];
  const timeAnalysis = { ...date, granularity: 'month', comparison: 'previous_period', timezone: 'UTC', weekStart: 'monday', runningTotal: true };
  Object.assign(dashboard.tiles[0], { timeAnalysis: structuredClone(timeAnalysis),
    reportFilters: structuredClone(filters), detailFields: [field('spend')] });
  dashboard.tiles[0].dimensions.push({ ...date, aggregate: 'none' }, { ...field('id'), aggregate: 'none' });
  await page.reload();
  await button('Edit Status').press('Enter');
  const picker = page.getByRole('combobox', { name: 'Saved measure' });
  await picker.focus();
  await expect(page.getByRole('option').locator('strong')).toHaveText(['Inline fields', 'Net sales']);
  await choose('Saved measure', 'Net sales');
  await page.locator('.ui-confirmation').getByText('Cancel').click();
  await expect(picker).toHaveValue('Inline fields');
  await expect(page.getByRole('combobox', { name: 'Dimension 2 group by' })).toHaveValue('Month');
  await choose('Saved measure', 'Net sales');
  await button('Use measure').click();
  await expect(page.locator('.tile-editor [role=alert]')).toContainText('incompatible dimensions');
  await expect(page.locator('.tile-measure')).toContainText('Minimum order');
  await expect(page.locator('[data-field-list=measures]')).toHaveCount(0);
  await expect(page.locator('.time-analysis-settings')).toBeVisible();
  await button('Remove Dimensions 3').press('Enter');
  await expect(page.locator('.tile-editor [role=alert]')).toBeEmpty();
  await expect(page.locator('.tile-editor-body')).toContainText('3 of 64 distinct');
  await page.getByRole('combobox', { name: 'Add dimensions' }).focus();
  await expect(page.getByRole('option').locator('strong')).toHaveText(['Orders · status', 'Orders · ordered_at']);
  await page.keyboard.press('Escape');
  if (process.argv[2]) await page.screenshot({ path: process.argv[2] + '/saved-desktop.png' });
  await button('Apply & run').press('Enter');
  await finishSave();
  const pinned = structuredClone(dashboard.tiles[0]);
  assert.deepEqual(pinned.measure, { id: 'sales', modelRevision: 2 });
  assert.deepEqual(pinned.measures, []);
  assert.deepEqual(pinned.dimensions.map(item => item.column), ['status', 'ordered_at']);
  assert.deepEqual(pinned.reportFilters, filters);
  assert.deepEqual(pinned.timeAnalysis, timeAnalysis);
  assert.deepEqual(dashboard.selections, prompt);

  await button('Add tile').click();
  await page.getByLabel('Tile title').fill('Total sales');
  await choose('Analytics view', 'KPI');
  await choose('Saved measure', 'Net sales');
  await kind.selectOption('target');
  await page.getByLabel('Target value').fill('1250.50');
  await direction.selectOption('higher');
  if (process.argv[2]) await page.screenshot({ path: process.argv[2] + '/comparison-editor-desktop.png' });
  await button('Apply & run').press('Enter');
  await finishSave();
  assert.deepEqual(dashboard.tiles[0], pinned);
  assert.deepEqual(dashboard.tiles[1].measure, pinned.measure);
  // A measure can force an optional rule. Its prompt must be editable
  // without applying the filter globally to other tiles.
  await button('Filters').click();
  const activate = page.getByRole('checkbox', { name: 'Activate Minimum order' });
  await activate.check();
  await page.getByLabel('Minimum order: Amount').fill('8');
  await activate.uncheck();
  await button('Apply filters').click();
  await expect.poll(() => typeof held).toBe('function');
  held(); held = null;
  await expect(button('Apply filters')).toBeEnabled();
  prompt.minimum.values.amount = '8';
  assert.deepEqual(dashboard.selections, prompt);
  assert.deepEqual(dashboard.tiles[0], pinned);
  const before = updates.length;
  model.revision = 3;
  measure.label = 'Recognized sales';
  await page.setViewportSize({ width: 390, height: 844 });
  await page.reload();
  await button('Edit Status').press('Enter');
  await expect(update).toBeFocused();
  await startRepairs();
  await button('Next repair').press('Enter');
  await expect(picker).toHaveValue('');
  await expect(page.locator('.tile-measure')).toContainText('Recognized sales');
  await expect(page.getByRole('combobox', { name: 'Add dimensions' })).toBeDisabled();
  if (process.argv[2]) await page.screenshot({ path: process.argv[2] + '/reselect-phone.png' });
  await choose('Saved measure', 'Recognized sales');
  await button('Next repair').press('Enter');
  await expect(page.getByLabel('Tile title')).toHaveValue('Total sales');
  const apply = button('Stage changes');
  await apply.press('Enter');
  await expect(page.locator('.tile-editor [role=alert]')).toContainText('Choose a saved measure again');
  assert.equal(updates.length, before);
  await choose('Saved measure', 'Recognized sales');
  await expect(page.getByLabel('Target value')).toHaveValue('1250.50');
  await expect(direction).toHaveValue('higher');
  await page.locator('.kpi-settings').scrollIntoViewIfNeeded();
  assert.ok(await page.locator('.tile-editor-body').evaluate(el => el.scrollWidth <= el.clientWidth));
  if (process.argv[2]) await page.screenshot({ path: process.argv[2] + '/comparison-editor-phone.png' });
  await apply.press('Enter');
  await review.getByRole('button', { name: 'Update to v3' }).press('Enter');
  await finishSave();
  assert.equal(updates.length, before + 1);
  assert.equal(dashboard.modelRevision, 3);
  assert.deepEqual(dashboard.tiles[0].timeAnalysis, timeAnalysis);
  assert.deepEqual(dashboard.selections, prompt);
  assert.deepEqual(dashboard.tiles[1].comparison, { kind: 'target', favorable: 'higher', value: '1250.50' });
  for (const tile of dashboard.tiles) assert.deepEqual(tile.measure, { id: 'sales', modelRevision: 3 });

  await button('Edit Status').press('Enter');
  await choose('Analytics view', 'Detail report');
  await page.locator('.ui-confirmation').getByText('Cancel').click();
  await expect(picker).toHaveValue('Recognized sales');
  await expect(page.getByRole('combobox', { name: 'Analytics view' })).toHaveValue('Bar chart');
  await choose('Saved measure', 'Inline fields');
  await choose('Add measures', 'spend');
  await button('Apply & run').press('Enter');
  await finishSave();
  const conversion = updates.at(-1);
  assert.equal(conversion.tiles[0].measure, null);
  assert.deepEqual(conversion.tiles[0].timeAnalysis, timeAnalysis);
  assert.equal(conversion.tiles[0].id, pinned.id);
  assert.equal(conversion.removedMeasureTileIds, undefined);
  const removing = dashboard.tiles[1].id;
  await page.reload();
  await page.getByLabel('More actions for Total sales').click();
  await button('Delete tile').click();
  await page.locator('.ui-confirmation').getByText('Delete tile', { exact: true }).click();
  await expect.poll(() => typeof held).toBe('function');
  held(); held = null;
  await expect(page.locator('.ui-confirmation')).toHaveCount(0);
  assert.equal(updates.length, before + 3);
  assert.deepEqual(updates.at(-1).removedMeasureTileIds, [removing]);
  assert.deepEqual(updates.at(-1).removedComparisonTileIds, [removing]);
  assert.deepEqual(updates.at(-1).tiles.map(tile => tile.id), [pinned.id]);
  await page.setViewportSize({ width: 1440, height: 900 });
  console.log('Saved measures, prompts, date compatibility, guarded reselection, clear and atomic removal passed.');

  const orders = { ...measure, id: 'orders', label: 'Orders', aggregate: 'count',
    input: { ...field('id'), family: 'integer' }, dimensions: [field('status')] };
  const ratio = { id: 'average', label: 'Sales per order', operation: 'ratio', visibility: 'visible',
    numeratorId: measure.id, denominatorId: orders.id, denominatorGrain: 'group', filterScope: 'filtered' };
  const share = { ...ratio, id: 'share', label: 'Order value share', operation: 'percent_of_total',
    numeratorId: ratio.id, denominatorId: ratio.id, denominatorGrain: 'total' };
  model.definition.measures.push(orders);
  model.definition.calculations = [share, ratio, { ...share, id: 'private', label: 'Private share', visibility: 'hidden' }];
  await page.reload();
  await button('Edit Status').press('Enter');
  await picker.focus();
  await expect(page.getByRole('option').locator('strong')).toHaveText([
    'Inline fields', 'Recognized sales', 'Orders', 'Order value share · Percent of total', 'Sales per order · Ratio',
  ]);
  await choose('Saved measure', 'Sales per order');
  await expect(page.locator('.ui-confirmation')).toContainText('calendar grouping');
  await button('Use measure').click();
  await expect(page.locator('.time-analysis-settings')).toHaveCount(0);
  await expect(picker).toBeFocused();
  await expect(page.locator('.tile-measure')).toContainText('Recognized sales ÷ Orders');
  await expect(page.locator('.field-output .error')).toHaveText('· Incompatible');
  await button('Remove Dimensions 2').press('Enter');
  await choose('Saved measure', 'Order value share');
  await expect(page.locator('.tile-measure')).toContainText('across all filtered groups');
  await expect(page.locator('.tile-measure')).toContainText('Minimum order');
  await expect(page.locator('.tile-editor-body')).toContainText('3 of 64 distinct');
  await expect(page.locator('.tile-editor [role=alert]')).toBeEmpty();
  if (process.argv[2]) await page.screenshot({ path: process.argv[2] + '/calculation-desktop.png' });
  await button('Apply & run').press('Enter');
  await finishSave();
  const calculated = dashboard.tiles[0];
  assert.deepEqual(calculated.measure, { id: 'share', modelRevision: 3 });
  assert.deepEqual(calculated.measures, []);
  assert.equal(calculated.timeAnalysis, undefined);
  assert.deepEqual(calculated.reportFilters, filters);
  assert.deepEqual(calculated.detailFields, pinned.detailFields);
  share.visibility = 'hidden';
  model.revision = 4;
  const beforeRepair = updates.length;
  await page.setViewportSize({ width: 390, height: 844 });
  await page.reload();
  await startRepairs();
  await expect(picker).toHaveValue('');
  await expect(page.locator('.tile-measure')).toContainText('previous measure is hidden');
  await expect(page.locator('.tile-measure')).not.toContainText(share.label);
  await choose('Saved measure', 'Sales per order');
  await expect(picker).toBeFocused();
  await expect(page.locator('.tile-editor [role=alert]')).toBeEmpty();
  if (process.argv[2]) await page.screenshot({ path: process.argv[2] + '/calculation-phone.png' });
  await apply.press('Enter');
  const commitRepair = review.getByRole('button', { name: 'Update to v4' });
  await expect(commitRepair).toBeFocused();
  await expect(review).toContainText('Saved measure · Sales per order · v4');
  assert.equal(updates.length, beforeRepair);
  if (process.argv[2]) await page.screenshot({ path: process.argv[2] + '/calculation-staged-phone.png' });
  await page.keyboard.press('Enter');
  await finishSave();
  assert.equal(updates.length, beforeRepair + 1);
  assert.deepEqual(dashboard.tiles[0].measure, { id: 'average', modelRevision: 4 });
  assert.deepEqual(dashboard.tiles[0].reportFilters, filters);
  assert.deepEqual(dashboard.selections, prompt);
  await page.setViewportSize({ width: 1440, height: 900 });
  console.log('Nested calculations, shared dimensions, inherited filters and hidden calculation repair passed.');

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
