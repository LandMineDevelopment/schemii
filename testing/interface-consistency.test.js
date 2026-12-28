// Local component tests. Use the real templates, styles and shared controls
// without starting a server or running the application boot scripts.
import { after, before, test } from 'node:test';
import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import { fileURLToPath } from 'node:url';
import { chromium, expect } from '@playwright/test';
import { previewGraphStatus } from '#model/preview-state.js';

const mobile = { width: 390, height: 844 };
const desktop = { width: 1440, height: 900 };
const asset = path => fileURLToPath(new URL('../src/schemii/' + path, import.meta.url));
let browser;
before(async () => { browser = await chromium.launch(); });
after(async () => { await browser?.close(); });

async function mount(t, product, viewport) {
  const template = await readFile(asset(product + '/web/index.html'), 'utf8');
  const body = template.replace(/<script type="module".*?<\/script>|<link rel="(?:module)?preload".*?>/g, '');
  const page = await browser.newPage({ viewport });
  page.setDefaultTimeout(2000);
  const errors = [];
  page.on('pageerror', error => errors.push(error.message));
  t.after(async () => {
    await page.close();
    assert.deepEqual(errors, []);
  });
  await page.route('**/*', route => {
    const path = new URL(route.request().url()).pathname;
    if (path === '/') return route.fulfill({ body, contentType: 'text/html' });
    const match = path.match(/^\/(assets\/common|assets|schemoo-assets)\/([\w.-]+)$/);
    if (!match) return route.abort();
    const dirs = { 'assets/common': 'common/web/assets/', assets: 'schemii/web/assets/', 'schemoo-assets': 'schemoo/web/' };
    return route.fulfill({ path: asset(dirs[match[1]] + match[2]) });
  });
  await page.goto('https://components.invalid/');
  await page.evaluate(async () => {
    const { initializeUi } = await import('/assets/common/ui.js');
    initializeUi();
  });
  return page;
}

test('graph labels use singular nouns only for one and retain status precedence', () => {
  const one = { objects: 1, ready: true };
  assert.equal(previewGraphStatus(one), '1 object · cycle-free model');
  assert.equal(previewGraphStatus({ ...one, objects: 2 }), '2 objects · cycle-free model');
  assert.match(previewGraphStatus({ ...one, cycles: 1 }), /^1 connection belongs/);
  assert.equal(previewGraphStatus({ issues: 1, cycles: 2 }), '1 source change needs review');
  assert.equal(previewGraphStatus({ ...one, notice: 'New source' }), 'New source');
});

test('the focused review control stays inside the tool rail when it becomes scrollable', async t => {
  const page = await mount(t, 'schemii', desktop);
  const review = page.locator('#review-migration-button');
  await page.evaluate(async () => {
    const { bindToolScrolling } = await import('/assets/workspace-toolbar.js');
    const byId = id => document.getElementById(id);
    bindToolScrolling(byId('tool-rail'), byId('previous-tools'), byId('next-tools'));
    byId('review-migration-button').disabled = false;
    byId('review-migration-button').focus();
    byId('confirm-dialog').showModal();
  });
  await page.keyboard.press('Escape');
  await expect(review).toBeFocused();
  await page.setViewportSize(mobile);
  await expect.poll(() => review.evaluate(button => {
    const tool = button.getBoundingClientRect();
    const rail = button.closest('#tool-rail').getBoundingClientRect();
    return tool.left >= rail.left && tool.right <= rail.right && tool.right <= innerWidth;
  })).toBe(true);
  await expect(review).toBeFocused();
});

test('the Quick start guide tooltip leaves Add table visible on a narrow screen', async t => {
  const page = await mount(t, 'schemoo', mobile);
  await page.locator('#quick-start-button').hover();
  const tooltip = page.getByRole('tooltip');
  await expect(tooltip).toHaveText('Quick start guide');
  const box = await tooltip.boundingBox();
  const table = await page.locator('#add-table').boundingBox();
  assert.ok(box.y >= 0 && box.y + box.height <= table.y);
});

function luminance(rgb) {
  const [r, g, b] = rgb.match(/\d+/g).map(component => {
    const s = Number(component) / 255;
    return s <= 0.04045 ? s / 12.92 : ((s + 0.055) / 1.055) ** 2.4;
  });
  return 0.2126 * r + 0.7152 * g + 0.0722 * b;
}

for (const viewport of [mobile, desktop]) {
  test('error disclosures and long confirmations remain readable at ' + viewport.width, async t => {
    const page = await mount(t, 'schemii', viewport);
    const [text, background] = await page.evaluate(async () => {
      const { errorPanel } = await import('/assets/common/dom.js');
      const { ApiError } = await import('/assets/common/http.js');
      const panel = errorPanel(new ApiError('Network failure'));
      document.querySelector('.app-shell').replaceWith(panel);
      return [getComputedStyle(panel.querySelector('summary')).color, getComputedStyle(panel).backgroundColor];
    });
    assert.ok((luminance(text) + 0.05) / (luminance(background) + 0.05) >= 4.5);
    await page.getByText('Error details', { exact: true }).click();
    await expect(page.getByText('request_failed')).toBeVisible();
    for (const migration of [false, true]) {
      const sizes = await page.evaluate(migration => {
        if (migration) document.querySelector('.migration-dialog').showModal();
        const message = document.querySelector('#confirm-message');
        message.textContent = 'Review your changes. '.repeat(300);
        document.querySelector('#confirm-dialog').showModal();
        const px = node => parseFloat(getComputedStyle(node).fontSize);
        return [px(message), px(document.querySelector('#confirm-action')), px(document.body)];
      }, migration);
      assert.ok(sizes[0] >= Math.max(sizes[1], sizes[2]));
      await expect(page.locator('#confirm-action')).toBeInViewport({ ratio: 1 });
      await page.keyboard.press('Escape');
      await expect(page.locator('#confirm-dialog')).toBeHidden();
    }
  });
}

test('registration keeps the primary action and explicit consent for both SQLite modes', async t => {
  const page = await mount(t, 'schemii', desktop);
  const background = locator => locator.evaluate(button => getComputedStyle(button).backgroundColor);
  let primary;
  for (const kind of ['working-copies', 'snapshots']) {
    await page.evaluate(async kind => {
      const { sqlitePage } = await import('/assets/common/admin-sqlite.js');
      const { confirmAction } = await import('/assets/common/confirmation.js');
      document.body.replaceChildren();
      const dataset = kind === 'working-copies' ? { writableId: 'notes-0000' } : { snapshotId: 'archive-01', generation: 1 };
      sqlitePage({ body: document.body, page() {}, saveSQLite: confirmAction }, kind, {
        profiles: new Map(), approved: [{ ...dataset, label: 'Notes' }], warnings: [],
      });
    }, kind);
    await page.locator('select').selectOption('0');
    await page.mouse.move(1400, 800);
    const open = page.getByRole('button', { name: /^Register / });
    primary = await background(open);
    await open.click();
    const dialog = page.getByRole('dialog');
    await expect(dialog).toContainText(kind === 'working-copies' ? 'share the same data and edits' : 'read-only profile');
    assert.equal(await background(dialog.getByText('Register', { exact: true })), primary);
    await page.keyboard.press('Escape');
    await expect(dialog).toBeHidden();
    await expect(open).toBeFocused();
  }
  await page.evaluate(async () => {
    const { confirmAction } = await import('/assets/common/confirmation.js');
    void confirmAction({ title: 'Delete profile?', message: 'This removes a profile.' });
  });
  assert.notEqual(await background(page.getByRole('button', { name: 'Delete' })), primary);
});
