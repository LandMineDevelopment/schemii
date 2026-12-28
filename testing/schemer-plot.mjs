// Offline component regression. Run with node testing/schemer-plot.mjs after installing Chromium.
import assert from 'node:assert/strict';
import { chromium } from '@playwright/test';

const mounts = {
  '/assets/common/': 'src/schemii/common/web/assets/',
  '/schemoo-assets/': 'src/schemii/schemoo/web/',
  '/schemer-assets/': 'src/schemii/schemer/web/',
};
const browser = await chromium.launch();
try {
  const page = await browser.newPage({ offline: true, viewport: { width: 390, height: 844 } });
  page.setDefaultTimeout(2500);
  await page.route('**/*', route => {
    const path = new URL(route.request().url()).pathname;
    if (path === '/') return route.fulfill({ contentType: 'text/html', body: `<!doctype html>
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
} finally {
  await browser.close();
}
