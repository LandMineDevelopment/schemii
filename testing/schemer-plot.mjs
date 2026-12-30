// Offline component regression. Run with node testing/schemer-plot.mjs after installing Chromium.
import assert from 'node:assert/strict';
import { chromium, expect } from '@playwright/test';

const mounts = {
  '/assets/common/': 'src/schemii/common/web/assets/',
  '/schemoo-assets/': 'src/schemii/schemoo/web/',
  '/schemer-assets/': 'src/schemii/schemer/web/',
};
const browser = await chromium.launch();
try {
  const page = await browser.newPage({ offline: true, viewport: { width: 390, height: 844 } });
  const errors = [];
  page.on('pageerror', error => errors.push(error));
  page.setDefaultTimeout(2500);
  await page.route('**/*', route => {
    const path = new URL(route.request().url()).pathname;
    if (path === '/') return route.fulfill({ contentType: 'text/html', body: `<!doctype html><meta charset="utf-8">
      <script type="importmap">{"imports":{"#common/":"/assets/common/","#model/":"/schemoo-assets/"}}</script>
      <link rel="stylesheet" href="/assets/common/ui.css"><link rel="stylesheet" href="/schemer-assets/studio.css">
      <main id="dashboard-main"><div class="tile-grid"></div></main>` });
    for (const [prefix, root] of Object.entries(mounts)) {
      if (path.startsWith(prefix)) return route.fulfill({ path: root + path.slice(prefix.length) });
    }
    return route.abort();
  });
  await page.goto('https://schemer.invalid/');
  await page.evaluate(async () => {
    const { createTileGrid } = await import('/schemer-assets/tile-grid.js');
    const { openExpanded } = await import('/schemer-assets/result-viewer.js');
    const date = { table: 'orders', column: 'ordered_at' };
    const tile = {
      id: 'monthly', title: 'Monthly', kind: 'line', dimensions: [date],
      measures: [{ table: 'orders', column: 'id', aggregate: 'count' }],
      timeAnalysis: { ...date, granularity: 'month', comparison: 'previous_period', runningTotal: true },
    };
    const columns = ['ordered_at', 'count(orders.id)', 'count(orders.id) · Previous period'].map(name => ({ name }));
    const rows = Array.from({ length: 12 }, (_, i) => [
      new Date(Date.UTC(2025, i === 11 ? 17 : 5 + i, 1)).toISOString().slice(0, 10),
      i === 11 ? 4 : i === 10 ? 15 : 49, !i || i === 11 ? null : 49,
    ]);
    const cache = { snapshot: () => ({ rows, columns, complete: true }), subscribe: () => () => {}, loadMore() {} };
    const grid = createTileGrid(document.querySelector('.tile-grid'), { main: new Map([[tile.id, cache]]) }, {
      expand: () => openExpanded({ tile, cache, hideDrill() {} }),
    });
    grid.reconcile([tile], true);
  });

  async function checkPlot(selector) {
    const host = page.locator(selector);
    await host.locator('.line-axis span').last().waitFor();
    const bounds = await host.evaluate(body => {
      const plot = body.querySelector('.line-viewport');
      const labels = [...plot.querySelectorAll('.line-axis span')];
      const marks = [...plot.querySelectorAll('circle')];
      const clipped = [body, plot].some(node =>
        node.scrollWidth > node.clientWidth + 1 || node.scrollHeight > node.clientHeight + 1);
      return { clipped, count: marks.length, last: labels.at(-1).textContent };
    });
    assert.deepEqual(bounds, { clipped: false, count: 22, last: '2026-06-01' });
  }

  await checkPlot('.tile-body');
  await page.setViewportSize({ width: 1440, height: 900 });
  await checkPlot('.tile-body');
  await page.locator('.tile-header h2').click();
  await checkPlot('.expanded-chart-body');
  await page.setViewportSize({ width: 390, height: 844 });
  await checkPlot('.expanded-chart-body');
  console.log('Compact and expanded charts fit at 390 and 1440 px, including the final period.');
  await page.keyboard.press('Escape');
  await expect(page.locator('.expanded-dialog')).toHaveCount(0);
  for (const kind of ['bar', 'donut', 'line']) await checkRows(page, kind);
  assert.deepEqual(errors, []);
  console.log('All three charts reached cached row 2001, preserving order, grants, focus and query identity.');
} finally {
  await browser.close();
}

