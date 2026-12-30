// Run from the repository root with node testing/schemer-snapshot.mjs [private evidence directory].
import assert from 'node:assert/strict';
import { writeFile } from 'node:fs/promises';
import { expect } from '@playwright/test';
import { offlineReport } from './schemer-fixture.mjs';

const api = '/api/v1/schemer/dashboards';
const date = { table: 'o', column: 'ordered_at' };
const measures = [{ table: 'o', column: 'id', aggregate: 'count' }];
const tiles = [
  { id: 'regions', title: 'Orders by region', kind: 'bar', dimensions: [{ table: 'o', column: 'region' }], measures },
  { id: 'monthly', title: 'Monthly orders', kind: 'line', dimensions: [date], measures,
    timeAnalysis: { ...date, timezone: 'UTC', granularity: 'month', comparison: 'previous_period' } },
];
const dashboard = { id: 'orders', name: 'Order activity', ownerId: 'author', modelId: 'm', modelRevision: 1,
  revision: 2, selections: {}, tiles };
const model = { id: 'm', revision: 1, name: 'Sales', connectionId: 'test', database: 'shop',
  namespace: 'public', definition: { scopes: [], nodes: [{ id: 'o', table: 'orders', label: 'Orders' }] } };
const catalog = { connectionId: 'test', connectionRevision: 1, tables: [] };
const permissions = { edit: true, drill: true, export: true };
const batch = '2026-10-08T11:15:30.012345+00:00', later = '2026-10-08T07:17:41-04:00';
const start = '2026-10-08 11:15:30 UTC', individual = '2026-10-08 11:17:41 UTC';
const reads = [];
let pending, mode = 'success';
function hold(suffix) {
  let release;
  const ready = new Promise(resolve => { release = resolve; });
  pending = { suffix, ready };
  return release;
}
async function handle(route, path) {
  const ok = json => route.fulfill({ json });
  if (path === '/api/v1/auth/me') return ok({ user: { username: 'test' },
    capabilities: ['schemer:access', 'schemer:author', 'schemoo:access'] });
  if (path === api) return ok({ dashboards: [{ ...dashboard, tileCount: tiles.length }] });
  reads.push(path);
  if (pending && path.endsWith(pending.suffix)) {
    const { ready } = pending;
    pending = null;
    await ready;
  }
  if (path.endsWith('/context')) {
    if (mode === 'unavailable') return route.fulfill({ status: 503, json: { error: { message: 'Try again.' } } });
    if (mode === 'conflict') return route.fulfill({ status: 409,
      json: { error: { code: 'model_revision_conflict', message: 'Model changed. Reload the report.' } } });
    return ok({ dashboard, model, catalog, permissions });
  }
  if (!path.endsWith('/executions/stream')) return route.abort();
  const single = path.includes('/tiles/');
  const selected = single ? tiles.filter(tile => path.includes('/tiles/' + tile.id + '/')) : tiles;
  const snapshotAt = single ? later : batch;
  const frames = [{ type: 'start', snapshotAt, tiles: selected.map(tile => ({ tileId: tile.id, plan: {} })) }];
  for (const { id: tileId } of selected) {
    const regions = tileId === 'regions';
    const names = regions ? ['Region', 'Orders'] : ['Month', 'Orders', 'Previous period', 'Change', 'Change (%)'];
    const rows = regions ? [['West', single ? 45 : 40], ['South', 32], ['North', 26], ['East', 22]]
      : [['2026-05-01', 0, null, null, null], ['2026-06-01', 20, 0, 20, null],
        ['2026-07-01', 32, 20, 12, 60], ['2026-08-01', 28, 32, -4, -12.5], ['2026-09-01', 40, 28, 12, 42.86]];
    if (mode !== 'denied') frames.push({ type: 'rows', tileId, columns: names.map(name => ({ name })), rows });
    if (mode === 'denied') frames.push({ type: 'error', tileId, code: 'report_access_revoked' });
    else if (mode === 'partial' && !regions) frames.push({ type: 'error', tileId, message: 'Interrupted' });
    else frames.push({ type: 'complete', tileId, rowCount: rows.length, snapshotAt, limitReached: mode === 'partial' });
  }
  frames.push({ type: 'end' });
  return route.fulfill({ body: frames.map(frame => JSON.stringify(frame)).join('\n'), contentType: 'application/x-ndjson' });
}

