// Offline component regressions. The browser receives only these local assets
// and in-memory responses. No launcher, user account or external host is used.
import { after, before, test } from 'node:test';
import assert from 'node:assert/strict';
import { chromium, expect } from '@playwright/test';
import { fileURLToPath } from 'node:url';
import { checkSavedSubject, editableSubject, POOL } from '../src/schemii/common/web/assets/admin-data.js';

const assets = new URL('../src/schemii/common/web/assets/', import.meta.url);
const id = prefix => prefix + '_' + 'a'.repeat(32);
const notes = { id: id('work'), name: 'Notes', writableId: id('writable'), backend: 'sqlite' };
const archive = { id: id('sqlite'), name: 'Archive', snapshotId: id('snapshot'), generation: 1, mode: 'read_only', backend: 'sqlite' };
const pg = { id: id('pg'), name: 'Books', host: 'example', username: 'reader', database: 'books', port: 5432 };
const profile = p => ({ ...p, revision: 1, ownerId: POOL, ownership: 'schemii' });
const source = (item, mode) => ({ profile: profile(item), mode, available: true, actions: ['assign_role'] });
const grant = p => ({ owner_id: POOL, connection_id: p.id, allow_authoring: true });
const access = () => ({ capabilities: ['schemii:access'], connections: [], dashboards: [] });
const user = name => ({ id: name, username: name, display_name: name, disabled: false, is_admin: false,
  role_ids: [], direct_access: access() });
const directory = () => {
  const alex = user('alex');
  alex.role_ids.push('audit');
  const manager = user('manager');
  manager.display_name = 'x'.repeat(128);
  manager.direct_access.connections.push(grant(pg));
  const role = { ...access(), id: 'audit', name: 'Auditors', user_ids: [alex.id],
    connections: [grant(archive), { ...grant(notes), allow_row_updates: true }, grant(pg)] };
  return {
    accounts: [alex, manager], roles: [role], resources: { connections: [], dashboards: [] },
    'schemii-connections': { connections: [profile(pg)] },
    'schemii-connections/discovery': { connections: [source(notes, 'read_write'), source(pg, 'server'), source(archive, 'read_only')] },
    'schemii-snapshots': { snapshots: [profile(archive)] },
    'schemii-snapshots/available': { snapshots: [{ ...archive, label: archive.name }] },
    'schemii-working-copies': { workingCopies: [profile(notes)] },
    'schemii-working-copies/available': { workingCopies: [{ ...notes, label: notes.name }] },
    'ai/shared-codex': {}, 'ai/zen': {},
  };
};

let browser;
before(async () => { browser = await chromium.launch(); });
after(async () => { await browser?.close(); });

async function mount(t, route, intercept = () => {}) {
  const data = directory();
  const page = await browser.newPage({ viewport: { width: 390, height: 844 } });
  page.setDefaultTimeout(1800);
  const errors = [];
  page.on('pageerror', error => errors.push(error.message));
  t.after(async () => {
    await page.close();
    assert.deepEqual(errors, []);
  });
  const calls = [];
  await page.route('**/*', async request => {
    const path = new URL(request.request().url()).pathname;
    if (path === '/assets/favicon.svg') return request.fulfill({ status: 204 });
    const file = path === '/admin' ? 'accounts.html' : path.match(/^\/assets\/common\/([\w.-]+)$/)?.[1];
    if (file) return request.fulfill({ path: fileURLToPath(new URL(file, assets)) });
    if (path === '/api/v1/auth/me') return request.fulfill({ json: { is_admin: true, user: user('admin'), capabilities: [] } });
    const key = path.replace('/api/v1/admin/', '');
    const method = request.request().method();
    calls.push(method + ' ' + key);
    const response = intercept(key, method, data, request.request().postDataJSON());
    if (response) return request.fulfill(response);
    if (method === 'GET' && key in data) return request.fulfill({ json: data[key] });
    errors.push('Unexpected ' + method + ' ' + key);
    return request.abort();
  });
  await page.goto('https://admin.test/admin#' + route);
  return {
    page, calls,
    button: name => page.getByRole('button', { name, exact: true }),
    tab: name => page.getByRole('tab', { name }),
    checkbox: name => page.getByRole('checkbox', { name, exact: true }),
  };
}

