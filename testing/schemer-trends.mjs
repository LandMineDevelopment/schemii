// Offline mounted editor and viewer. Run with node testing/schemer-trends.mjs [private capture directory].
import assert from 'node:assert/strict';
import { expect as playwrightExpect } from '@playwright/test';
import { offlineReport } from './schemer-fixture.mjs';

const expect = playwrightExpect.configure({ timeout: 1500 });
const api = '/api/v1/schemer/dashboards';
const field = column => ({ table: 'o', column });
const date = field('ordered_at'), region = field('region');
const columns = [
  { name: 'id', family: 'integer' }, { name: 'ordered_at', family: 'timestamp' },
  { name: 'delivered', family: 'date' }, { name: 'region', family: 'text' }, { name: 'amount', family: 'numeric' },
];
const catalog = { connectionId: 'archive', connectionRevision: 1, tables: [{ name: 'orders', columns }] };
const sales = { id: 'sales', label: 'Sales', aggregate: 'sum', visibility: 'visible', additivity: 'additive',
  input: { ...field('amount'), family: 'numeric' }, factKey: ['id'], requiredScopeIds: [],
  timeField: date, dimensions: [region, date, field('delivered')] };
const distinct = { ...sales, id: 'regions', label: 'Distinct regions', aggregate: 'count_distinct',
  additivity: 'non_additive', input: { ...region, family: 'text' } };
const model = { id: 'm', revision: 4, name: 'Orders', database: 'snapshot', namespace: 'main', connectionId: 'archive',
  definition: { nodes: [{ id: 'o', label: 'Orders', table: 'orders' }], measures: [sales, distinct,
    { ...sales, id: 'restricted', label: 'Restricted', dimensions: [field('delivered')] }], scopes: [] } };
const dashboard = { id: 'a', name: 'Weekly report', modelId: 'm', modelRevision: 4, revision: 1, selections: {}, tiles: [] };
const timeAnalysis = { ...date, granularity: 'week', weekStart: 'sunday', timezone: 'America/Puerto_Rico',
  comparison: 'previous_period', runningTotal: true };
const outputLabels = ['Ordered', 'Region', 'Sales', 'Sales · Previous period', 'Sales · Change', 'Sales · Change (%)', 'Sales · Running total'];
const computedOutputs = ['comparison', 'change', 'percent_change', 'running_total']
  .map((kind, i) => ({ kind, outputIndex: 3 + i, measureIndex: 0 }));
const samples = [
  ['2026-03-01', 'East', 40, null, null, null, 40],
  ['2026-03-08', 'East', 50, 40, 10, 25, 90],
  ['2026-03-15', 'East', 35, 50, -15, -30, 125],
];
let shared = false;
const puts = [], drills = [];

async function response(route, path) {
  const ok = json => route.fulfill({ json });
  if (path === '/api/v1/auth/me') return ok({ user: { username: 'test' },
    capabilities: shared ? ['schemer:access'] : ['schemer:access', 'schemer:author'] });
  if (path === api) return ok({ dashboards: [{ id: dashboard.id, name: dashboard.name, tileCount: dashboard.tiles.length }] });
  if (path.endsWith('/context')) {
    const permissions = { edit: !shared, drill: true, export: false };
    if (!shared) return ok({ dashboard, model, catalog, permissions, maximumTiles: 20 });
    const tiles = dashboard.tiles.map(({ measure, detailFields, ...tile }) => ({ ...tile, detailFields: [] }));
    return ok({ dashboard: { ...dashboard, tiles }, permissions, catalog: {},
      model: { id: 'm', revision: 4, name: 'Orders', definition: { scopes: [] }, bindingKey: 'a'.repeat(64) } });
  }
  if (path === api + '/a' && route.request().method() === 'PUT') {
    const payload = route.request().postDataJSON();
    puts.push(payload);
    dashboard.tiles = structuredClone(payload.tiles);
    dashboard.revision++;
    return ok(dashboard);
  }
  if (!path.endsWith('/executions/stream')) return route.abort();
  const { selection } = route.request().postDataJSON();
  if (selection) drills.push(selection);
  const tileId = dashboard.tiles[0].id;
  const plan = selection ? { drill: true, outputLabels: ['Order ID'] }
    : { outputLabels, timeAnalysis, computedOutputs, timeDimensionIndex: 0, drillAvailable: true,
      ...(!shared && { measure: { id: 'sales', aggregate: 'sum', modelRevision: 4, outputIndex: 2 } }) };
  const rows = selection ? [[501]] : samples;
  const frames = [
    { type: 'start', tiles: [{ tileId, plan }] },
    { type: 'rows', tileId, columns: plan.outputLabels.map(name => ({ name })), rows },
    { type: 'complete', tileId, rowCount: rows.length }, { type: 'end' },
  ];
  return route.fulfill({ body: frames.map(frame => JSON.stringify(frame)).join('\n'), contentType: 'application/x-ndjson' });
}