await offlineReport(handle, async page => {
  const summary = page.getByRole('status', { name: 'Dashboard snapshots' });
  const button = name => page.getByRole('button', { name, exact: true });
  const regions = page.locator('[data-tile-id=regions]');
  const monthly = page.locator('[data-tile-id=monthly]');
  const status = regions.locator('.tile-status');
  const refresh = button('Refresh dashboard');
  async function capture(name) {
    if (process.argv[2]) await writeFile(`${process.argv[2]}/${name}.png`, await page.screenshot({ fullPage: true }));
  }
  await expect(summary).toHaveText('Dashboard snapshot ' + start + ' 2 complete');
  await expect(regions).toHaveAccessibleDescription(/Complete.*Batch.*UTC/);
  await expect(monthly.locator('.tile-status')).toContainText('1 missing previous-period value · 1 zero baseline (% unavailable)');
  await expect(monthly.locator('.comparison-points circle')).toHaveCount(4);
  await expect(monthly.locator('.comparison-points circle title').first()).toContainText('Previous period: 0');
  await regions.press('Enter');
  await expect(page.locator('.expanded-chart-pane .viewer-status')).toContainText(start);
  const finishTile = hold('/executions/stream');
  await button('Refresh tile').click();
  await expect(status).toContainText('Previous batch · ' + start);
  await expect(summary).toContainText('1 refreshing');
  await expect(regions.locator('.bar-number').first()).toHaveText('40');
  finishTile();
  await expect(status).toContainText('Individual · ' + individual);
  await expect(regions.locator('.bar-number').first()).toHaveText('45');
  await expect(summary).toContainText('Mixed snapshots Batch ' + start + ' Latest ' + individual);
  await expect(monthly.locator('.tile-status')).toContainText('Batch · ' + start);
  for (const width of [1440, 390]) {
    await page.setViewportSize({ width, height: width === 390 ? 844 : 900 });
    await expect(regions.locator('.bar-chart')).toBeVisible();
    await expect(monthly.locator('.line-chart')).toBeVisible();
    assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth
      && [...document.querySelectorAll('.tile-footer, .tile-status, .snapshot-summary')].every(
        node => node.scrollWidth <= node.clientWidth && node.scrollHeight <= node.clientHeight)), true);
    await capture('mixed-' + width);
  }
  assert.deepEqual(reads, ['/orders/context', '/orders/executions/stream', '/orders/context',
    '/orders/tiles/regions/executions/stream'].map(path => api + path));

  mode = 'unavailable';
  const finishContext = hold('/context');
  await refresh.click();
  await expect(summary).toContainText('Refreshing Showing previous results');
  await expect(status).toContainText('Previous tile · ' + individual);
  finishContext();
  await expect(summary).toContainText('Showing stale results');
  await expect(status).toContainText('Refresh failed · stale preview');
  await expect(regions.locator('.bar-number').first()).toHaveText('45');
  await capture('failed-390');
  async function checkRetained(reason, width) {
    await page.setViewportSize({ width, height: width === 390 ? 844 : 900 });
    await regions.press('Enter');
    await expect(page.locator('.expanded-chart-pane .viewer-status')).toContainText('Refresh ' + reason + ' · stale preview');
    await capture(reason + '-expanded-' + width);
    await button('Close expanded tile').click();
  }
  await checkRetained('failed', 390);

  mode = 'success';
  const finishBatch = hold('/executions/stream');
  await button('Retry').click();
  await expect(button('Stop dashboard queries')).toBeVisible();
  await expect(summary).toContainText('Showing previous results');
  await expect(status).toContainText('Previous tile · ' + individual);
  await expect.poll(() => pending).toBeNull();
  await capture('refreshing-390');
  await button('Stop dashboard queries').click();
  await expect(summary).toContainText('Stopped Showing stale results');
  finishBatch();
  await expect(regions.locator('.bar-number').first()).toHaveText('45');
  const beforeExpand = reads.slice();
  await regions.press('Enter');
  const expanded = page.locator('.expanded-chart-pane');
  await expect(expanded.locator('.viewer-status')).toContainText('Stopped · stale preview');
  await expect(expanded.locator('.viewer-status')).toContainText(individual);
  await expect(expanded.locator('.bar-number').first()).toHaveText('45');
  await expect(expanded.getByRole('button', { name: /CSV|Download|SQL/ })).toHaveCount(0);
  await capture('stopped-expanded-390');
  await button('Close expanded tile').click();
  assert.deepEqual(reads, beforeExpand);

  // A later context failure still displays that same completed tile.
  mode = 'unavailable';
  await refresh.click();
  await expect(status).toContainText('Refresh failed · stale preview');
  await expect(regions.locator('.bar-number').first()).toHaveText('45');
  const afterContext = reads.slice();
  await checkRetained('failed', 1440);
  assert.deepEqual(reads, afterContext);

  catalog.connectionRevision++;
  mode = 'partial';
  const finishChanged = hold('/executions/stream');
  await refresh.click();
  await expect(button('Stop dashboard queries')).toBeVisible();
  await expect(regions.locator('.bar-number')).toHaveCount(0);
  await expect(summary).toHaveText('2 waiting');
  finishChanged();
  await expect(summary).toContainText('1 truncated 1 failed');
  await expect(monthly.locator('.tile-status')).toContainText('Failed · partial');

  mode = 'success';
  await refresh.click();
  await expect(summary).toHaveText('Dashboard snapshot ' + start + ' 2 complete');
  const finishCanceled = hold('/context');
  await refresh.click();
  await expect(summary).toContainText('Refreshing Showing previous results');
  await page.evaluate(() => {
    Object.defineProperty(document, 'hidden', { value: true, configurable: true });
    document.dispatchEvent(new Event('visibilitychange'));
    delete document.hidden;
    document.dispatchEvent(new Event('visibilitychange'));
  });
  finishCanceled();
  await expect(summary).toContainText('Refresh canceled Showing stale results');
  await expect(status).toContainText('stale preview');
  await checkRetained('canceled', 1440);
  mode = 'conflict';
  await refresh.click();
  await expect(summary).toHaveText('2 not run');
  await expect(regions.locator('.bar-number')).toHaveCount(0);
  await expect(monthly.locator('.line-chart')).toHaveCount(0);
  mode = 'success';
  await button('Retry').click();
  await expect(summary).toHaveText('Dashboard snapshot ' + start + ' 2 complete');
  mode = 'denied';
  await refresh.click();
  await expect(button('Refresh library')).toBeVisible();
  await expect(page.locator('.snapshot-summary')).toHaveText('');
  await expect(page.locator('.analytics-tile')).toHaveCount(0);
  assert.ok(!(await page.locator('body').textContent()).includes(start));
  console.log('Populated 1440/390 snapshots, prior values, single refresh, cancellation, scope change, partial recovery and revocation passed.');
});
