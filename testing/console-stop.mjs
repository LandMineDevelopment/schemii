// node testing/console-stop.mjs [existing private directory for screenshots]
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { chromium, expect } from '@playwright/test';

const html = readFileSync('src/schemii/schemii/web/index.html', 'utf8')
  .replaceAll(/<script type="module"[^>]*><\/script>/g, '');
const controls = '/api/v1/common/query-controls', base = '/api/v1/schemii/workspaces/orders/console';
const run = base + '/executions', pages = run + '/run/results/';
const sql = "SELECT 'West' AS region; SELECT 'East' AS region;";
const columns = [{ name: 'region' }];
const results = ['first', 'second'].map(id => ({ id, command: 'SELECT 1', columns, rowCount: 1 }));

async function verify(browser, width) {
  const page = await browser.newPage({ offline: true, viewport: { width, height: width === 390 ? 844 : 900 } });
  page.setDefaultTimeout(2000);
  const errors = [], reservations = new Map(), requests = [], stops = [];
  let releasePage, confirm, holdSettings, releaseSettings;
  page.on('pageerror', e => errors.push(e.message));
  page.on('console', e => {
    if (e.type() === 'error' && !(e.text().includes('409') && e.location().url.endsWith(pages + 'second'))) errors.push(e.text());
  });
  await page.route('**/*', async route => {
    const request = route.request(), method = request.method(), path = new URL(request.url()).pathname;
    const ok = json => route.fulfill({ json });
    if (path === '/') return route.fulfill({ contentType: 'text/html', body: html });
    if (path.startsWith('/assets/')) return route.fulfill({ path: 'src/schemii/' + path
      .replace('/assets/common/', 'common/web/assets/').replace(/^\/assets\//, 'schemii/web/assets/') });
    if (path === controls && method === 'POST') {
      const id = 'ctl_' + String(reservations.size + 1).padStart(32, '0');
      reservations.set(id, request.postDataJSON());
      return ok({ id });
    }
    if (path.startsWith(controls + '/')) {
      stops.push([method, path]);
      if (method === 'DELETE') return ok({ state: 'requested' });
      await new Promise(resolve => { confirm = resolve; });
      return ok({ state: 'confirmed' });
    }
    if (path === run || path.startsWith(pages)) {
      const id = request.headers()['query-control'];
      requests.push([method, path, id]);
      if (path === run) return ok({ id: 'run', status: 'reserved' });
      if (path === pages + 'first') return ok({ columns, rows: [['West']] });
      await new Promise(resolve => { releasePage = resolve; });
      return route.fulfill({ status: 409, json: { error: { code: 'query_stopped', message: 'Delivery stopped.' } } });
    }
    if (method === 'GET') {
      if (path === run + '/run') return ok({ id: 'run', status: 'succeeded', results });
      if (path === '/api/v1/schemii/console/settings') {
        if (holdSettings) await new Promise(resolve => { releaseSettings = resolve; });
        return ok({ revision: 1 });
      }
      if (path === '/api/v1/common/query-executions/run/activity') return ok({ phase: 'fetching' });
      if (path === base + '/sessions') return ok({ sessions: [] });
      if ([base + '/history', base + '/saved-queries'].includes(path)) return ok({ queries: [] });
    }
    errors.push(method + ' ' + path);
    return route.abort();
  });
  await page.goto('https://console.invalid/');
  await page.evaluate(async () => {
    const { api } = await import('/assets/api.js');
    const { initializeUi } = await import('/assets/common/ui.js');
    const { mountWorkspaceConsole } = await import('/assets/workspace-console.js');
    const { bindWorkspaceFeedback } = await import('/assets/workspace-feedback.js');
    const { syncWorkspaceToolbar } = await import('/assets/workspace-toolbar.js');
    const signal = new AbortController().signal;
    const workspace = { id: 'orders', database: 'analytics', namespace: 'public', connectionId: 'reports', revision: 2 };
    initializeUi();
    syncWorkspaceToolbar(document.querySelector('#tool-rail'), 'sql');
    for (const p of document.querySelectorAll('[data-layer-panel]')) p.hidden = p.dataset.layerPanel !== 'sql';
    for (const b of document.querySelectorAll('[data-layer]')) {
      b.classList.toggle('active', b.dataset.layer === 'sql');
      b.setAttribute('aria-pressed', b.dataset.layer === 'sql');
    }
    document.querySelector('#workspace-title').textContent = 'Orders';
    document.querySelector('#runtime-status').textContent = 'Offline fixture';
    mountWorkspaceConsole({ api, signal, getWorkspace: () => workspace, connectionById: () => ({ name: 'Reports' }),
      ...bindWorkspaceFeedback({ signal }) }).renderSqlTarget();
  });
  const launch = page.locator('#run-all-sql-button'), stop = page.locator('#cancel-sql-button');
  const toast = page.locator('#toast'), body = page.locator('#sql-results'), tabs = page.locator('#sql-result-tabs [role="tab"]');
  const capture = name => process.argv[2] && page.screenshot({ path: process.argv[2] + '/' + width + '-' + name + '.png', animations: 'disabled' });
  await page.locator('#sql-draft').fill(sql);
  holdSettings = true;
  await launch.click();
  await expect.poll(() => !!releaseSettings).toBe(true);
  await stop.press('Enter');
  await expect(toast).toHaveText('Stop confirmed.');
  await expect(launch).toBeFocused({ timeout: 1500 });
  await expect(page.locator('#sql-draft')).toHaveValue(sql);
  assert.equal(reservations.size, 0);
  assert.equal(requests.length, 0);
  await capture('settings');
  holdSettings = false;
  releaseSettings();
  await launch.click();
  await expect.poll(() => !!releasePage).toBe(true);
  await expect(stop).toBeFocused();
  await expect(body).toContainText('West');
  await stop.press('Enter');
  await expect(toast).toHaveText('Stop requested. Waiting for confirmation.');
  await expect(stop).toHaveAttribute('aria-disabled', 'true');
  await expect(stop).toBeFocused();
  await capture('requested');
  await expect.poll(() => !!confirm).toBe(true);
  confirm();
  await expect(toast).toHaveText('Stop confirmed.');
  releasePage();
  await expect(launch).toBeFocused();
  await expect(body).toContainText('West');
  await capture('confirmed');
  await tabs.nth(1).click();
  await expect(body).toContainText('Stop released the results');
  await capture('released');
  await tabs.first().click();
  await expect(body).toContainText('West');
  await expect(page.locator('#sql-draft')).toHaveValue(sql);
  assert.deepEqual(errors, []);
  const ids = [...reservations.keys()];
  assert.deepEqual(requests, [['POST', run, ids[0]], ['GET', pages + 'first', ids[1]], ['GET', pages + 'second', ids[2]]]);
  assert.deepEqual([...reservations.values()], requests.map(([method, path]) => ({ path, method })));
  assert.deepEqual(stops, ['DELETE', 'GET'].map(method => [method, controls + '/' + ids[2]]));
  console.log(width, 'Stop confirmed for second page only, focused Run all, preserved draft and first result');
}

const browser = await chromium.launch();
try {
  await Promise.all([1440, 390].map(width => verify(browser, width)));
} finally {
  await browser.close();
}
