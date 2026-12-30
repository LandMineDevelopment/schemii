// Run with node testing/schemer-kpi.mjs [private capture directory].
import assert from 'node:assert/strict';
import { expect } from '@playwright/test';
import { offlineReport } from './schemer-fixture.mjs';

const api = '/api/v1/schemer/dashboards';
const percent = { displayFormat: 'percent', units: '%' };
const samples = [
  ['conversion', 'Checkout', 'Conversion rate', '0.25', '0.20', percent],
  ['sales', 'Sales', 'Units sold', '1250', '1000', { displayFormat: 'number', units: 'pieces' }],
  ['returns', 'Returns', 'Return rate', null, '0.03', percent],
  ['rate', 'Engagement', 'Order rate', '0.10869565217391304348', null, { displayFormat: 'percent', units: 'orders per visit' }],
  ['zero', 'Refunds', 'Refund rate', '0', '0', percent],
  ['code', 'Inventory', 'First product code', '00123', null, { displayFormat: 'auto', units: '' }],
];
const tiles = samples.map(([id, title, , , value]) => ({
  id, title, kind: 'kpi', dimensions: [], measures: [], detailFields: [],
  comparison: value && { kind: 'baseline', value, favorable: id === 'returns' || id === 'zero' ? 'lower' : 'higher' },
}));
const dashboard = { id: 'shop', name: 'Store performance', revision: 1, modelRevision: 1, selections: {}, tiles };
const permissions = { edit: false, export: false, drill: false };
const model = { name: 'Store', database: 'shop', namespace: 'sales', revision: 1, definition: { scopes: [] }, bindingKey: 'a'.repeat(64) };
const frames = [{ type: 'start', tiles: samples.map(([tileId, , label, , , kpiPresentation]) => ({
  tileId, plan: { scalar: true, outputLabels: [label], kpiPresentation, drillAvailable: false },
})) }];
for (const [tileId, , name, value] of samples) {
  frames.push({ type: 'rows', tileId, columns: [{ name }], rows: [[value]] }, { type: 'complete', tileId, rowCount: 1 });
}
frames.push({ type: 'end' });

await offlineReport((route, path) => {
  if (path === '/api/v1/auth/me') return route.fulfill({ json: { user: { username: 'viewer' }, capabilities: ['schemer:access'] } });
  if (path === api) return route.fulfill({ json: { dashboards: [dashboard] } });
  if (path.endsWith('/context')) return route.fulfill({ json: { dashboard, model, permissions, catalog: {} } });
  if (path.endsWith('/executions/stream')) return route.fulfill({
    contentType: 'application/x-ndjson', body: frames.map(frame => JSON.stringify(frame)).join('\n'),
  });
  return route.abort();
}, async page => {
  const card = id => page.locator(`[data-tile-id="${id}"]`);
  const conversion = card('conversion');
  const rate = async host => {
    await expect(host.locator('.kpi-value strong')).toHaveText('25%');
    await expect(host.locator('.kpi-value span')).toHaveText('Conversion rate');
    await expect(host.locator('.kpi-reference')).toHaveText('Baseline 20%');
    await expect(host.locator('.kpi-difference')).toHaveText('Difference +5 percentage points');
    await expect(host.locator('.kpi-relative')).toHaveText('Relative change +25%');
    await expect(host.locator('.drill-mark')).toHaveCount(0);
  };
  await rate(conversion);
  await expect(card('sales').locator('.kpi-value span')).toHaveText('Units sold · pieces');
  await expect(card('sales').locator('.kpi-reference')).toHaveText('Baseline 1,000 pieces');
  await expect(card('sales').locator('.kpi-difference')).toHaveText('Difference +250 pieces');
  await expect(card('returns').locator('.kpi-value strong')).toHaveText('NULL');
  await expect(card('returns').locator('.kpi-reference')).toHaveText('Baseline 3%');
  await expect(card('returns').locator('.kpi-difference, [data-outcome]')).toHaveCount(0);
  await expect(card('rate').locator('.kpi-value strong')).toHaveText('10.869565217391304348%');
  await expect(card('rate').locator('.kpi-value span')).toHaveText('Order rate · orders per visit');
  await expect(card('zero').locator('.kpi-value strong')).toHaveText('0%');
  await expect(card('zero').locator('.kpi-relative')).toHaveText('Relative change unavailable for a zero baseline');
  await expect(card('code').locator('.kpi-value strong')).toHaveText('00123');
  for (const width of [1440, 390]) {
    await page.setViewportSize({ width, height: width === 390 ? 844 : 900 });
    await page.evaluate(() => document.fonts.ready);
    const clipped = await page.locator('.tile-body, .kpi-summary').evaluateAll(nodes =>
      nodes.filter(n => n.scrollWidth > n.clientWidth + 1 || n.scrollHeight > n.clientHeight + 1).map(n => n.className));
    assert.deepEqual(clipped, []);
    assert.ok(await card('rate').locator('strong').evaluate(n => n.clientHeight <= parseFloat(getComputedStyle(n).lineHeight) + 1));
    if (process.argv[2]) await page.screenshot({ path: `${process.argv[2]}/kpi-${width}.png`, fullPage: true });
    await conversion.locator('h2').click();
    const expanded = page.locator('.expanded-dialog');
    await rate(expanded);
    await expect(expanded.locator('[aria-label*="SQL"]')).toHaveCount(0);
    if (process.argv[2]) await page.screenshot({ path: `${process.argv[2]}/expanded-${width}.png` });
    await expanded.getByRole('button', { name: 'Close expanded tile' }).click();
  }

  // Authors receive the original pin. Formatting must leave the drill and CSV raw.
  const author = await page.evaluate(async ({ tile, percent }) => {
    const { renderVisualization } = await import('/schemer-assets/visualizations.js');
    const { csvContent } = await import('/schemer-assets/report-state.js');
    const host = document.createElement('div');
    tile.measure = { id: 'rate', modelRevision: 1 };
    const plan = { scalar: true, drillAvailable: true, outputLabels: ['Rate'], measure: { ...tile.measure, ...percent, outputIndex: 0 } };
    const result = { rows: [['0.25']], columns: [{ name: 'Rate' }], plan, complete: true };
    let drill;
    const render = state => {
      renderVisualization(host, tile, { ...result, ...state }, { onDrill: point => { drill = point; } });
      return host.querySelector('.kpi-value strong')?.textContent;
    };
    const value = render({});
    host.querySelector('.drill-mark').click();
    const blocked = [{ stale: true }, { loading: true }, { rows: [[]] }, { rows: [[0], [1]] },
      { plan: { ...plan, scalar: false } }, { plan: { ...plan, measure: { ...plan.measure, modelRevision: 2 } } }]
      .every(state => !render(state) && !host.querySelector('.kpi-comparison, .drill-mark'));
    const baseline = tile.comparison.value;
    delete tile.comparison;
    const missingPin = render({ plan: { ...plan, measure: undefined, kpiPresentation: percent } });
    return { value, drill, blocked, csv: csvContent(result), baseline, missingPin: !!missingPin };
  }, { tile: tiles[0], percent });
  assert.deepEqual(author, { value: '25%', drill: { dimensions: [], measureIndex: 0 }, blocked: true,
    csv: '"Rate"\r\n"0.25"', baseline: '0.20', missingPin: false });
  console.log('Saved KPI cards and expanded views fit at 390 and 1440 px. Checked viewer restrictions, raw CSV and drill.');
});
