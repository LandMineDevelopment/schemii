// Offline regression for the report viewer. Run with node testing/schemer-viewer.mjs.
import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import { expect } from '@playwright/test';
import { offlineReport } from './schemer-fixture.mjs';

const api = '/api/v1/schemer/dashboards';
const field = column => ({ table: 'o', column });
const date = field('ordered_at'), status = field('status');
const measures = [{ ...field('id'), aggregate: 'count' }];
const count = 'count(Orders.id)';
const distinct = 'count_distinct(Orders.customer_id)';
const timeAnalysis = { ...date, granularity: 'month', timezone: 'America/Puerto_Rico', comparison: 'previous_period' };
const tiles = [
  { id: 'monthly', title: 'Monthly', kind: 'line', dimensions: [date], measures, timeAnalysis },
  { id: 'grouped', title: 'By year', kind: 'bar', dimensions: [status, date],
    measures: [...measures, { ...field('customer_id'), aggregate: 'count_distinct' }],
    timeAnalysis: { ...timeAnalysis, granularity: 'year', comparison: 'none' } },
  { id: 'status', title: 'Order status', kind: 'bar', dimensions: [status], measures },
  { id: 'report', title: 'Orders', kind: 'detail', dimensions: [field('id'), date, field('updated_at')], measures: [] },
  { id: 'total', title: 'Total', kind: 'kpi', dimensions: [], measures },
  { id: 'share', title: 'Share', kind: 'donut', dimensions: [status], measures },
];
const dashboard = { id: 'orders', name: 'Orders', modelId: 'm', modelRevision: 1, revision: 1, selections: {}, tiles };
const model = { id: 'm', revision: 1, name: 'Shop', connectionId: 'test', database: 'orders',
  namespace: 'public', definition: { scopes: [], nodes: [{ id: 'o', table: 'orders', label: 'Orders' }] } };
const catalog = { connectionId: 'test', connectionRevision: 1, tables: [] };
const permissions = { edit: true, drill: true, export: true };
const sql = 'SELECT ' + 'Orders.id, Orders.ordered_at, Orders.updated_at, '.repeat(6) + 'Orders.status FROM Orders';
const timestamp = '2026-06-01 00:00:00.000+00:00';
const data = {
  monthly: [['ordered_at', count, count + ' · Previous period'], [['2026-05-01', 50, null], ['2026-06-01', 50, 50]]],
  grouped: [['status', 'ordered_at', count, distinct], ['cancelled', 'shipped', 'paid', 'placed', 'returned'].flatMap(value =>
    [[value, '2025-01-01', 68, 30], [value, '2026-01-01', 32, 30]])],
  status: [['status', count], [['cancelled', 5], ['shipped', 5]]],
  report: [['id', 'ordered_at', 'updated_at'], [[1, timestamp, timestamp], [2, timestamp, timestamp]]],
  total: [[count], [[10]]],
};
data.share = data.status;
const drills = [], detailPlans = [];
let staleDrill = false;
const plans = { monthly: { drillAvailable: true }, status: { drillAvailable: true }, total: { scalar: true, drillAvailable: false } };
async function response(route, path) {
  const ok = json => route.fulfill({ json });
  if (path === '/api/v1/auth/me') return ok({ user: { username: 'test' },
    capabilities: permissions.edit ? ['schemer:access', 'schemer:author', 'schemoo:access'] : ['schemer:access'] });
  if (path === api) return ok({ dashboards: [{ ...dashboard, tileCount: tiles.length }] });
  if (path.endsWith('/context')) {
    const shared = { id: model.id, name: model.name, database: model.database, namespace: model.namespace, revision: model.revision, bindingKey: 'a'.repeat(64), definition: { scopes: [] } };
    return ok({ dashboard, model: permissions.edit ? model : shared, catalog: permissions.edit ? catalog : {}, permissions });
  }
  if (path.endsWith('/plan')) {
    detailPlans.push(route.request().postDataJSON());
    return ok({ drill: true, sql });
  }
  if (!path.endsWith('/executions/stream')) return route.abort();
  const { selection } = route.request().postDataJSON();
  if (selection) drills.push(selection);
  const batch = selection ? [path.split('/').at(-3)] : tiles.map(tile => tile.id);
  const frames = [{ type: 'start', tiles: batch.map(tileId => ({
    tileId, plan: { ...(!selection || staleDrill ? plans[tileId] : { drill: true }),
      ...(permissions.edit && !(selection && plans[tileId].drillComponents) && { sql }) },
  })) }];
  for (const tileId of batch) {
    const sample = selection && !staleDrill ? selection.componentIndex === undefined ? data.report : data.raw[selection.componentIndex] : data[tileId];
    const [names, rows, completion] = sample;
    frames.push({ type: 'rows', tileId, columns: names.map(name => ({ name })), rows },
      { type: 'complete', tileId, rowCount: rows.length, ...completion });
  }
  frames.push({ type: 'end' });
  return route.fulfill({ body: frames.map(frame => JSON.stringify(frame)).join('\n'), contentType: 'application/x-ndjson' });
}