test('a failed refresh can verify a committed save without replaying it', async t => {
  let fail = false;
  const { page, calls, button, tab } = await mount(t, 'users', (path, method, data, body) => {
    if (method === 'PATCH') {
      data.accounts[0].display_name = body.display_name;
      fail = true;
      return { json: data.accounts[0] };
    }
    if (path === 'accounts' && fail) {
      fail = false;
      return { status: 503, json: { error: { message: 'Busy' } } };
    }
  });
  await page.getByLabel('Search users').fill('alex');
  const count = page.locator('.admin-search [role=status]');
  await expect(count).toHaveText('1 of 2 shown');
  assert.equal(await count.evaluate(node => getComputedStyle(node).clipPath), 'none');
  await button('Edit alex').click();
  await tab('Account').click();
  await expect(button('Save user')).toBeDisabled();
  await page.getByLabel('Display name').fill('Avery');
  const remove = await button('Remove account').boundingBox();
  const footer = await page.locator('.admin-savebar').boundingBox();
  assert.ok(footer.y - remove.y - remove.height >= 8);
  await button('Save user').click();
  await expect(page.locator('.account-message')).toContainText('Verification is pending');
  await expect(page.locator('.admin-nav [aria-current] span')).toHaveCount(0);
  await button('Try again').click();
  await expect(page.locator('.account-message')).toContainText('verified');
  await expect(page.locator('.admin-directory-row').first()).toContainText('Avery');
  assert.equal(calls.filter(call => call.startsWith('PATCH')).length, 1);
});

test('a concurrent edit leaves the current directory accessible without a false verification', async t => {
  const { page, button, tab } = await mount(t, 'users/alex', (path, method, data) => {
    if (method === 'PATCH') {
      data.accounts[0].display_name = 'Someone else changed this name';
      return { json: { id: 'alex' } };
    }
  });
  await tab('Account').click();
  await page.getByLabel('Display name').fill('Avery');
  await button('Save user').click();
  await expect(page.locator('.account-error')).toContainText('saved user changed');
  await expect(page.locator('.account-message')).toHaveCount(0);
  await expect(button('Edit alex')).toBeVisible();
});

test('verification detects identity or membership drift even with unchanged grants', () => {
  const { accounts: [alex], roles: [role] } = directory();
  const saved = editableSubject('user', alex);
  assert.throws(() => checkSavedSubject([{ ...alex, display_name: 'Other' }], alex.id, saved, 'user'), /changed/);
  const rights = editableSubject('role', role);
  checkSavedSubject([{ ...role, connections: role.connections.toReversed() }], role.id, rights, 'role');
  assert.throws(() => checkSavedSubject([{ ...role, user_ids: [] }], role.id, rights, 'role'), /changed/);
});

test('both sign-out controls protect drafts, Escape preserves the editor and focus separation', async t => {
  const { page, button, tab, calls } = await mount(t, 'users/alex');
  await tab('Account').click();
  const name = page.getByLabel('Display name');
  await name.fill('Draft');
  const roles = page.getByRole('link', { name: 'Roles' });
  await roles.click();
  const dialog = page.getByRole('dialog', { name: 'Discard unsaved changes?' });
  await expect(dialog).toBeVisible();
  await page.keyboard.press('Escape');
  await expect(roles).toBeFocused();
  const current = await page.locator('.admin-nav [aria-current]').boundingBox();
  const focused = await roles.boundingBox();
  assert.ok(focused.x - current.x - current.width >= 4);
  await page.locator('#account-mobile-navigation summary').click();
  await button('Sign out').click();
  await expect(dialog).toBeVisible();
  await page.keyboard.press('Escape');
  await page.setViewportSize({ width: 1440, height: 900 });
  await button('Sign out').click();
  await dialog.getByRole('button', { name: 'Cancel' }).click();
  await expect(name).toHaveValue('Draft');
  assert.equal(calls.some(call => call.includes('logout')), false);
});

test('identity errors show and focus their fields from another tab', async t => {
  const { page, button, tab } = await mount(t, 'users/new', (path, method, data, body) => {
    if (method !== 'POST') return;
    if (body.username.includes(' ')) return { status: 422, json: { error: {
      code: 'validation_error', details: { fields: [{ location: ['body', 'username'] }] },
    } } };
    return { status: 409, json: { error: { code: 'username_taken', message: 'Choose a different username.' } } };
  });
  await page.getByLabel('Display name').fill('Example');
  const username = page.getByLabel('Username', { exact: true });
  await username.fill('invalid name');
  await page.getByLabel('Initial password', { exact: true }).fill('example-only-text');
  await tab('Access').click();
  await expect(page.getByText('0 of 1 roles selected')).toBeVisible();
  await expect(page.getByText('1 of 1 shown')).toBeVisible();
  await button('Create user').click();
  await expect(username).toBeFocused();
  await expect(username).toHaveAttribute('aria-invalid', 'true');
  await expect(page.locator('.account-error')).toContainText('hyphens');
  await username.fill('alex');
  await expect(page.locator('.account-error')).toBeHidden();
  await button('Create user').click();
  await expect(username).toBeFocused();
  await expect(page.locator('.account-error')).toContainText('different username');
});