await offlineReport(response, async page => {
  const editor = page.locator('.tile-editor');
  const button = name => page.getByRole('button', { name, exact: true });
  const combo = name => editor.getByRole('combobox', { name, exact: true });
  async function choose(name, value) {
    await combo(name).fill(value);
    await combo(name).press('Enter');
  }
  const running = editor.getByRole('checkbox', { name: 'Running totals' });
  const options = editor.locator('.time-analysis-settings summary');
  const viewer = page.locator('.expanded-chart-body');
  async function capture(label, host) {
    for (const width of [1440, 390]) {
      await page.setViewportSize({ width, height: width === 390 ? 844 : 900 });
      if (host === editor) await host.locator('.time-analysis-controls').scrollIntoViewIfNeeded();
      else await expect(host.locator('.line-axis span').last()).toHaveText('2026-03-15');
      assert.ok(await host.evaluate(el => [el, ...el.querySelectorAll('.tile-editor-body, .line-viewport')].every(
        node => node.scrollWidth <= node.clientWidth + 1 && node.getBoundingClientRect().bottom <= innerHeight)));
      if (process.argv[2]) await page.screenshot({ path: process.argv[2] + '/' + label + '-' + width + '.png' });
    }
  }

  await button('Add tile').click();
  await page.getByLabel('Tile title').fill('Weekly sales');
  await choose('Analytics view', 'Line chart');
  await choose('Saved measure', 'Restricted');
  await expect(editor).toContainText('add the designated date to the measure’s compatible dimensions');
  await choose('Saved measure', 'Sales');
  await choose('Add dimensions', 'ordered_at');
  await choose('Add dimensions', 'delivered');
  await expect(combo('Dimension 2 group by')).toHaveCount(0);
  await button('Remove Dimensions 2').press('Enter');
  await choose('Add dimensions', 'region');
  await editor.getByRole('tab', { name: 'Drill-through columns' }).press('Enter');
  await choose('Add drill-through columns', 'id');
  await editor.getByRole('tab', { name: 'View & fields' }).press('Enter');
  await choose('Dimension 1 group by', 'Week');
  await options.click();
  await choose('Week starts on', 'Sunday');
  await choose('Compare with', 'Previous period');
  await running.check();
  await editor.getByLabel('Time zone').fill('Invalid/Zone');
  await button('Apply & run').press('Enter');
  await expect(editor.getByRole('alert')).toContainText('valid time zone');
  assert.equal(puts.length, 0);
  await editor.getByLabel('Time zone').fill(timeAnalysis.timezone);
  await expect(editor.locator('[role=alert]')).toBeEmpty();
  await capture('editor', editor);
  await button('Apply & run').press('Enter');
  await expect(page.locator('.tile-body .chart-legend')).toContainText('Sales · Current');
  assert.equal(puts.length, 1);
  const saved = puts[0].tiles[0];
  assert.deepEqual(saved.measure, { id: 'sales', modelRevision: 4 });
  assert.deepEqual(saved.measures, []);
  assert.deepEqual(saved.dimensions, [date, region].map(item => ({ ...item, aggregate: 'none' })));
  assert.deepEqual(saved.timeAnalysis, timeAnalysis);

  await page.reload();
  await button('Edit Weekly sales').press('Enter');
  await expect(combo('Dimension 1 group by')).toHaveValue('Week');
  await options.click();
  await expect(running).toBeChecked();
  await expect(combo('Week starts on')).toHaveValue('Sunday');
  await choose('Analytics view', 'KPI');
  await expect(page.locator('.ui-confirmation')).toContainText('calendar grouping');
  await page.locator('.ui-confirmation').getByText('Cancel').click();
  await expect(combo('Analytics view')).toHaveValue('Line chart');
  await expect(editor.getByLabel('Time zone')).toHaveValue(timeAnalysis.timezone);
  await expect(running).toBeChecked();
  await choose('Saved measure', 'Distinct regions');
  await expect(page.locator('.ui-confirmation')).toContainText('running total');
  await page.locator('.ui-confirmation').getByText('Cancel').click();
  await expect(combo('Saved measure')).toHaveValue('Sales');
  await options.click();
  await expect(running).toBeChecked();
  await choose('Saved measure', 'Distinct regions');
  await button('Use measure').click();
  await options.click();
  await expect(running).toBeDisabled();
  await expect(running).not.toBeChecked();
  await expect(combo('Compare with')).toHaveValue('Previous period');
  await choose('Analytics view', 'KPI');
  await button('Switch view').click();
  await expect(options).toHaveCount(0);
  page.once('dialog', dialog => dialog.accept());
  await button('Cancel').press('Enter');
  await expect(editor).toHaveCount(0);
  assert.equal(puts.length, 1);

  // Shared previews retain time metadata, but neither the saved pin nor source fields.
  shared = true;
  await page.reload();
  await expect(page.locator('.tile-status')).toContainText('1 missing previous-period value');
  await page.locator('.tile-header h2').click();
  await expect(viewer.locator('.comparison-points circle')).toHaveCount(2);
  await expect(viewer.locator('circle.drill-mark')).toHaveCount(3);
  await capture('chart', viewer);
  const metric = viewer.getByLabel('Displayed time measure');
  for (const [value, result] of [['change', '-15'], ['percent', '-30'], ['running', '125']]) {
    await metric.selectOption(value);
    await expect(viewer.locator('.drill-mark')).toHaveCount(0);
    await expect(viewer.locator('circle title').last()).toContainText(': ' + result);
  }
  await metric.selectOption('values');
  await viewer.locator('circle.drill-mark').nth(1).press('Enter');
  await expect(page.locator('.drill-body table')).toContainText('501');
  assert.deepEqual(drills, [{ dimensions: [{ ...date, value: '2026-03-08' }, { ...region, value: 'East' }], measureIndex: 0 }]);
  await button('Close expanded tile').click();

  dashboard.tiles[0].kind = 'aggregate';
  await page.reload();
  await page.locator('.tile-header h2').click();
  const row = viewer.locator('tr[data-result-index="1"]');
  await expect(row.locator('td')).toHaveText(samples[1].map(String));
  await expect(row.locator('td.drill-mark')).toHaveText(['50']);
  await row.locator('td.drill-mark').press('Enter');
  await expect(page.locator('.drill-body table')).toContainText('501');
  assert.deepEqual(drills, [drills[0], drills[0]]);
  console.log('Saved calendar editing, guarded conversion, shared chart metrics, aggregate grid and current-period drill passed.');
});