async function checkRows(page, kind) {
  const bar = kind === 'bar', donut = kind === 'donut', line = kind === 'line';
  await page.evaluate(async kind => {
    const { openExpanded } = await import('/schemer-assets/result-viewer.js');
    const { ResultCache } = await import('/schemer-assets/result-cache.js');
    const bar = kind === 'bar', donut = kind === 'donut', line = kind === 'line';
    const field = column => ({ table: 'o', column });
    const dimensions = line ? [field('day')] : bar ? [field('region'), field('channel')] : [field('region')];
    const measures = donut ? [] : (bar ? ['sales', 'units'] : ['sales']).map(name => ({ ...field(name), aggregate: 'sum' }));
    const tile = { kind, title: line ? 'Daily sales' : 'Sales by region', dimensions, measures };
    if (line) tile.timeAnalysis = { ...dimensions[0], granularity: 'day', comparison: 'previous_period', runningTotal: true };
    const outputLabels = line ? ['Day', 'Sales', 'Previous', 'Change', 'Change (%)', 'Running total']
      : bar ? ['Region', 'Channel', 'Sales', 'Units'] : ['Region', 'Sales'];
    const columns = outputLabels.map((_, index) => ({ name: 'output_' + index, dataType: index < dimensions.length ? 'text' : 'integer' }));
    const rows = Array.from({ length: 2001 }, (_, i) => {
      const region = i === 2000 ? null : 'Region ' + String(i + 1).padStart(4, '0');
      if (bar) return [region, i % 2 ? 'Online' : 'Store', 2 * i, i + 1];
      if (donut) return [region, i === 0 ? 1999 : i === 2000 ? 100000 : 1];
      return [new Date(Date.UTC(2020, 0, i + 1)).toISOString().slice(0, 10), 10, i ? 10 : null,
        i ? 0 : null, i ? 0 : null, (i + 1) * 10];
    });
    window.reads = 0;
    window.drills = [];
    const cache = new ResultCache({ start: async emit => {
      window.reads++;
      emit({ type: 'start', plan: { outputLabels, drillAvailable: true } });
      if (line) {
        emit({ type: 'rows', columns, rows: rows.slice(0, 8) });
        await new Promise(resolve => { window.finishStream = resolve; });
      }
      emit({ type: 'rows', columns, rows: line ? rows.slice(8) : rows });
      emit({ type: 'complete', limitReached: donut, reason: donut ? 'row_limit' : null });
    } });
    if (bar) cache.download = () => { window.reads++; };
    void cache.loadMore();
    openExpanded({ tile, cache, canDrill: !donut, canExport: bar, canViewSql: false, retryAt: () => 0, hideDrill() {},
      createDrillCache(selection) {
        window.drills.push(selection);
        return { subscribe: () => () => {}, snapshot: () => ({ rows: [], complete: true }) };
      } });
  }, kind);
  const body = page.locator('.expanded-chart-body');
  const button = name => page.getByRole('button', { name, exact: true });
  const toggle = button('View cached rows');
  const notice = body.locator('.chart-partial-notice');
  const key = value => page.keyboard.press(value);
  const capture = async name => {
    for (const [width, height] of [[1440, 900], [390, 844]]) {
      await page.setViewportSize({ width, height });
      if (name === 'rows') await expect(body.locator('td:focus')).toBeInViewport({ ratio: .95, timeout: 800 });
      assert.ok(await body.evaluate(node => node.scrollWidth <= node.clientWidth + 1));
      if (process.argv[2]) await page.screenshot({ path: `${process.argv[2]}/${name}-${width}.png` });
    }
  };
  if (bar) {
    await body.getByLabel('Group bars by').selectOption('1');
    await expect(body.locator('.bar-value-row')).toHaveCount(2000);
    await expect(notice).toContainText(/first 1,000 of 2,001.*fresh query/);
    await capture('bar');
  } else {
    await expect(page.locator('.viewer-footer button')).toHaveCount(0);
    if (line) await body.getByLabel('Displayed time measure').selectOption('running');
    else {
      await expect(body.locator('.donut-entry')).toHaveCount(2000);
      await expect(body.locator('.donut-entry').first()).toContainText('50.0%');
      await expect(body.locator('.donut-entry').nth(1)).toContainText('<0.1%');
      await expect(body.locator('.donut-total')).toHaveText('Preview');
      await expect(notice).toContainText(/first 2,000 of 2,001.*Server preview.*displayed groups/);
      await capture('donut');
    }
  }
  await button('Close expanded tile').focus();
  await key('Tab');
  if (await body.evaluate(node => node === document.activeElement)) await key('Tab');
  await expect(toggle).toBeFocused();
  await key('Enter');
  const table = body.locator('table');
  await expect(table.locator('tbody td').first()).toBeFocused();
  if (bar) {
    await key('Escape');
    await expect(toggle).toBeFocused();
    await key('Space');
  }
  if (line) {
    await key('Control+End');
    await page.evaluate(() => window.finishStream());
    await expect(table).toHaveAttribute('aria-rowcount', '2002');
    await expect(table.locator('tr[data-result-index="7"] td').last()).toBeFocused();
  }
  await key('Control+End');
  const last = table.locator('tr[data-result-index="2000"] td');
  await expect(last.last()).toBeFocused();
  await expect(last.last()).toBeInViewport();
  await expect(last.last()).toHaveText(line ? '20010' : bar ? '2001' : '100000');
  assert.ok(await table.locator('tr[data-result-index]').count() <= 100);
  if (donut) {
    await expect(body.locator('.drill-mark, .sort-column')).toHaveCount(0);
    await expect(notice).toContainText('Server preview limit');
  }
  if (line) await capture('rows');
  if (bar) await last.first().click();
  else await key('Enter');
  await expect(page.locator('.cell-dialog')).toHaveCount(1);
  await expect(page.getByLabel('Full cell value')).toHaveValue(bar ? 'NULL' : line ? '20010' : '100000');
  await key('Escape');
  if (!donut) {
    if (bar) await key('End');
    else for (let i = 0; i < 4; i++) await key('ArrowLeft');
    const measure = bar ? last.last() : last.nth(1);
    await expect(measure).toBeFocused();
    await expect(measure).toHaveAccessibleName(bar ? /Region NULL · Channel Store · Units 2001/ : /Day 2025-06-23 · Sales 10/);
    await key('Enter');
    await expect(measure).toHaveAttribute('aria-pressed', 'true');
    await button('Close details').press('Enter');
    await expect(measure).toBeFocused();
  }
  assert.deepEqual(await page.evaluate(() => window.drills), donut ? [] : [{ measureIndex: bar ? 1 : 0,
    dimensions: bar ? [{ table: 'o', column: 'region', value: null }, { table: 'o', column: 'channel', value: 'Store' }]
      : [{ table: 'o', column: 'day', value: '2025-06-23' }] }]);
  await button('Back to chart').press('Enter');
  await expect(toggle).toBeFocused();
  if (bar) await expect(body.getByLabel('Group bars by')).toHaveValue('1');
  if (line) {
    await expect(body.getByLabel('Displayed time measure')).toHaveValue('running');
    await expect(body.locator('circle')).toHaveCount(2000);
    await expect(notice).toContainText('first 2,000 of 2,001');
  }
  assert.equal(await page.evaluate(() => window.reads), 1);
  await key('Escape');
  await expect(page.locator('.expanded-dialog')).toHaveCount(0);
}