await offlineReport(response, async page => {
  const card = id => page.locator('[data-tile-id=' + id + ']');
  const button = name => page.getByRole('button', { name, exact: true });
  const viewer = page.locator('.expanded-dialog');
  const open = id => card(id).locator('h2').click();
  const close = () => button('Close expanded tile').click();
  const showSql = async (kind, name) => {
    await button('Show ' + kind + ' SQL').click();
    const code = page.getByRole('dialog', { name: name + ' · executed SQL' }).locator('pre');
    assert.equal(await code.textContent(), sql);
    assert.ok(await code.evaluate(pre => pre.scrollWidth <= pre.clientWidth));
    await button('Close SQL').click();
  };

  await expect(card('total').locator('.kpi-value span')).toHaveText(count);
  await open('total');
  await expect(viewer.locator('.kpi-value strong')).toHaveText('10');
  await expect(viewer.locator('.drill-mark')).toHaveCount(0);
  await close();
  // A row arriving before completion cannot flash as the KPI, even for a scalar plan.
  const states = await page.evaluate(async tile => {
    const { renderVisualization } = await import('/schemer-assets/visualizations.js');
    const host = document.createElement('div');
    const rows = { columns: [{ name: 'Count' }], rows: [[20]], plan: { scalar: true } };
    return [{ loading: true }, { complete: true }, { complete: true, limitReached: true }].map(state => {
      renderVisualization(host, tile, { ...rows, ...state });
      return host.querySelector('.kpi-value strong')?.textContent ?? null;
    });
  }, tiles.find(tile => tile.id === 'total'));
  assert.deepEqual(states, [null, '20', null]);
  const comparisonStates = await page.evaluate(async tile => {
    const { renderVisualization } = await import('/schemer-assets/visualizations.js');
    const host = document.createElement('div');
    tile.comparison = { kind: 'baseline', value: '-10', favorable: 'lower' };
    const result = { columns: [{ name: 'Value' }], rows: [[-12]], plan: { scalar: true }, complete: true };
    return [{ loading: true }, {}, { stale: true }, { failure: {} }, { hasMore: true }, { visualTruncated: true },
      { complete: false }, { rows: [[]] }, { rows: [[null]] }, { rows: [[true]] },
      { plan: { scalar: true, measure: { id: 'old' } } }].map(state => {
      renderVisualization(host, tile, { ...result, ...state });
      return host.querySelector('.kpi-difference')?.textContent ?? null;
    });
  }, tiles.find(tile => tile.id === 'total'));
  assert.deepEqual(comparisonStates, [null, 'Difference -2 (-20%)', ...Array(9).fill(null)]);
  await expect(card('status').locator('.bar-measure-caption')).toHaveText(count);
  await expect(card('monthly').locator('.chart-legend')).toContainText(count + ' · Current');
  const firstGroup = card('grouped').locator('.bar-group').first();
  await expect(firstGroup.locator('.bar-series-label')).toHaveText([
    '2025 · ' + count, '2025 · ' + distinct, '2026 · ' + count, '2026 · ' + distinct,
  ]);
  await expect(card('grouped').locator('.chart-legend')).toHaveCount(0);
  assert.equal((await card('status').boundingBox()).width, (await card('report').boundingBox()).width);
  assert.ok(await firstGroup.evaluate(group =>
    group.getBoundingClientRect().bottom <= group.closest('.tile-body').getBoundingClientRect().bottom));
  await expect(card('report').locator('.grid-overflow')).toBeHidden();

  await open('monthly');
  await expect(viewer.locator('.line-chart text')).toHaveText(['0', '10', '20', '30', '40', '50']);
  await expect(viewer.locator('.comparison-points circle')).toHaveCount(1);
  await expect(viewer.locator('path[stroke-dasharray]')).toHaveCount(1);
  await viewer.locator('circle[role=button]').last().click();
  await expect(viewer.locator('.drill-body table')).toBeVisible();
  assert.equal(drills[0].dimensions[0].value, '2026-06-01');
  await expect(viewer.locator('.filter-chips span')).toHaveText('ordered_at · month starting 2026-06-01 (America/Puerto_Rico)');
  await close();

  await page.setViewportSize({ width: 390, height: 844 });
  await expect(card('report').locator('.grid-overflow')).toBeVisible();
  await open('status');
  await expect(viewer.locator('.drill-hint')).toBeVisible();
  await expect(button('Download full results')).toBeVisible();
  await showSql('tile', 'Order status');
  await viewer.locator('.bar-label').first().click();
  await expect(viewer.locator('.filter-chips')).toContainText('Filtered to');
  await expect(viewer.locator('.filter-chips span')).toHaveText('status = "cancelled"');
  await expect(viewer.locator('.grid-overflow')).toBeVisible();
  const lastCell = viewer.locator('tbody tr').first().locator('td').last();
  await viewer.locator('tbody tr').first().locator('td').first().press('End');
  await expect(lastCell).toBeFocused();
  await expect(lastCell).toBeInViewport({ ratio: .95 });
  await expect(viewer.locator('.drill-body .stream-progress')).toBeInViewport({ ratio: .95 });
  await expect(button('Cached CSV')).toBeVisible();
  await showSql('detail', 'Detail rows');
  // A completed drill may be replaced before the old transfer's Stop reply.
  let held, stops = 0;
  const controls = '**/common/query-controls/*';
  await page.route(controls, route => {
    if (route.request().method() === 'GET') return route.fulfill({ json: { state: 'active' } });
    if (++stops === 1) { held = route; return; }
    return route.fulfill({ json: { state: 'confirmed' } });
  });
  await page.evaluate(() => {
    window.downloads = [];
    HTMLFormElement.prototype.submit = function () {
      window.downloads.push(JSON.parse(new FormData(this).get('payload')).selection);
    };
  });
  await button('Download selected records').click();
  await page.waitForFunction(() => window.downloads.length);
  const selection = await page.evaluate(() => window.downloads[0]);
  assert.deepEqual(selection, drills[1]);
  assert.equal(selection.dimensions[0].value, 'cancelled');

  await viewer.getByText('Show chart').click();
  await expect(viewer.locator('.bar-group').first()).toBeFocused();
  await viewer.getByText('Show details').click();
  await expect(viewer.locator('.drill-body table')).toBeVisible();
  assert.equal(drills.length, 2);
  await button('Close details').click();
  await expect(viewer.locator('.drill-pane')).toBeHidden();
  await expect(viewer.locator('.bar-group').first()).toBeFocused();
  await expect.poll(() => Boolean(held)).toBe(true);
  await viewer.locator('.bar-label').last().click();
  await expect(viewer.locator('.filter-chips span')).toHaveText('status = "shipped"');
  await button('Download selected records').click();
  await page.waitForFunction(() => window.downloads.length === 2);
  assert.deepEqual(await page.evaluate(() => window.downloads[1]), drills[2]);
  await held.fulfill({ json: { state: 'confirmed' } });
  await button('Stop download').click();
  await expect(button('Download selected records')).toBeEnabled();
  assert.equal(stops, 2);
  if (process.argv[2]) await page.screenshot({ path: process.argv[2] + '/selection.png' });
  await page.unroute(controls);
  await close();

  permissions.edit = false;
  await page.reload();
  await open('status');
  await viewer.locator('.bar-label').first().click();
  await expect(viewer.locator('.drill-body table')).toBeVisible();
  await expect(button('Download selected records')).toBeVisible();
  await expect(button('Cached CSV')).toHaveCount(0);
  await viewer.getByText('Show chart').click();
  await expect(viewer.locator('.drill-pane')).toBeHidden();
  await close();

  Object.assign(permissions, { export: false, drill: false });
  await page.reload();
  await open('status');
  await expect(viewer.locator('.bar-group')).toHaveCount(2);
  await expect(viewer.locator('.drill-hint, .drill-mark, .viewer-footer button')).toHaveCount(0);
  await expect(button('Show tile SQL')).toHaveCount(0);
  await close();

  // Refuse even a plausible first row in a stale, incomplete or multi-row stream.
  const cases = [
    ['spend', [[100]], '100'], ['zero', [[0]], '0'], ['missing', [[null]], 'NULL'],
    ['empty', [], /No matching/], ['groups', [[20], [80]], /more than one/],
    ['partial', [[20]], /truncated/, { limitReached: true }],
    ['lost', [[20]], /did not receive/, { rowCount: 2 }],
    ['unknown', [[20]], /aggregation report/], ['legacy', [[20]], /aggregation report/],
    ['stopped', [[20]], /Stopped/, { type: 'error', message: 'Stopped' }],
  ];
  tiles.length = 0;
  for (const [id, rows, , completion] of cases) {
    const measure = id === 'legacy' ? { table: 'summary', column: 'amount', aggregate: 'none' }
      : { ...field('spend'), aggregate: 'sum' };
    const comparison = { kind: 'target', value: id === 'zero' ? '0' : '80', favorable: 'lower' };
    tiles.push({ id, title: id, kind: 'kpi', dimensions: [], measures: [measure], detailFields: [], comparison });
    if (id !== 'unknown') plans[id] = { scalar: true };
    data[id] = [['SUM(Orders.spend)'], rows, completion];
  }
  await page.setViewportSize({ width: 1440, height: 900 });
  await page.reload();
  for (const [id, , expected] of cases) {
    if (typeof expected === 'string') await expect(card(id).locator('.kpi-value strong')).toHaveText(expected);
    else {
      await expect(card(id).locator('.empty-state')).toHaveText(expected);
      await expect(card(id).locator('.kpi-value')).toHaveCount(0);
      await expect(card(id).locator('.kpi-comparison')).toHaveCount(0);
    }
  }
  await expect(card('spend').locator('.kpi-difference')).toHaveText('Difference +20 (+25%)');
  await expect(card('spend').locator('.kpi-outcome')).toHaveText('Unfavorable · Lower is better');
  await expect(card('zero').locator('.kpi-difference')).toHaveText('Difference 0 · No percentage at zero');
  await expect(card('zero').locator('.kpi-outcome')).toHaveText('At target · Lower is better');
  await expect(card('missing').locator('.kpi-comparison')).toContainText('Variance unavailable');
  await expect(card('missing').locator('[data-outcome]')).toHaveCount(0);
  if (process.argv[2]) await page.screenshot({ path: process.argv[2] + '/kpis.png', fullPage: true });
  await page.setViewportSize({ width: 390, height: 844 });
  await open('groups');
  await expect(viewer.locator('.empty-state')).toHaveText(/more than one/);
  await expect(viewer.locator('.kpi-value')).toHaveCount(0);
  if (process.argv[2]) await page.screenshot({ path: process.argv[2] + '/groups.png' });
  await close();

  // The streamed labels, rather than the internal column aliases or an
  // author catalog, describe the measure to both readers and cached CSV.
  tiles.length = 0;
  const measure = { id: 'sales', modelRevision: 1 };
  const label = 'Net sales';
  for (const kind of ['kpi', 'bar', 'aggregate', 'line', 'donut']) {
    const scalar = kind === 'kpi';
    tiles.push({ id: kind, kind, title: scalar ? 'Sales' : 'Sales by status', dimensions: scalar ? [] : [status],
      measure, measures: [], detailFields: [field('id')] });
    plans[kind] = { outputLabels: scalar ? [label] : ['Status', label], drillAvailable: true, ...(scalar && { scalar }) };
    data[kind] = scalar ? [['output_1'], [[20.5]]] : [['output_1', 'output_2'], [['paid', 12.5], [null, 8]]];
  }
  Object.assign(permissions, { edit: true, export: true, drill: true });
  const baseline = { kind: 'baseline', value: '20', favorable: 'higher' };
  plans.kpi.measure = { ...measure, outputIndex: 0 };
  data.kpi[1][0][0] = '00123';
  await page.setViewportSize({ width: 1440, height: 900 });
  await page.reload();
  await expect(card('kpi').locator('.kpi-value span')).toHaveText(label);
  await expect(card('kpi').locator('.kpi-value strong')).toHaveText('00123');
  tiles[0].comparison = baseline;
  data.kpi[1][0][0] = 20.5;
  await page.reload();
  await expect(card('kpi').locator('.kpi-difference')).toHaveText('Difference +0.5 (+2.5%)');
  await open('aggregate');
  const download = page.waitForEvent('download');
  await button('Cached CSV').click();
  assert.equal(await readFile(await (await download).path(), 'utf8'), '"Status","Net sales"\r\n"paid","12.5"\r\n\\N,"8"');
  await close();

  permissions.edit = false;
  delete plans.kpi.measure;
  delete tiles[0].comparison;
  data.kpi[1][0][0] = '1e4';
  for (const tile of tiles) { delete tile.measure; tile.detailFields = []; }
  const sourceReads = [];
  page.on('request', request => { if (request.url().includes('/api/v1/schemoo/') || request.url().endsWith('/plan')) sourceReads.push(request.url()); });
  await page.reload();
  await expect(card('kpi').locator('strong')).toHaveText('1e4');
  tiles[0].comparison = baseline;
  data.kpi[1][0][0] = 20.5;
  await page.reload();
  await expect(card('kpi').locator('.kpi-difference')).toHaveText('Difference +0.5 (+2.5%)');
  await expect(card('bar').locator('.bar-measure-caption')).toHaveText(label);
  await expect(card('line').locator('.chart-legend')).toHaveText(label);
  await expect(card('donut').locator('.donut-entry')).toHaveCount(2);
  await expect(card('aggregate').locator('thead')).toContainText(label);
  if (process.argv[2]) await page.screenshot({ path: process.argv[2] + '/viewer-desktop.png', fullPage: true });
  await open('aggregate');
  const cells = viewer.locator('tbody tr').last().locator('td');
  await cells.first().press('ArrowRight');
  await expect(cells.last()).toBeFocused();
  await page.keyboard.press('Enter');
  await expect(viewer.locator('.drill-body table')).toBeVisible();
  assert.deepEqual(drills.at(-1), { dimensions: [{ ...status, value: null }], measureIndex: 0 });
  await page.evaluate(() => {
    HTMLFormElement.prototype.submit = function () { window.selectionExport = JSON.parse(new FormData(this).get('payload')); };
  });
  await button('Download selected records').click();
  await page.waitForFunction(() => window.selectionExport);
  assert.deepEqual(await page.evaluate(() => window.selectionExport), { expectedRevision: 1, selections: {}, selection: drills.at(-1) });
  await close();
  await page.setViewportSize({ width: 390, height: 844 });
  await open('bar');
  await expect(viewer.locator('.bar-group').first()).toHaveAttribute('tabindex', '0');
  await viewer.locator('.bar-group').first().press('Enter');
  await expect(viewer.locator('.drill-body table')).toBeVisible();
  assert.deepEqual(drills.at(-1), { dimensions: [{ ...status, value: 'paid' }], measureIndex: 0 });
  await close();
  await open('kpi');
  await expect(viewer.locator('.kpi-value span')).toHaveText(label);
  await expect(viewer.locator('.kpi-reference')).toHaveText('Baseline 20');
  await expect(viewer.locator('.kpi-difference')).toHaveText('Difference +0.5 (+2.5%)');
  await expect(viewer.locator('.kpi-outcome')).toHaveText('Favorable · Higher is better');
  assert.ok(await viewer.locator('.kpi-summary').evaluate(el => el.scrollWidth <= el.clientWidth));
  await expect(viewer.locator('[aria-label*="SQL"]')).toHaveCount(0);
  await expect(button('Cached CSV')).toHaveCount(0);
  if (process.argv[2]) await page.screenshot({ path: process.argv[2] + '/viewer-phone.png' });
  await viewer.locator('.kpi-value').press('Space');
  await expect(viewer.locator('.drill-body table')).toBeVisible();
  assert.deepEqual(drills.at(-1), { dimensions: [], measureIndex: 0 });
  await close();
  assert.deepEqual(sourceReads, []);
  delete plans.kpi.scalar;
  plans.bar.drillAvailable = false;
  // A valid labeled preview stays visible, but a lone numerator cannot
  // stand in for the complete set of contributing components.
  plans.aggregate.drillComponents = [{ componentIndex: 0, role: 'Numerator', grain: 'group', label: 'Units' }];
  await page.reload();
  await expect(card('kpi').locator('.empty-state')).toContainText('aggregation report');
  await expect(card('kpi').locator('.kpi-value')).toHaveCount(0);
  await open('aggregate');
  await expect(viewer.locator('tbody')).toContainText('paid');
  await expect(viewer.locator('.drill-mark, .component-picker')).toHaveCount(0);
  await close();
  await open('bar');
  await expect(viewer.locator('.bar-group')).toHaveCount(2);
  await expect(viewer.locator('.drill-mark')).toHaveCount(0);
  await close();
  console.log('Projected measure tiles, scalar proof, keyboard drill, CSV labels and selection export passed.');

  // A nested calculation may reuse an input at both grains. Its index comes
  // from the plan, never from a label, array position or a local formula.
  const pin = { id: 'weighted', modelRevision: 1 };
  const calculation = { ...pin, outputIndex: 2, calculation: { operation: 'percent_of_total',
    numeratorId: 'rate', denominatorId: 'rate', denominatorGrain: 'total', filterScope: 'filtered' } };
  const components = [
    { componentIndex: 0, label: 'Units sold', role: 'Numerator / Numerator', grain: 'group' },
    { componentIndex: 3, label: 'Orders', role: 'Denominator / Denominator', grain: 'total' },
    { componentIndex: 1, label: 'Orders', role: 'Numerator / Denominator', grain: 'group' },
    { componentIndex: 2, label: 'Units sold', role: 'Denominator / Numerator', grain: 'total' },
  ];
  const tile = { id: 'weighted', kind: 'aggregate', title: 'Order share', dimensions: [status, date], measures: [], detailFields: [] };
  tiles.splice(0, tiles.length, tile);
  plans.weighted = { outputLabels: ['Status', 'Date', 'Order share'], drillAvailable: true, drillComponents: components };
  data.weighted = [['status', 'day', 'output'], [['paid', null, 0.625]], { limitReached: true }];
  data.raw = {
    0: [['Order ID', 'Units'], [[8, 3]]],
    3: [['Order ID', 'Units'], [[8, 3], [12, 7]]],
  };
  const mark = { dimensions: [{ ...status, value: 'paid' }, { ...date, value: null }], measureIndex: 0 };
  const picker = viewer.getByRole('region', { name: 'Choose a component' });
  const options = picker.getByRole('button');
  const selectedCell = viewer.locator('.expanded-chart-body td').last();
  const initial = drills.length;
  for (const edit of [true, false]) {
    permissions.edit = edit;
    if (edit) { tile.measure = pin; tile.detailFields = [field('id'), field('units')]; plans.weighted.measure = calculation; }
    else { delete tile.measure; tile.detailFields = []; delete plans.weighted.measure; }
    const size = edit ? 'desktop' : 'phone';
    await page.setViewportSize(edit ? { width: 1440, height: 900 } : { width: 390, height: 844 });
    await page.reload();
    await open('weighted');
    await selectedCell.press('Enter');
    await expect(options.first()).toBeFocused();
    await expect(options).toHaveCount(4);
    await expect(options.first()).toHaveAccessibleName('Units sold Selected group Numerator / Numerator');
    await expect(options.nth(1)).toHaveAccessibleName('Orders All filtered groups Denominator / Denominator');
    await expect(picker).toContainText('outside the preview');
    await expect(viewer.locator('.drill-pane .viewer-footer')).toBeHidden();
    if (process.argv[2]) await page.screenshot({ path: process.argv[2] + '/choices-' + size + '.png' });
    await page.keyboard.press('Escape');
    await expect(selectedCell).toBeFocused();
    const before = drills.length;
    await selectedCell.press('Space');
    await expect(options.first()).toBeFocused();
    assert.equal(drills.length, before);
    await page.keyboard.press('Enter');
    await expect(viewer.locator('.drill-body table')).toBeVisible();
    assert.deepEqual(drills.at(-1), { ...mark, componentIndex: 0 });
    await expect(viewer.locator('.drill-body tbody tr')).toHaveCount(1);
    await expect(viewer.locator('.filter-chips')).toContainText('ordered_at is NULL');
    await expect(viewer.locator('.drill-pane .pane-title')).toBeFocused();
    await button('Change component').press('Enter');
    await expect(options.first()).toBeFocused();
    await page.keyboard.press('Tab');
    await page.keyboard.press('Enter');
    await expect(viewer.locator('.drill-body table')).toBeVisible();
    const selection = { ...mark, componentIndex: 3 };
    assert.deepEqual(drills.at(-1), selection);
    await expect(viewer.locator('.filter-chips')).toContainText('Orders · Denominator / Denominator · All filtered groups');
    await expect(viewer.locator('.filter-chips')).not.toContainText('paid');
    await expect(viewer.locator('.drill-pane')).toContainText('Raw contributing records');
    await expect(viewer.locator('.drill-body')).toContainText('Order ID');
    await expect(viewer.locator('.drill-body tbody tr')).toHaveCount(2);
    if (process.argv[2]) await page.screenshot({ path: process.argv[2] + '/contributors-' + size + '.png' });
    const payload = { expectedRevision: 1, selections: {}, selection };
    if (edit) {
      await button('Show detail SQL').click();
      await expect(page.getByRole('dialog', { name: 'Detail rows · generated SQL' })).toBeVisible();
      assert.deepEqual(detailPlans, [payload]);
      await button('Close SQL').click();
      const raw = page.waitForEvent('download');
      await button('Cached CSV').click();
      assert.equal(await readFile(await (await raw).path(), 'utf8'), '"Order ID","Units"\r\n"8","3"\r\n"12","7"');
    } else {
      await expect(button('Show detail SQL')).toHaveCount(0);
      await expect(button('Cached CSV')).toHaveCount(0);
    }
    await page.evaluate(() => {
      HTMLFormElement.prototype.submit = function () { window.selected = JSON.parse(new FormData(this).get('payload')); };
    });
    await button('Download selected records').click();
    await page.waitForFunction(() => window.selected);
    assert.deepEqual(await page.evaluate(() => window.selected), payload);
    await button('Close details').click();
    await expect(selectedCell).toBeFocused();
    await close();
  }
  assert.equal(detailPlans.length, 1);
  permissions.drill = permissions.export = false;
  await page.reload();
  await open('weighted');
  await expect(viewer.locator('tbody')).toContainText('0.625');
  await expect(viewer.locator('.drill-mark, .component-picker, .viewer-footer button')).toHaveCount(0);
  await close();
  Object.assign(permissions, { edit: true, drill: true, export: true });
  tile.measure = pin;
  plans.weighted.measure = { ...calculation, modelRevision: 2 };
  await page.reload();
  await open('weighted');
  await expect(viewer.locator('.empty-state')).toContainText('does not match');
  await expect(viewer.locator('.drill-mark, .component-picker, .viewer-footer button')).toHaveCount(0);
  assert.equal(drills.length, initial + 4);
  await close();

  // An ungrouped result has one filtered set, even with a denominator at
  // total grain. A stale preview cannot be used as its contributor grid.
  Object.assign(permissions, { edit: false, drill: true, export: false });
  delete tile.measure;
  Object.assign(tile, { kind: 'kpi', dimensions: [], detailFields: [] });
  tile.comparison = { kind: 'target', value: '0.8', favorable: 'higher' };
  data.weighted = [['output'], [[1]]];
  plans.weighted = { scalar: true, outputLabels: ['Share'], drillAvailable: true, drillComponents: [
    { componentIndex: 0, label: 'Orders', role: 'Numerator and denominator', grain: 'total' },
  ] };
  staleDrill = true;
  await page.reload();
  await open('weighted');
  await expect(viewer.locator('.kpi-difference')).toHaveText('Difference +0.2 (+25%)');
  await viewer.locator('.kpi-value').press('Enter');
  await expect(options.first()).toHaveAccessibleName('Orders All filtered rows Numerator and denominator');
  await options.first().press('Enter');
  await expect(viewer.locator('.drill-body')).toContainText('do not match the selected component');
  await expect(viewer.locator('.drill-body table')).toHaveCount(0);
  staleDrill = false;
  await button('Retry detail rows').press('Enter');
  await expect(viewer.locator('.drill-body table')).toBeVisible();
  await expect(viewer.locator('.filter-chips')).toContainText('All filtered rows');
  assert.deepEqual(drills.at(-1), { dimensions: [], measureIndex: 0, componentIndex: 0 });
  await close();
  console.log('Composite group and total drill choices, keyboard return, raw CSV, plan and export parity, grants and stale preview passed.');
  console.log('Measure names, row sizing, overlap, scroll cues, SQL, selection scope, pane retention and grants passed.');
});
