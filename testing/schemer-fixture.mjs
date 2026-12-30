// Load the checked-out Schemer documents directly in an offline Chromium page.
// Each test supplies only the API responses belonging to its own scenario.
import { chromium } from '@playwright/test';

export async function offlineReport(handle, run) {
  const mounts = {
    '/assets/common/': 'src/schemii/common/web/assets/',
    '/schemoo-assets/': 'src/schemii/schemoo/web/',
    '/schemer-assets/': 'src/schemii/schemer/web/',
  };
  const browser = await chromium.launch();
  try {
    const page = await browser.newPage({ offline: true, viewport: { width: 1440, height: 900 } });
    const errors = [];
    page.on('pageerror', error => errors.push(error));
    page.setDefaultTimeout(2500);
    await page.route('**/*', route => {
      const path = new URL(route.request().url()).pathname;
      for (const [prefix, root] of Object.entries(mounts)) {
        if (path.startsWith(prefix)) return route.fulfill({ path: root + path.slice(prefix.length) });
      }
      if (path === '/schemer') return route.fulfill({ path: 'src/schemii/schemer/web/index.html' });
      if (path === '/api/v1/common/query-controls') return route.fulfill({ json: { id: 'ctl_' + crypto.randomUUID().replaceAll('-', '') } });
      if (path.startsWith('/api/v1/common/query-controls/')) return route.fulfill({ json: { state: 'confirmed' } });
      if (path.startsWith('/api/')) return handle(route, path);
      return route.abort();
    });
    await page.goto('https://schemer.invalid/schemer');
    await run(page);
    if (errors.length) throw errors[0];
  } finally {
    await browser.close();
  }
}

export function savedModelImpact(dashboard, model) {
  const repin = path => ({ path, kind: 'repin', code: 'stale_revision', message: 'Review the new revision.' });
  const { id, name, revision, modelRevision, tiles } = dashboard;
  return { modelId: model.id, modelRevision: model.revision, targetRevision: model.revision,
    dashboardCoverage: 'complete', previewCoverage: 'unavailable', previews: [],
    dashboards: [{ id, name, revision, modelRevision, issues: [repin('/modelRevision')],
      tiles: tiles.map(({ id, title, measure }) => ({ id, title, issues: measure ? [repin('/measure/modelRevision')] : [] })) }] };
}
