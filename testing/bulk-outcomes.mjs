// node testing/bulk-outcomes.mjs [existing private directory for screenshots]
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { chromium, expect } from '@playwright/test';

const root = 'src/schemii/', api = '/api/v1/schemii/workspaces/orders/console/bulk-jobs';
const head = readFileSync(root + 'schemii/web/index.html', 'utf8').split('<body>')[0];
const html = head.replaceAll(/<link rel="(?:preload|modulepreload)"[^>]*>/g, '') + '<body></body></html>';
const check = 'Check database outcome', archive = 'Archive unresolved job', remove = 'Delete job record';
const stop = 'Stop job', resume = 'Resume remaining batches';
const message = 'The database could not confirm this batch. Check again later or archive without resuming.';

async function verify(browser, width) {
  const page = await browser.newPage({ offline: true, viewport: { width, height: width === 390 ? 844 : 900 } });
  page.setDefaultTimeout(2000);
  const calls = [], errors = [];
  const jobs = ['West', 'North', 'East', 'South'].map((name, index) => ({
    id: 'job-' + index, name: name + ' orders', revision: index + 4, elapsedMs: 1250,
    status: 'reconciliation_required', completedBatches: 1, totalBatches: 2, canResume: false,
    errorMessage: 'Outcome unconfirmed. Check the database outcome before resuming. Nothing will be retried automatically.',
    batches: [{ sql: 'INSERT INTO orders VALUES (1)', status: 'committed' },
      { sql: 'INSERT INTO orders VALUES (2)', status: 'uncertain' }],
  }));
  const active = jobs[3];
  Object.assign(active, { status: 'running', errorMessage: null });
  active.batches[1].status = 'running';
  page.on('pageerror', error => errors.push(error.message));
  page.on('console', event => {
    if (event.type() === 'error' && !(event.text().includes('409') &&
        event.location().url.endsWith(api + '/job-0/reconcile'))) errors.push(event.text());
  });
  await page.route('**/*', route => {
    const request = route.request(), path = new URL(request.url()).pathname;
    if (path === '/') return route.fulfill({ contentType: 'text/html', body: html });
    if (path.startsWith('/assets/')) return route.fulfill({ path: root + path
      .replace('/assets/common/', 'common/web/assets/').replace(/^\/assets\//, 'schemii/web/assets/') });
    const job = jobs.find(j => path === api + '/' + j.id);
    if (request.method() === 'GET') {
      if (path === '/api/v1/schemii/console/settings') return route.fulfill({ json: { revision: 8 } });
      if (path === '/api/v1/schemii/workspaces/orders') return route.fulfill({ json: { revision: 12 } });
      if (path === api) return route.fulfill({ json: { jobs: jobs.map(({ batches, ...summary }) => summary) } });
      if (job) return route.fulfill({ json: job });
    }
    const action = path.split('/').at(-1);
    const target = jobs.find(j => path === api + '/' + j.id + '/' + action);
    if (request.method() !== 'POST' || !target || !['archive', 'reconcile', 'cancel', 'resume'].includes(action)) {
      errors.push(request.method() + ' ' + path);
      return route.abort();
    }
    calls.push([target.id, action, request.postDataJSON()]);
    if (target === jobs[0] && action === 'reconcile') {
      return route.fulfill({ status: 409, json: { error: { code: 'bulk_outcome_unconfirmed', message } } });
    }
    target.revision++;
    if (action === 'cancel') {
      target.canResume = target.status === 'queued';
      target.status = target.canResume ? 'paused' : 'cancelling';
    } else if (action === 'resume') {
      Object.assign(target, { status: 'queued', canResume: false, errorMessage: null });
      target.batches[1].status = 'pending';
    } else if (action === 'archive') {
      target.status = 'archived';
      target.errorMessage = 'Outcome unresolved. This archived job cannot be resumed.';
    } else {
      const committed = target === jobs[2];
      target.errorMessage = null;
      target.status = committed ? 'completed' : 'paused';
      target.canResume = !committed;
      target.completedBatches = committed ? 2 : 1;
      target.batches[1].status = committed ? 'committed' : 'pending';
    }
    return route.fulfill({ json: target });
  });

  const dialog = page.locator('.bulk-jobs-dialog'), confirmation = page.locator('.ui-confirmation');
  const button = (label, parent = dialog) => parent.getByRole('button', { name: label, exact: true });
  const actions = dialog.locator('.bulk-jobs-body > .query-plan-actions button');
  async function capture(name, modal = dialog) {
    await expect(modal).toBeVisible();
    if (process.argv[2]) await page.screenshot({ path: process.argv[2] + '/' + width + '-' + name + '.png', animations: 'disabled' });
    assert(await modal.evaluate(el => el.scrollWidth <= el.clientWidth));
  }
  async function state(progress, batch, labels) {
    await expect(dialog.getByRole('status')).toContainText(progress);
    await expect(dialog.getByText('Batch 1 · committed', { exact: true })).toBeVisible();
    await expect(dialog.getByText('Batch 2 · ' + batch, { exact: true })).toBeVisible();
    if (labels.length) await expect(actions).toHaveText(labels);
    else await expect(actions).toHaveCount(0);
    await expect(dialog.getByRole('button', { name: /I verified/i })).toHaveCount(0);
  }
  await page.goto('https://bulk.invalid/');
  await page.evaluate(async () => {
    const { openBulkJobs } = await import('/assets/bulk-jobs.js');
    openBulkJobs({ workspace: { id: 'orders', database: 'analytics', namespace: 'public' } });
  });
  await dialog.getByText('New bulk job', { exact: true }).click();
  await state('Needs verification · 1 / 2', 'uncertain', [check, archive]);
  const saved = dialog.getByLabel('Saved bulk jobs');
  for (const job of jobs.slice(1, 3)) {
    await saved.selectOption(job.id);
    await state('Needs verification · 1 / 2', 'uncertain', [check, archive]);
    await button(check).click();
    if (job === jobs[1]) await state('paused · 1 / 2', 'pending', [resume, remove]);
    else await state('completed · 2 / 2', 'committed', [remove]);
    await capture(job.status);
  }
  await saved.selectOption(jobs[0].id);
  await state('Needs verification · 1 / 2', 'uncertain', [check, archive]);
  await button(check).click();
  await expect(dialog.getByRole('alert')).toHaveText(message);
  await state('Needs verification · 1 / 2', 'uncertain', [check, archive]);
  await capture('unconfirmed');
  await saved.selectOption(jobs[2].id);
  await state('completed · 2 / 2', 'committed', [remove]);
  assert.equal(await dialog.getByText(message, { exact: true }).count(), 0, 'Unconfirmed outcome followed a different job');
  await saved.selectOption(jobs[0].id);
  await state('Needs verification · 1 / 2', 'uncertain', [check, archive]);
  await button(archive).click();
  await expect(confirmation).toContainText('can never be resumed or checked again');
  await expect(button('Cancel', confirmation)).toBeFocused();
  await capture('archive', confirmation);
  await page.keyboard.press('Escape');
  await expect(confirmation).toHaveCount(0);
  await expect(button(archive)).toBeEnabled();
  assert.equal(calls.length, 3);
  await button(archive).click();
  await button(archive, confirmation).click();
  await state('archived · 1 / 2', 'uncertain', [remove]);
  await expect(dialog).toContainText('Outcome unresolved');
  await capture('archived');
  await button(remove).click();
  await expect(confirmation).toContainText('unresolved receipt remains on file');
  await button('Cancel', confirmation).click();
  await saved.selectOption(active.id);
  await state('running · 1 / 2', 'running', [stop]);
  await button(stop).click();
  await state('cancelling · 1 / 2', 'running', []);
  await expect(dialog).toContainText('Stop requested. Waiting for the current batch to finish or roll back.');
  await capture('stopping');
  active.revision++;
  active.status = 'paused';
  active.canResume = true;
  active.batches[1].status = 'failed';
  active.errorMessage = 'Cancelled; the current transaction was rolled back. Previously committed batches remain committed.';
  await button('Refresh jobs').click();
  await state('paused · 1 / 2', 'failed', [resume, remove]);
  await expect(dialog).not.toContainText('Stop requested');
  await capture('stopped');
  await button(resume).click();
  await expect(confirmation).toContainText('1 committed batch will be skipped');
  await expect(button('Cancel', confirmation)).toBeFocused();
  await capture('resume', confirmation);
  await button('Cancel', confirmation).click();
  await expect(button(resume)).toBeEnabled();
  assert.equal(calls.length, 5);
  await button(resume).click();
  await button(resume, confirmation).click();
  await state('queued · 1 / 2', 'pending', [stop]);
  await capture('queued');
  await button(stop).click();
  await state('paused · 1 / 2', 'pending', [resume, remove]);
  await button('Close').click();
  await expect(dialog).toHaveCount(0);
  assert.deepEqual(errors, []);
  const submissionKey = calls[5][2].submissionKey;
  assert.match(submissionKey, /^\d{13}_[a-f0-9]{32}$/);
  assert.deepEqual(calls, [
    ['job-1', 'reconcile', { expectedRevision: 5 }], ['job-2', 'reconcile', { expectedRevision: 6 }],
    ['job-0', 'reconcile', { expectedRevision: 4 }], ['job-0', 'archive', { expectedRevision: 4 }],
    ['job-3', 'cancel', { expectedRevision: 7 }],
    ['job-3', 'resume', { expectedRevision: 9, expectedSettingsRevision: 8, expectedWorkspaceRevision: 12, submissionKey }],
    ['job-3', 'cancel', { expectedRevision: 10 }],
  ]);
  console.log(width, 'verified uncertain outcomes, stop and explicit resume without replay');
}

const browser = await chromium.launch();
try {
  await Promise.all([1440, 390].map(width => verify(browser, width)));
} finally {
  await browser.close();
}
