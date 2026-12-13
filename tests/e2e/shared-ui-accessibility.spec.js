import { expect, test } from '@playwright/test';

test('shared sign-in palette keeps the brand, keyboard focus and primary action in sync', async ({ page }) => {
  await page.route('**/api/v1/auth/status', route => route.fulfill({
    json: { enabled: true, authenticated: false, setup_required: false },
  }));
  const [mark, diagram] = await Promise.all([
    page.waitForResponse('**/assets/favicon.svg'),
    page.waitForResponse('**/assets/common/accounts-schema.svg'),
    page.goto('/login'),
  ]);
  for (const asset of [mark, diagram]) {
    expect(asset.ok()).toBe(true);
    expect(await asset.text()).toContain('#f4b942');
  }
  await expect(page.locator('.ui-brand-mark')).toBeVisible();
  await expect(page.locator('body')).toHaveCSS('background-color', 'rgb(11, 14, 19)');
  await expect(page.locator('.accounts-shell')).toHaveCSS('background-color', 'rgb(17, 21, 28)');

  const submit = page.getByRole('button', { name: 'Sign in' });
  const amber = 'rgb(244, 185, 66)';
  await expect(submit).toHaveCSS('background-color', amber);
  await expect(submit).toHaveCSS('color', 'rgb(33, 23, 3)');
  await page.getByLabel('Password').press('Tab');
  await expect(submit).toBeFocused();
  await expect(submit).toHaveCSS('outline-color', amber);
  await expect(submit).toHaveCSS('outline-style', 'solid');
  await expect(submit).toHaveCSS('outline-width', '2px');
  await submit.evaluate(button => { button.disabled = true; });
  await expect(submit).toHaveCSS('background-color', 'rgb(26, 32, 41)');
});

test('workspace layer switch keeps equal, unclipped targets and a visible selection', async ({ page }) => {
  await page.goto('/');
  const layers = page.getByRole('navigation', { name: 'Workspace layer' });
  const buttons = layers.getByRole('button');
  await expect(buttons).toHaveText(['Tables', 'Views', 'SQL']);
  await expect(layers.locator('svg')).toHaveCount(3);
  for (const width of [1280, 791, 390, 320]) {
    await page.setViewportSize({ width, height: 660 });
    const sizes = await buttons.evaluateAll(items => items.map(item => {
      const { top, width, height } = item.getBoundingClientRect();
      return { top, width, height, clipped: item.scrollWidth > item.clientWidth };
    }));
    for (const size of sizes) {
      expect(size.top).toBe(sizes[0].top);
      expect(Math.abs(size.width - sizes[0].width)).toBeLessThan(1);
      expect(size.height).toBeGreaterThanOrEqual(width <= 390 ? 40 : 34);
      expect(size.clipped).toBe(false);
    }
    await expect(layers).toBeInViewport({ ratio: 1 });
  }
  const views = layers.getByRole('button', { name: 'Views' });
  await views.press('Enter');
  await expect(views).toBeFocused();
  await expect(views).toHaveCSS('outline-style', 'solid');
  await expect(layers.getByRole('button', { pressed: true })).toHaveText('Views');
  await expect(views).not.toHaveCSS('background-color', 'rgba(0, 0, 0, 0)');
});

test('workspace actions align icons and keep each command reachable at phone width', async ({ page }) => {
  await page.setViewportSize({ width: 320, height: 640 });
  await page.goto('/');
  const trigger = page.locator('summary[aria-label="Workspace actions"]');
  await trigger.click();
  const menu = page.locator('#workspace-file-actions');
  await expect(menu).toBeInViewport({ ratio: 1 });
  await expect(menu.getByRole('button')).toHaveCount(5);
  const icons = menu.locator('button > svg');
  await expect(icons).toHaveCount(5);
  const offsets = await icons.evaluateAll(nodes => nodes.map(node => node.getBoundingClientRect().left));
  expect(Math.max(...offsets) - Math.min(...offsets)).toBeLessThan(1);
  await page.keyboard.press('Escape');
  await expect(trigger).toBeFocused();
  await page.setViewportSize({ width: 1280, height: 760 });
  await expect(page.locator('.top-actions > #save-layout-button')).toBeVisible();
  await expect(menu.locator('button')).toHaveCount(2);
});

