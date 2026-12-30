// Run from the repo root with node testing/schemer-read-cost.mjs [private evidence directory].
import assert from 'node:assert/strict';
import { readFile, writeFile } from 'node:fs/promises';
import { expect } from '@playwright/test';
import { offlineReport } from './schemer-fixture.mjs';

const api = '/api/v1/schemer/dashboards';
const field = column => ({ table: 'o', column });
const tiles = [
  { id: 'regions', title: 'Orders by region', kind: 'bar', dimensions: [field('region')], measures: [{ ...field('id'), aggregate: 'count' }] },
  { id: 'orders', title: 'Recent orders', kind: 'detail', dimensions: [field('id'), field('region')], measures: [] },
];
const dashboard = { id: 'sales', name: 'Order activity', ownerId: 'author', modelId: 'm', modelRevision: 1, revision: 2, selections: {}, tiles };
const model = { id: 'm', revision: 1, name: 'Sales', connectionId: 'shop', database: 'shop', namespace: 'public',
  bindingKey: 'a'.repeat(64), definition: { scopes: [], nodes: [{ id: 'o', table: 'orders', label: 'Orders' }] } };
const catalog = { connectionId: 'shop', connectionRevision: 1, tables: [] };
const permissions = { edit: true, drill: true, export: true };
const requests = [], stops = [];
let mode, held, exportBody;
function check(action, ...expected) {
  assert.deepEqual(requests, expected, action);
  console.log(action, JSON.stringify(requests));
  requests.length = 0;
}

async function handle(route, path) {
  const ok = json => route.fulfill({ json });
  if (path === '/api/v1/auth/me') return ok({ user: { username: 'test' }, capabilities: ['schemer:access', 'schemer:author', 'schemoo:access'] });
  if (path === api) return ok({ dashboards: [{ ...dashboard, tileCount: tiles.length }] });
  if (path.endsWith('/context')) {
    requests.push('context');
    if (mode === 'hold') await new Promise(resolve => { held = resolve; });
    if (mode === 'conflict') return route.fulfill({ status: 409, json: { error: { code: 'model_revision_conflict', message: 'Model changed.' } } });
    return ok({ dashboard, permissions, model, catalog: permissions.edit ? catalog : {} });
  }
  if (!path.endsWith('/executions/stream')) return route.abort();
  const { expectedRevision, selection } = route.request().postDataJSON();
  assert.equal(expectedRevision, dashboard.revision);
  const single = path.includes('/tiles/');
  const selected = single ? tiles.filter(tile => path.endsWith('/tiles/' + tile.id + '/executions/stream')) : tiles;
  requests.push(selection ? 'drill' : single ? selected[0].id : 'batch');
  if (mode === 'busy') return route.fulfill({ status: 503, headers: { 'Retry-After': '1' },
    json: { error: { code: 'report_capacity_exceeded', message: 'Busy' } } });
  const snapshotAt = single ? '2026-10-08T14:15:00Z' : '2026-10-08T14:00:00Z';
  const frames = [{ type: 'start', snapshotAt, tiles: selected.map(({ id: tileId }) => ({
    tileId, plan: { drillAvailable: !selection, drill: !!selection },
  })) }, { type: 'execution', executionId: 'example' }];
  for (const { id: tileId } of selected) {
    const groups = tileId === 'regions' && !selection;
    const columns = (groups ? ['Region', 'Orders'] : ['ID', 'Region']).map(name => ({ name }));
    frames.push({ type: 'rows', tileId, columns, rows: [groups ? ['West', 43] : [17, 'West']] });
    if (!selection) frames.push({ type: 'rows', tileId, columns, rows: [groups ? ['North', 21] : [24, 'North']] });
    frames.push({ type: 'complete', tileId, rowCount: selection ? 1 : 2, limitReached: mode === 'limited' });
  }
  frames.push({ type: 'end' });
  return route.fulfill({ body: frames.map(frame => JSON.stringify(frame) + '\n').join(''), contentType: 'application/x-ndjson' });
}