test('both file modes show inherited access by source and return to the reviewed profile', async t => {
  const { page, button } = await mount(t, 'users/alex/' + archive.id);
  for (const [file, kind, mode] of [[archive, 'snapshots', 'Read-only'], [notes, 'working-copies', 'Working copy']]) {
    if (file === notes) await page.goto('https://admin.test/admin#users/alex/' + file.id);
    await expect(page.locator('.admin-page-heading')).toContainText(file.name + ' · ' + mode);
    const role = page.locator('.admin-inherited');
    await expect(role).toContainText('Auditors');
    await expect(role).toContainText('membership');
    assert.ok((await role.boundingBox()).y < 844);
    await expect(button('Save user')).toBeDisabled();
    await button('Cancel').click();
    await expect(page.locator('.admin-page-heading h2')).toHaveText(file.name);
    assert.equal(new URL(page.url()).hash, '#databases/' + kind + '/' + file.id);
  }
});

test('role writes share prerequisites and new access warnings', async t => {
  const { page, button, checkbox } = await mount(t, 'roles/new', (path, method) => {
    if (method === 'POST') return { status: 409, json: { error: {
      code: 'role_name_taken', message: 'Role name already exists. Choose a different name.',
    } } };
  });
  const name = page.getByLabel('Role name');
  await name.fill('Auditors');
  await checkbox(/^Notes · Working copy/).check();
  const edit = checkbox('Edit existing rows');
  const tools = checkbox('App tools');
  await expect(edit).toBeDisabled();
  await tools.check();
  await expect(edit).toBeDisabled();
  await checkbox(/^Schemii —/).check();
  await edit.check();
  await checkbox('Import data').check();
  const hint = page.getByRole('group', { name: /^Notes/ }).getByRole('status');
  await expect(hint).toContainText('Update existing rows');
  await expect(hint).toContainText('Insert rows');
  await expect(page.locator('.admin-savebar')).toContainText('Auditors');
  await edit.evaluate(input => input.scrollIntoView({ block: 'center' }));
  const nav = await page.locator('.admin-sidebar').boundingBox();
  assert.ok(nav.y + nav.height <= 0, 'only the save actions should stay pinned over a phone editor');
  await checkbox(/^Schemii —/).uncheck();
  await button('Save role').click();
  await expect(page.locator('.account-error')).toContainText('require both Schemii and App tools');
  await checkbox(/^Schemii —/).check();
  await expect(page.locator('.account-error')).toBeHidden();
  await button('Save role').click();
  await expect(name).toBeFocused();
  await expect(page.locator('.account-error')).toContainText('Role name already exists');
});

test('discovery errors identify unknown profiles and allow a fresh lookup', async t => {
  let failures = 2;
  const { page, button, tab } = await mount(t, 'roles', key => {
    if (key.endsWith('/discovery') && failures-- > 0) return { status: 503, json: { error: { message: 'Busy' } } };
  });
  await expect(page.locator('.admin-scope dt')).toHaveCount(4);
  await expect(page.locator('.admin-scope')).toContainText('Profile status unknown');
  await expect(button('Retry lookup')).toBeVisible();
  await button('Edit Auditors').click();
  await tab('Members').click();
  await expect(page.locator('#admin-panel-members')).toContainText('Profile status unknown');
  await button('Retry lookup').click();
  await tab('Members').click();
  await expect(page.locator('#admin-panel-members')).toContainText('Notes · Working copy');
});

test('the direct access picker distinguishes saved grants from new selections', async t => {
  const { page, button } = await mount(t, 'databases/' + pg.id);
  await expect(page.locator('.admin-access-table')).toContainText('1 member ·');
  await button('Assign a role to users').click();
  await expect(page.locator('dialog .admin-scope dt')).toHaveCount(4);
  await expect(page.locator('dialog .admin-scope dt', { hasText: 'Notes' }).locator('+ dd')).toContainText('Edit existing rows');
  await button('Cancel').click();
  await button('Grant direct user access').click();
  const dialog = page.getByRole('dialog');
  await expect(dialog).toContainText('will be selected');
  await dialog.getByRole('combobox').selectOption('manager');
  await expect(dialog.locator('.admin-choice span')).toContainText('(manager)');
  await expect(dialog).toContainText('already has direct access');
  assert.ok(await dialog.evaluate(node => node.scrollWidth <= node.clientWidth));
  await button('Continue').click();
  await expect(button('Save user')).toBeDisabled();
});