test('icon-only controls remain legible before JavaScript hydration', async ({ browser }, testInfo) => {
  test.skip(testInfo.project.name !== 'desktop-chromium', 'One script-free context covers desktop and narrow layouts.');
  const baseURL = testInfo.project.use.baseURL;
  const context = await browser.newContext({
    baseURL,
    extraHTTPHeaders: { Origin: new URL(baseURL).origin },
    ignoreHTTPSErrors: true,
    javaScriptEnabled: false,
    storageState: testInfo.project.use.storageState,
    viewport: { width: 1280, height: 800 },
  });
  try {
    const page = await context.newPage();
    await page.goto('/');
    const createTable = page.getByRole('button', { name: 'Create table', exact: true });
    await expect(createTable).toBeVisible();
    const fallback = await createTable.evaluate(element => {
      const style = getComputedStyle(element, '::before');
      const bounds = element.getBoundingClientRect();
      const rail = document.querySelector('#tool-rail').getBoundingClientRect();
      return {
        content: style.content,
        display: style.display,
        label: element.getAttribute('aria-label'),
        buttonWidth: bounds.width,
        buttonRight: bounds.right,
        railWidth: rail.width,
        railRight: rail.right,
        hydrated: element.classList.contains('ui-icon-hydrated'),
      };
    });
    expect(fallback.content).toContain('Create table');
    expect(fallback.display).not.toBe('none');
    expect(fallback.label).toBe('Create table');
    expect(fallback.hydrated).toBe(false);
    expect(fallback.buttonWidth).toBeLessThanOrEqual(fallback.railWidth);
    expect(fallback.buttonRight).toBeLessThanOrEqual(fallback.railRight + 1);

    for (const width of [390, 320]) {
      await page.setViewportSize({ width, height: 640 });
      await expect(page.locator('#inspector')).toBeHidden();
      await expect(page.locator('#workspace-title')).toBeVisible();
      const identity = await page.locator('#workspace-identity').boundingBox();
      const actions = await page.locator('.top-actions').boundingBox();
      const layers = await page.locator('.layer-switch').boundingBox();
      expect(actions.x).toBeGreaterThanOrEqual(identity.x + identity.width);
      expect(actions.y).toBeGreaterThanOrEqual(0);
      expect(actions.y + actions.height).toBeLessThanOrEqual(layers.y);
      expect(await page.locator('.top-actions, #tool-rail').evaluateAll(rails => rails.every(rail =>
        [...rail.querySelectorAll('[data-ui-icon]')].every(button => button.offsetHeight <= 44)
      ))).toBe(true);
    }
  } finally {
    await context.close();
  }
});

test('catalog canvas pans from host focus and dialogs restore their invokers', async ({ page }) => {
  await page.goto('/');
  const catalogCanvas = page.locator('#canvas');
  const catalogStage = page.locator('#canvas-stage');
  const catalogBefore = await catalogStage.evaluate(element => element.style.transform);
  await catalogCanvas.focus();
  await page.keyboard.press('ArrowRight');
  await expect.poll(() => catalogStage.evaluate(element => element.style.transform)).not.toBe(catalogBefore);

  await page.goto('/');
  const connectionsTrigger = page.locator('#connections-button');
  const connections = page.locator('#connections-dialog');
  await connectionsTrigger.click();
  await expect(connections).toBeVisible();
  const addConnection = page.locator('#add-connection-button');
  const editor = page.locator('#connection-editor-dialog');
  await addConnection.click();
  await expect(editor).toBeVisible();
  await editor.locator('[data-close-dialog]').first().click();
  await expect(editor).toBeHidden();
  await expect(addConnection).toBeFocused();

  await addConnection.click();
  await expect(editor).toBeVisible();
  await page.keyboard.press('Escape');
  await expect(editor).toBeHidden();
  await expect(addConnection).toBeFocused();
  await connections.locator('[data-close-dialog]').first().click();
  await expect(connections).toBeHidden();
  await expect(connectionsTrigger).toBeFocused();
});

test('map selection exposes installed source and restores keyboard focus', async ({ page }) => {
  await page.goto('/db-map');
  const first = page.locator('#flow-list .step-button').first();
  await expect(first).toHaveAttribute('aria-expanded', 'true');
  const source = page.locator('.definition-actions button').first();
  await source.focus();
  await page.keyboard.press('Enter');
  await expect(page.locator('#source-inspector .source-definition')).toBeVisible();
  await page.keyboard.press('Escape');
  await expect(source).toBeFocused();
  await page.keyboard.press('Escape');
  await expect(first).toBeFocused();
  await expect(first).toHaveAttribute('aria-expanded', 'false');
});