// Playwright fulfills a route in one piece. Pause delivery of its final rows
// after the first tile completes so Chromium exercises the real NDJSON reader.
async function pauseBatch(page) {
  await page.evaluate(() => {
    const fetch = window.fetch;
    window.fetch = async (...args) => {
      const response = await fetch(...args);
      if (!response.url.endsWith('/sales/executions/stream')) return response;
      window.fetch = fetch;
      const lines = (await response.text()).trimEnd().split('\n');
      const bytes = part => new TextEncoder().encode(part.join('\n') + '\n');
      return new Response(new ReadableStream({
        start(controller) {
          controller.enqueue(bytes(lines.slice(0, -3)));
          window.finishBatch = () => { controller.enqueue(bytes(lines.slice(-3))); controller.close(); };
          args[1].signal.addEventListener('abort', () => controller.error(args[1].signal.reason));
        },
      }));
    };
  });
}

await offlineReport(handle, async page => {
  const button = name => page.getByRole('button', { name, exact: true });
  const summary = page.locator('.snapshot-summary'), work = page.locator('#dashboard-status');
  const regions = page.locator('[data-tile-id=regions]'), orders = page.locator('[data-tile-id=orders]');
  const dialog = page.locator('.expanded-dialog');
  const open = card => card.press('Enter');
  const close = () => button('Close expanded tile').click();
  const refresh = () => button('Refresh dashboard').click();
  const drill = () => dialog.locator('.bar-label').first().click();
  const capture = async name => {
    for (const width of [1440, 390]) {
      await page.setViewportSize({ width, height: width === 390 ? 844 : 900 });
      assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth
        && [...document.querySelectorAll('.dashboard-tools, .tile-footer, .viewer-footer, .expanded-pane-header')]
          .every(node => node.scrollWidth <= node.clientWidth + 1)), name + ' ' + width);
      if (process.argv[2]) await writeFile(`${process.argv[2]}/${name}-${width}.png`, await page.screenshot({ fullPage: !await dialog.count() }));
    }
  };
  await page.route('**/common/query-controls/*', route => {
    const stop = route.request().method() === 'DELETE';
    if (stop) stops.push(route.request().url());
    return route.fulfill({ json: { state: stop ? 'confirmed' : 'completed' } });
  });
  // Fresh downloads use a new window and a native form POST.
  await page.context().route('**/export', route => {
    requests.push('export');
    assert.ok(route.request().url().endsWith('/tiles/orders/export'));
    exportBody = JSON.parse(new URLSearchParams(route.request().postData()).get('payload'));
    return route.fulfill({ contentType: 'text/csv', headers: { 'Content-Disposition': 'attachment; filename="fresh.csv"' },
      body: 'ID,Region\n17,West\n24,North\n35,East' });
  });
  await expect(work).toContainText('Refresh queries 2 tiles · Expand uses cached rows');
  check('Open', 'context', 'batch');
  await open(orders);
  await dialog.getByRole('button', { name: 'Sort by ID' }).click();
  await close();
  await open(regions);
  check('Expand, sort, close, expand');
  for (const first of [true, false]) {
    await drill();
    await expect(dialog.locator('.drill-body table')).toBeVisible();
    await button('Close details').click();
    check(first ? 'First drill' : 'Reopen author drill', ...(first ? ['context', 'drill'] : []));
  }
  mode = 'hold';
  await dialog.locator('.bar-label').last().click();
  await expect.poll(() => !!held).toBe(true);
  await button('Stop details').click();
  await expect(dialog.locator('.drill-pane .viewer-status')).toContainText('Stop confirmed');
  mode = null; held(); held = null;
  check('Stop drill before source dispatch', 'context');
  await button('Retry detail rows').click();
  await expect(dialog.locator('.drill-body table')).toBeVisible();
  await button('Close details').click();
  check('Explicit drill retry', 'context', 'drill');

  mode = 'hold';
  await button('Refresh tile').click();
  await expect(work).toContainText('1 request waiting · 1 tile left');
  await expect.poll(() => !!held).toBe(true);
  check('Wait for scope verification', 'context');
  mode = 'limited'; held(); held = null;
  await expect(summary).toContainText('Mixed snapshots');
  check('Individual refresh', 'regions');

  mode = null;
  await pauseBatch(page);
  await refresh();
  await expect(work).toContainText('1 source read active · 1 tile left');
  await expect(summary).toContainText('1 complete 1 running');
  await expect(page.locator('#stop-dashboard')).toHaveText('Stop');
  await capture('active');
  await open(orders);
  await expect(dialog.locator('.viewer-status').first()).toContainText('Reading source');
  await expect(dialog.locator('.export-snapshot-note')).toContainText('1 row (partial)');
  await expect(button('Refresh tile')).toHaveCount(0);
  await capture('exports');
  check('Open active batch', 'context', 'batch');
  mode = 'hold';
  const cached = page.waitForEvent('download');
  await button('Cached CSV').click();
  await expect.poll(() => !!held).toBe(true);
  await page.evaluate(() => window.finishBatch());
  await expect(dialog.locator('.export-snapshot-note')).toContainText('2 rows');
  mode = null; held(); held = null;
  assert.equal(await readFile(await (await cached).path(), 'utf8'), '"ID","Region"\r\n"17","West"');
  check('Cached subset at click', 'context');
  await button('Download full results').click();
  await expect.poll(() => exportBody).toEqual({ expectedRevision: 2, selections: {}, selection: null });
  await expect(dialog).toContainText('Transfer finished');
  check('Fresh CSV', 'export');
  await close();

  await pauseBatch(page);
  await refresh();
  await expect(work).toContainText('1 source read active · 1 tile left');
  await open(orders);
  await dialog.getByRole('button', { name: 'Stop dashboard queries' }).click();
  await expect(summary).toContainText('1 complete 1 stopped');
  await expect(orders.locator('.tile-status')).toContainText('Stopped · partial · 1 row cached');
  assert.equal(stops.length, 1);
  check('Stop preserves sibling and partial rows', 'context', 'batch');
  await capture('stopped');
  await button('Retry tile').click();
  await expect(summary).toContainText('Mixed snapshots');
  await expect(summary).toContainText('2 complete');
  check('Retry only interrupted tile', 'context', 'orders');

  mode = 'hold';
  await refresh();
  await expect(work).toContainText('Checking access for 2 tiles');
  await expect.poll(() => !!held).toBe(true);
  await button('Stop dashboard queries').click();
  await expect(summary).toContainText('Refresh canceled');
  mode = 'busy'; held(); held = null;
  await open(regions);
  await expect(dialog).toContainText('Refresh canceled · stale preview');
  await expect(dialog.getByRole('button', { name: 'Refresh dashboard' })).toBeVisible();
  await expect(dialog.getByRole('button', { name: /CSV|Download|SQL|Refresh tile/ })).toHaveCount(0);
  await close();
  check('Canceled refresh preserves read-only expansion without a new query', 'context');
  await button('Retry').click();
  await expect(summary).toContainText('Waiting for capacity');
  await expect(button('Retry')).toBeDisabled();
  await expect(button('Retry')).toBeEnabled();
  check('Capacity deadline enables manual Retry only', 'context', 'batch');
  mode = 'conflict';
  await button('Retry').click();
  await expect(summary).toHaveText('2 not run');
  await open(regions);
  await regions.locator('h2').click();
  await expect(dialog).toHaveCount(0);
  check('No hidden query on empty tile after conflict', 'context');

  mode = null; permissions.edit = false;
  await button('Retry').click();
  await expect(summary).toContainText('2 complete');
  await open(regions);
  await expect(button('Cached CSV')).toHaveCount(0);
  check('Viewer recovers using new grant', 'context', 'batch');
  await dialog.getByRole('button', { name: 'Refresh dashboard' }).click();
  await expect.poll(() => requests.length).toBe(2);
  await expect(summary).toContainText('2 complete');
  check('Viewer refresh checks all siblings', 'context', 'batch');
  await open(regions);
  await drill();
  await expect(dialog.locator('.drill-body table')).toBeVisible();
  await button('Close details').click();
  permissions.drill = false;
  await drill();
  await expect(dialog).toHaveCount(0);
  await expect(page.locator('.analytics-tile')).toHaveCount(0);
  check('Recheck viewer drill after grant change', 'context', 'drill', 'context');
});
