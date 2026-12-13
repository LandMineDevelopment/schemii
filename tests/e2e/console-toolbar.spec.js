import { expect, test } from '@playwright/test';

async function expectModeBesideTitle(page) {
  const title = await page.locator('.sql-head h1').boundingBox();
  const mode = await page.locator('.sql-mode-label').boundingBox();
  expect(mode.x).toBeGreaterThan(title.x + title.width);
  expect(Math.abs(mode.y + mode.height / 2 - (title.y + title.height / 2))).toBeLessThan(2);
}

test('console actions use shared icons in the Copy and Delete header row', async ({ page }) => {
  await page.goto('/');
  await page.getByRole('button', { name: 'SQL', exact: true }).click();
  await expect(page.locator('#workspace-title')).toHaveText('No workspace open');
  await expect(page.locator('#sql-target')).toBeHidden();
  await expectModeBesideTitle(page);
  const header = page.locator('.sql-editor-panel .sql-pane-header');
  const actions = [
    ['Explain', 'explain'], ['Run & Analyze', 'analyze'],
    ['Open transactions', 'transactions'], ['COPY file', 'copy-file'],
    ['Copy current query', 'copy'], ['Clear current query', 'delete'],
  ];
  const boxes = [];
  for (const [name, icon] of actions) {
    const button = header.getByRole('button', { name, exact: true });
    await expect(button).toBeVisible();
    await expect(button).toHaveAttribute('data-ui-icon', icon);
    await expect(button.locator('svg')).toHaveCount(1);
    await expect(button).toHaveText('');
    boxes.push(await button.boundingBox());
  }
  expect(Math.max(...boxes.map(box => box.y)) - Math.min(...boxes.map(box => box.y))).toBeLessThan(2);
  const bounds = await header.boundingBox();
  expect(boxes[0].x).toBeGreaterThanOrEqual(bounds.x);
  expect(boxes.at(-1).x + boxes.at(-1).width).toBeLessThanOrEqual(bounds.x + bounds.width);
  await expect(page.locator('.sql-editor-panel > .query-plan-actions')).toHaveCount(0);
  await page.screenshot({ path: `artifacts/console-toolbar-${test.info().project.name}.png`, fullPage: true });
});

test('long local SQL targets keep the connection, workspace and schema visible', async ({ page, request, isMobile }) => {
  const api = '/api/v1/schemii/workspaces';
  const name = `Local inventory order design for December ${test.info().project.name} ${Date.now()}`;
  const created = await request.post(api, { data: { name } });
  expect(created.ok()).toBe(true);
  const workspace = await created.json();
  try {
    await page.goto(`/?workspace=${workspace.id}&layer=sql`);
    const target = page.locator('#sql-target');
    await expect(target).toBeVisible();
    await expect(target.locator('dd')).toHaveText(['Local design · no database', name, 'Desired schema']);
    for (const width of isMobile ? [390, 320] : [1280, 844]) {
      await page.setViewportSize({ width, height: 800 });
      await expectModeBesideTitle(page);
      const dimensions = await target.evaluate(list => ({
        overflow: list.scrollWidth - list.clientWidth,
        widths: [...list.querySelectorAll('dd')].map(value => value.clientWidth),
      }));
      expect(dimensions.overflow).toBe(0);
      for (const valueWidth of dimensions.widths) expect(valueWidth).toBeGreaterThanOrEqual(72);
    }
  } finally {
    const removed = await request.delete(`${api}/${workspace.id}?expectedRevision=${workspace.revision}`);
    expect(removed.status()).toBe(204);
  }
});

test('write controls stay in one slim row on desktop and mobile', async ({ page, request, isMobile }) => {
  const { workspaces } = await (await request.get('/api/v1/schemii/workspaces')).json();
  const workspace = workspaces.find(item => item.database === 'schemii_test' && item.namespace === 'bookstore');
  await page.goto(`/?workspace=${workspace.id}&layer=sql`);
  await expect(page.locator('#sql-target')).toBeVisible();
  await expect(page.locator('#sql-target-database')).toHaveText(workspace.database);
  await expect(page.locator('#sql-target-namespace')).toHaveText(workspace.namespace);
  await expect(page.locator('.sql-mode-label')).toHaveCSS('color', 'rgb(131, 186, 255)');
  await page.getByRole('button', { name: 'Write', exact: true }).click();
  await expect(page.locator('.sql-mode-label')).toHaveCSS('color', 'rgb(255, 157, 99)');
  await expect(page.locator('#write-mode-tool')).toHaveCSS('color', 'rgb(255, 157, 99)');
  await expectModeBesideTitle(page);
  const bar = page.locator('#sql-transaction-bar');
  await expect(bar).toBeVisible();
  const bounds = await bar.boundingBox();
  expect(bounds.height).toBeLessThanOrEqual(40);
  for (const name of ['Begin', 'Roll back', 'Commit']) {
    const button = bar.getByRole('button', { name, exact: true });
    await expect(button.locator('svg')).toHaveCount(1);
    const box = await button.boundingBox();
    expect(box.y).toBeGreaterThanOrEqual(bounds.y);
    expect(box.y + box.height).toBeLessThanOrEqual(bounds.y + bounds.height);
    expect(box.x + box.width).toBeLessThanOrEqual(bounds.x + bounds.width);
  }
  await expect(bar.getByLabel('Auto-commit timing')).toBeDisabled();
  await bar.getByLabel('Auto-commit', { exact: true }).check();
  if (isMobile) {
    await page.setViewportSize({ width: 320, height: 640 });
    const status = bar.locator('#sql-transaction-status');
    await expect(status).toHaveAttribute('data-compact', 'Idle');
    await expect(status).toBeVisible();
    expect(await status.evaluate(node => node.scrollWidth <= node.clientWidth)).toBe(true);
    const timing = bar.getByLabel('Auto-commit timing');
    expect(await timing.evaluate(select => {
      const rendered = select.offsetWidth;
      const probe = select.cloneNode(true);
      probe.style.cssText = 'position:absolute; width:max-content';
      select.after(probe);
      const intrinsic = probe.offsetWidth;
      probe.remove();
      return rendered >= intrinsic;
    })).toBe(true);
  }
  await bar.getByLabel('Auto-commit timing').selectOption('whole_run');
  await expect(page.locator('#sql-transaction-status')).toContainText('after the whole run');
  expect(await bar.evaluate(node => node.scrollWidth <= node.clientWidth)).toBe(true);
  await page.screenshot({ path: `artifacts/console-slim-bar-${test.info().project.name}.png`, fullPage: true });
});
