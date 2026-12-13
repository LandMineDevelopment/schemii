import { randomUUID } from 'node:crypto';
import { expect, test } from '@playwright/test';
test.use({ trace: 'off', video: 'off' });
const POOL = 'user_schemii_connection_pool';
const profile = { id: 'pg_admin_fixture', owner_id: POOL, ownerId: POOL, ownership: 'schemii', name: 'Reporting database', database: 'reports', username: 'report_reader', host: 'db.example.internal', port: 5432, sslMode: 'verify-full', connectTimeout: 10, credentialStored: true, revision: 1 };
const model = { id: 'gpt-6-luna', name: 'GPT-6 Luna', reasoningLevels: ['default', 'minimal', 'high'] };
async function fixture(page, { legacy = false, failSecondAi = false } = {}) {
  const user = { id: 'user_admin_fixture', username: 'fixture_user', display_name: 'Fixture user', disabled: false, is_admin: false, direct_access: { capabilities: [], connections: [], dashboards: [] } };
  const role = { id: 'role_admin_fixture', name: 'Reporting analysts', capabilities: ['schemii:access'], user_ids: [], connections: [{ connection_id: legacy ? 'pg_legacy' : profile.id, owner_id: legacy ? 'personal_owner' : POOL, allow_authoring: true }], dashboards: [] };
  const shared = { connected: true, catalogCheckedAt: '2026-09-23T00:00:00Z', models: [model], verifiedModels: [model], grants: [], roleGrants: [], connections: [] };
  const writes = [], reads = [], accounts = [user];
  let aiAttempts = 0;
  await page.route('**/api/v1/admin/**', async route => {
    const path = new URL(route.request().url()).pathname.replace('/api/v1/admin/', '');
    const method = route.request().method();
    const data = ['POST','PATCH','PUT','DELETE'].includes(method) && route.request().postData() ? route.request().postDataJSON() : null;
    const respond = (body, status=200) => route.fulfill({ status, contentType:'application/json', body: JSON.stringify(body) });
    if (method !== 'GET') writes.push({ path, method, data });
    else reads.push(path);
    if (path === 'resources') return respond({ connections: [profile, ...(legacy ? [{ id: 'pg_legacy', owner_id: 'personal_owner', ownership: 'user', name: 'Old private login' }] : [])], dashboards: [] });
    if (path === 'schemii-connections') return respond({ connections: [profile] });
    if (path === 'accounts' && method === 'GET') return respond(accounts);
    if (path.startsWith('accounts/') && method === 'DELETE') { accounts.splice(0); return route.fulfill({status:204}); }
    if (path.startsWith('accounts/') && method === 'PATCH') { Object.assign(user,data); role.user_ids = data.role_ids.includes(role.id) ? [user.id] : []; return respond(user); }
    if (path === 'roles' && method === 'GET') return respond([role]);
    if (path.startsWith('roles/') && method === 'PUT') { Object.assign(role,data); return respond(role); }
    if (path === 'ai/zen') return respond({ connected: false, grants: [], roleGrants: [], connections: [] });
    if (path === 'ai/shared-codex') return respond(shared);
    if (path === 'ai/shared-codex/test') return respond({connected:true,models:[model],checkedAt:'2026-09-24T00:00:00Z'});
    if (path === 'ai/shared-codex/role-grants') {
      if (method === 'PUT') { aiAttempts++; if (failSecondAi && aiAttempts === 2) return respond({detail:'Fixture connection interruption'},503); shared.roleGrants.push({...data,active:true}); return respond(data); }
      const index = shared.roleGrants.findIndex(g => g.modelId === data.modelId && g.reasoningEffort === data.reasoningEffort && g.connectionId === data.connectionId);
      shared.roleGrants.splice(index,1); return respond({deleted:true});
    }
    throw Error(`Unexpected fixture request ${method} ${path}`);
  });
  return { user, role, shared, writes, reads };
}

test('admin navigation separates sections and opens diagnostics', async ({ page }) => {
  // Keep authenticated account/resource bootstrap real; provider state is unrelated to navigation.
  for (const path of ['**/api/v1/admin/ai/zen', '**/api/v1/admin/ai/shared-codex']) {
    await page.route(path, route => route.request().method() === 'GET'
      ? route.fulfill({ json: { connected: false, grants: [], roleGrants: [], connections: [] } })
      : route.continue());
  }
  await page.goto('/admin');
  await expect(page.getByRole('heading', { name: 'Access & connections' })).toBeVisible();
  await expect(page.getByRole('heading', { name: 'Users', exact: true })).toBeVisible();
  await expect(page.getByRole('heading', { name: 'Roles', exact: true })).toHaveCount(0);
  await page.getByRole('link', { name: 'Diagnostics', exact: true }).click();
  await expect(page).toHaveURL(/#diagnostics$/);
  await expect(page.getByRole('link', { name: 'Open API lens' })).toHaveAttribute('href','/api-map');
});

test('user detail shows source and stages role and direct permissions behind one save', async ({page}) => {
  const state = await fixture(page);
  await page.goto('/admin');
  await page.getByRole('button', {name:'Edit fixture_user'}).click();
  await expect(page.getByRole('tab', { name: 'Access', exact: true })).toBeVisible();
  expect(state.reads.splice(0).sort()).toEqual(['accounts', 'accounts', 'resources', 'roles', 'roles']);
  await expect(page.getByRole('dialog')).toHaveCount(0);
  await expect(page.getByRole('heading', {name:'App access without a database'})).toBeVisible();
  await page.getByRole('checkbox', {name:'Reporting analysts',exact:true}).check();
  await page.getByRole('checkbox', {name:'Schemoo — semantic models'}).check();
  await page.getByRole('searchbox', {name:'Search available roles'}).press('Enter');
  await expect(page.getByText('Unsaved changes', {exact:true})).toBeVisible();
  expect(state.writes).toHaveLength(0);
  await page.getByRole('button', {name:'Save user',exact:true}).click();
  await expect(page).toHaveURL(/#users$/);
  await expect(page.getByText('User saved.')).toBeVisible();
  expect(state.reads.sort()).toEqual(['accounts', 'roles']);
  expect(state.writes[0].data.role_ids).toEqual([state.role.id]);
  expect(state.writes[0].data.direct_access.capabilities).toEqual(['schemoo:access']);
  expect(state.writes[0].data.direct_access.connections).toEqual([]);
  await page.getByRole('button',{name:'Edit fixture_user'}).click();
  await expect(page.getByText('Source: Role: Reporting analysts').first()).toBeVisible();
  await page.getByRole('tab',{name:'Account',exact:true}).click();
  await page.getByRole('button',{name:'Remove account',exact:true}).click();
  await page.getByRole('dialog',{name:'Remove user account?'}).getByRole('button',{name:'Remove account',exact:true}).click();
  await expect(page.getByText('No users match your search.')).toBeVisible();
});

test('narrow admin layouts keep status, database identity and selected grants readable', async ({ page }) => {
  const state = await fixture(page);
  state.role.capabilities.push('schemer:access');
  const dashboards = [{ id: 'report', owner_id: 'owner', name: 'Weekly report' }];
  await page.route('**/api/v1/admin/resources', route => route.fulfill({ json: { connections: [profile], dashboards } }));
  const resize = width => page.setViewportSize({ width, height: 800 });
  await resize(320);
  await page.goto('/admin');
  const status = page.getByRole('combobox', { name: 'Filter users' });
  await status.selectOption('Disabled');
  const search = await page.getByRole('searchbox', { name: 'Search users' }).boundingBox();
  const filter = await status.boundingBox();
  expect(filter.y).toBeGreaterThanOrEqual(search.y + search.height);
  expect(filter.width).toBeCloseTo(search.width, 0);

  await page.getByRole('link', { name: 'Databases', exact: true }).click();
  const identity = page.getByText(`${profile.database} · ${profile.username}@${profile.host}`, { exact: true });
  await expect(identity).toBeVisible();
  for (const width of [320, 741, 981]) {
    await resize(width);
    const lines = await identity.evaluate(node => node.clientHeight / parseFloat(getComputedStyle(node).lineHeight));
    expect(lines, `Database identity at ${width}px`).toBeLessThanOrEqual(2);
  }

  async function chooseWrappedOption(name, label) {
    const select = page.getByRole('combobox', { name });
    await select.selectOption({ label });
    const field = page.locator('.admin-choice').filter({ has: select });
    const value = field.locator('span');
    await expect(value).toHaveText(label);
    await expect(value).toBeVisible();
    expect(await value.evaluate(node => node.clientHeight > parseFloat(getComputedStyle(node).lineHeight)
      && node.scrollWidth <= node.clientWidth && node.getBoundingClientRect().right <= window.innerWidth)).toBe(true);
    expect(await select.evaluate(node => {
      node.scrollIntoView({ block: 'center' });
      const box = node.getBoundingClientRect();
      return document.elementFromPoint(box.right - 16, box.top + box.height / 2) === node;
    }), 'Clicking the chevron should open the native picker').toBe(true);
    await page.emulateMedia({ forcedColors: 'active' });
    await select.focus();
    await expect(field).toHaveCSS('outline-style', 'solid');
    await expect(field).toHaveCSS('outline-width', '2px');
    await page.emulateMedia({ forcedColors: 'none' });
  }
  await resize(390);
  await page.goto('/admin#roles/role_admin_fixture');
  await page.getByRole('checkbox', { name: 'Weekly report' }).check();
  await chooseWrappedOption('Database connection for Weekly report', 'Schemii-owned · Reporting database');
  await resize(320);
  await page.getByRole('tab', { name: 'AI', exact: true }).click();
  await page.getByRole('button', { name: 'Add AI policy', exact: true }).click();
  await chooseWrappedOption('App and database scope', 'Schemii · Reporting database');
  const provider = page.getByRole('combobox', { name: 'AI connection' });
  const displayedProvider = page.locator('.admin-choice').filter({ has: provider }).locator('span');
  await expect(displayedProvider).toHaveText('Shared Codex');
  await chooseWrappedOption('AI connection', 'OpenCode Zen · disconnected');
  await expect(page.getByRole('button', { name: 'Stage AI policy' })).toBeDisabled();
  await provider.selectOption('shared-codex');
  await expect(displayedProvider).toHaveText('Shared Codex');
  expect(state.writes).toHaveLength(0);
});

test('dashboard search tracks only assigned connections and cannot save a role', async ({ page }) => {
  const state = await fixture(page);
  state.role.capabilities.push('schemer:access');
  const archive = { ...profile, id: 'archive', name: 'Archive' };
  state.role.connections.push({ connection_id: archive.id, owner_id: POOL, allow_authoring: false });
  const dashboards = Array.from({ length: 6 }, (_, i) => ({ id: `d${i}`, owner_id: 'owner', name: `Report ${i}` }));
  await page.route('**/api/v1/admin/resources', route => route.fulfill({ json: { connections: [profile, archive], dashboards } }));
  await page.goto('/admin#roles/role_admin_fixture');
  const search = page.getByRole('searchbox', { name: 'Search dashboards' });
  const dashboard = page.getByRole('checkbox', { name: 'Report 1', exact: true });
  const connection = page.getByRole('combobox', { name: 'Database connection for Report 1' });
  await dashboard.check();
  await connection.selectOption({ label: 'Schemii-owned · Archive' });
  await search.fill('archive');
  await search.press('Enter');
  await expect(dashboard).toBeChecked();
  await expect(page.getByRole('checkbox', { name: 'Report 2' })).toBeHidden();
  await connection.selectOption({ label: 'Schemii-owned · Reporting database' });
  await expect(dashboard).toBeHidden();
  await search.fill('reporting database');
  await expect(dashboard).toBeVisible();
  await dashboard.uncheck();
  await expect(dashboard).toBeHidden();
  await search.fill('Report 1');
  await expect(dashboard).toBeVisible();
  expect(state.writes).toHaveLength(0);
});

test('sign-out clears dirty administration in both tabs before navigation', async ({ page, context }) => {
  const peer = await context.newPage();
  const prompts = [], states = [];
  for (const tab of [page, peer]) {
    states.push(await fixture(tab));
    await tab.goto('/admin#roles/role_admin_fixture');
    await tab.getByLabel('Role name').fill('Pending name');
    tab.on('dialog', dialog => { prompts.push(dialog.type()); return dialog.dismiss(); });
    await tab.evaluate(() => window.addEventListener('beforeunload', () => {
      sessionStorage.setItem('cleared', String(!document.querySelector('.admin-workspace, .accounts-header')));
    }, { once: true }));
  }
  // Keep the shared test session valid for other tests.
  await page.route('**/api/v1/auth/logout', route => route.fulfill({ json: { ok: true } }));
  await context.route('**/api/v1/auth/me', route => route.fulfill({ status: 401, json: { detail: 'Sign in required' } }));
  await context.route('**/api/v1/auth/status', route => route.fulfill({ json: { enabled: true, authenticated: false } }));
  const menu = page.locator('#account-mobile-navigation summary');
  if (await menu.isVisible()) await menu.click();
  await page.getByRole('button', { name: 'Sign out' }).click();
  for (const tab of [page, peer]) {
    await expect(tab.getByRole('heading', { name: 'Welcome back' })).toBeVisible();
    expect(await tab.evaluate(() => sessionStorage.getItem('cleared'))).toBe('true');
  }
  expect(prompts).toEqual([]);
  for (const state of states) expect(state.writes).toHaveLength(0);
});

test('cancel and section navigation protect pending edits', async ({page}) => {
  const state = await fixture(page);
  await page.goto('/admin#users/user_admin_fixture');
  await page.getByRole('tab',{name:'Account',exact:true}).click();
  await expect(page.getByRole('button', { name: /^(Back|Cancel)$/ })).toHaveCount(1);
  await page.getByRole('textbox',{name:'Display name'}).fill('Changed name');
  await page.getByRole('link',{name:'Databases',exact:true}).click();
  const dialog = page.getByRole('dialog',{name:'Discard unsaved changes?'});
  await expect(dialog).toBeVisible();
  await dialog.getByRole('button',{name:'Cancel',exact:true}).click();
  await expect(page.getByRole('textbox',{name:'Display name'})).toHaveValue('Changed name');
  expect(state.writes).toHaveLength(0);
  await page.getByRole('button',{name:'Cancel',exact:true}).click();
  await page.getByRole('dialog',{name:'Discard unsaved changes?'}).getByRole('button',{name:'Discard changes'}).click();
  await expect(page).toHaveURL(/#users$/);
  expect(state.writes).toHaveLength(0);
});

test('user AI tab shows inherited policies and links to their source role', async ({page}) => {
  const state = await fixture(page);
  state.role.user_ids.push(state.user.id);
  state.shared.roleGrants.push({roleId:state.role.id,product:'schemii',connectionOwnerId:POOL,connectionId:profile.id,modelId:model.id,reasoningEffort:'high',active:true});
  await page.goto('/admin#users/user_admin_fixture');
  await page.getByRole('tab',{name:'AI',exact:true}).click();
  const inherited = page.getByRole('region',{name:'AI access through roles'});
  await expect(inherited).toContainText('gpt-6-luna');
  await expect(inherited).toContainText('High');
  await expect(inherited).toContainText('Active · Source: role Reporting analysts');
  await inherited.getByRole('button',{name:'Edit role Reporting analysts'}).click();
  await expect(page).toHaveURL(/#roles\/role_admin_fixture$/);
});

test('saving reveals the tab containing a required invalid field', async ({page}) => {
  const state = await fixture(page);
  await page.goto('/admin#users/new');
  await page.getByRole('tab',{name:'AI',exact:true}).click();
  await page.getByRole('button',{name:'Create user',exact:true}).click();
  await expect(page.getByRole('tab',{name:'Account',exact:true})).toHaveAttribute('aria-selected','true');
  await expect(page.getByRole('textbox',{name:'Display name'})).toBeVisible();
  expect(state.writes).toHaveLength(0);
});

test('database access table identifies role scopes and opens a preselected new role', async ({page}) => {
  await fixture(page);
  await page.goto('/admin#databases');
  await page.getByRole('button',{name:'Manage access'}).click();
  await expect(page.getByRole('table')).toContainText('Reporting analysts');
  await expect(page.getByRole('table')).toContainText('App tools enabled');
  await expect(page.getByRole('table')).toContainText('No AI access');
  await page.getByRole('button',{name:'Create role for this database'}).click();
  await expect(page.getByRole('checkbox',{name:'Reporting database · report_reader',exact:true})).toBeChecked();
  await expect(page.getByRole('heading',{name:'Add role',exact:true})).toBeVisible();
});

test('database actions retain database context and open role members directly', async ({page}) => {
  const state = await fixture(page);
  await page.goto(`/admin#databases/${profile.id}`);
  await page.getByRole('button',{name:'Grant direct user access'}).click();
  await page.getByRole('dialog',{name:'Choose user'}).getByRole('button',{name:'Continue'}).click();
  await expect(page.getByRole('tab',{name:'Access',exact:true})).toHaveAttribute('aria-selected','true');
  await expect(page.getByRole('checkbox',{name:'Reporting database · report_reader',exact:true})).toBeChecked();
  await expect(page.getByText('Unsaved changes',{exact:true})).toBeVisible();
  expect(state.writes).toHaveLength(0);
  await page.getByRole('button',{name:'Cancel',exact:true}).click();
  await page.getByRole('dialog',{name:'Discard unsaved changes?'}).getByRole('button',{name:'Discard changes'}).click();
  await page.goto(`/admin#databases/${profile.id}`);
  await page.getByRole('button',{name:'Assign a role to users'}).click();
  await page.getByRole('dialog',{name:'Assign database role'}).getByRole('button',{name:'Review role & members'}).click();
  await expect(page.getByRole('tab',{name:'Members',exact:true})).toHaveAttribute('aria-selected','true');
  expect(state.writes).toHaveLength(0);
});

test('disabled user effective access explains assignments cannot currently be used', async ({page}) => {
  const state = await fixture(page); state.user.disabled = true;
  await page.goto('/admin#users/user_admin_fixture');
  await expect(page.getByRole('region',{name:'Saved effective access'})).toContainText('Sign-in is disabled; these saved assignments are currently unusable.');
});

test('legacy grants require an explicit acknowledgment before unrelated save', async ({page}) => {
  const state = await fixture(page,{legacy:true});
  await page.goto('/admin#roles/role_admin_fixture');
  await expect(page.getByRole('heading',{name:'Inactive legacy database grants'})).toBeVisible();
  await expect(page.getByText('Old private login · inactive personal profile', {exact:true})).toBeVisible();
  await page.getByRole('textbox',{name:'Role name'}).fill('Renamed role');
  await page.getByRole('button',{name:'Save role',exact:true}).click();
  await expect(page.getByRole('alert')).toContainText('confirm removal');
  expect(state.writes).toHaveLength(0);
  await page.getByRole('checkbox',{name:'Remove these inactive legacy grants when saving'}).check();
  await page.getByRole('button',{name:'Save role',exact:true}).click();
  await expect(page).toHaveURL(/#roles$/);
  expect(state.writes[0].data.connections).toEqual([]);
});

async function stagePolicy(page, effort) {
  await page.getByRole('tab',{name:'AI',exact:true}).click();
  await page.getByRole('button',{name:'Add AI policy',exact:true}).click();
  await page.getByRole('combobox',{name:'App and database scope'}).selectOption({label:'Schemii · Reporting database'});
  await page.getByRole('combobox',{name:'Reasoning level'}).selectOption(effort);
  await page.getByRole('button',{name:'Stage AI policy'}).click();
}

test('AI policies stage, cancel, save exact siblings, and remove one only on save', async ({page}) => {
  const state = await fixture(page);
  await page.goto('/admin#roles/role_admin_fixture');
  await stagePolicy(page,'minimal');
  expect(state.shared.roleGrants).toHaveLength(0);
  await page.getByRole('button',{name:'Cancel',exact:true}).click();
  await page.getByRole('dialog',{name:'Discard unsaved changes?'}).getByRole('button',{name:'Discard changes'}).click();
  await expect(page).toHaveURL(/#roles$/);
  expect(state.writes).toHaveLength(0);
  await page.getByRole('button',{name:'Edit Reporting analysts'}).click();
  await stagePolicy(page,'minimal'); await stagePolicy(page,'high');
  await page.getByRole('button',{name:'Save role',exact:true}).click();
  await expect(page).toHaveURL(/#roles$/);
  expect(state.shared.roleGrants.map(g=>g.reasoningEffort)).toEqual(['minimal','high']);
  await page.getByRole('button',{name:'Edit Reporting analysts'}).click();
  await page.getByRole('tab',{name:'AI',exact:true}).click();
  await page.getByRole('button',{name:'Remove policy'}).first().click();
  expect(state.shared.roleGrants).toHaveLength(2);
  await page.getByRole('button',{name:'Save role',exact:true}).click();
  await expect(page).toHaveURL(/#roles$/);
  expect(state.shared.roleGrants.map(g=>g.reasoningEffort)).toEqual(['high']);
  const deletion=state.writes.find(w=>w.method==='DELETE');
  expect(deletion.data).toMatchObject({roleId:state.role.id,connectionId:profile.id,modelId:model.id,reasoningEffort:'minimal'});
  expect(deletion.data).not.toHaveProperty('active');
});

test('editing an unavailable policy preserves its values until an explicit replacement is staged', async ({page}) => {
  const state = await fixture(page);
  state.shared.roleGrants.push({roleId:state.role.id,product:'schemii',connectionOwnerId:POOL,connectionId:'removed_database',modelId:'retired_model',reasoningEffort:'high',active:false});
  await page.goto('/admin#roles/role_admin_fixture');
  await page.getByRole('tab',{name:'AI',exact:true}).click();
  await page.getByRole('button',{name:'Edit policy',exact:true}).click();
  await expect(page.getByRole('combobox',{name:'Allowed model'})).toHaveValue('retired_model');
  await expect(page.getByRole('combobox',{name:'App and database scope'})).toHaveValue(JSON.stringify(['schemii',POOL,'removed_database']));
  await expect(page.getByRole('button',{name:'Stage policy changes'})).toBeDisabled();
  await page.getByRole('button',{name:'Cancel policy',exact:true}).click();
  await expect(page.getByText('No unsaved changes',{exact:true})).toBeVisible();
  expect(state.writes).toHaveLength(0);
  await expect(page.getByText(/retired_model/).first()).toBeVisible();
  await page.getByRole('button',{name:'Edit policy',exact:true}).click();
  await page.getByRole('combobox',{name:'App and database scope'}).selectOption({label:'Schemii · Reporting database'});
  await expect(page.getByRole('button',{name:'Stage policy changes'})).toBeDisabled();
  await expect(page.getByRole('combobox',{name:'Reasoning level'})).toHaveValue('high');
  await page.getByRole('combobox',{name:'Allowed model'}).selectOption('gpt-6-luna');
  await expect(page.getByRole('combobox',{name:'Reasoning level'})).toHaveValue('high');
  await expect(page.getByRole('button',{name:'Stage policy changes'})).toBeEnabled();
  await page.getByRole('button',{name:'Stage policy changes'}).click();
  expect(state.writes).toHaveLength(0);
  await page.getByRole('button',{name:'Save role',exact:true}).click();
  await expect(page).toHaveURL(/#roles$/);
  expect(state.shared.roleGrants).toHaveLength(1);
  expect(state.shared.roleGrants[0]).toMatchObject({modelId:'gpt-6-luna',connectionId:profile.id,reasoningEffort:'high'});
});

test('choosing a supported reasoning level immediately enables an edited policy', async ({page}) => {
  const state = await fixture(page);
  state.shared.roleGrants.push({roleId:state.role.id,product:'schemii',connectionOwnerId:POOL,connectionId:profile.id,modelId:model.id,reasoningEffort:'max',active:false});
  await page.goto('/admin#roles/role_admin_fixture');
  await page.getByRole('tab',{name:'AI',exact:true}).click();
  await page.getByRole('button',{name:'Edit policy',exact:true}).click();
  await expect(page.getByRole('combobox',{name:'Reasoning level'})).toHaveValue('max');
  await expect(page.getByRole('button',{name:'Stage policy changes'})).toBeDisabled();
  await page.getByRole('combobox',{name:'Reasoning level'}).selectOption('high');
  await expect(page.getByRole('button',{name:'Stage policy changes'})).toBeEnabled();
  expect(state.writes).toHaveLength(0);
});

test('verifying models inside the policy composer preserves an unsaved role draft', async ({page}) => {
  const state = await fixture(page); state.shared.catalogCheckedAt = null; state.shared.verifiedModels = [];
  await page.goto('/admin#roles/role_admin_fixture');
  await page.getByRole('textbox',{name:'Role name'}).fill('Unsaved role name');
  await page.getByRole('tab',{name:'AI',exact:true}).click();
  await page.getByRole('button',{name:'Add AI policy',exact:true}).click();
  await expect(page.getByRole('button',{name:'Stage AI policy'})).toBeDisabled();
  await page.getByRole('button',{name:'Verify models',exact:true}).click();
  await expect(page.getByRole('button',{name:'Stage AI policy'})).toBeEnabled();
  await expect(page.getByText('1 models verified. Your pending access changes are preserved.')).toBeVisible();
  await page.getByRole('tab',{name:'Permissions',exact:true}).click();
  await expect(page.getByRole('textbox',{name:'Role name'})).toHaveValue('Unsaved role name');
  expect(state.writes.map(write=>write.path)).toEqual(['ai/shared-codex/test']);
});

test('Save refuses to silently discard an open unstaged policy editor', async ({page}) => {
  const state = await fixture(page);
  await page.goto('/admin#roles/role_admin_fixture');
  await page.getByRole('tab',{name:'AI',exact:true}).click();
  await page.getByRole('button',{name:'Add AI policy',exact:true}).click();
  await page.getByRole('combobox',{name:'Reasoning level'}).selectOption('high');
  await page.getByRole('tab',{name:'Permissions',exact:true}).click();
  await page.getByRole('button',{name:'Save role',exact:true}).click();
  await expect(page.getByRole('alert')).toContainText('Stage or cancel the open AI policy');
  await expect(page.getByRole('tab',{name:'AI',exact:true})).toHaveAttribute('aria-selected','true');
  await expect(page.getByRole('combobox',{name:'Reasoning level'})).toHaveValue('high');
  expect(state.writes).toHaveLength(0);
});

test('a late provider test cannot supersede a replacement connection', async ({ page }) => {
  const state = await fixture(page);
  state.shared.sourceConnected = true;
  let release;
  const gate = new Promise(resolve => { release = resolve; });
  await page.route('**/ai/shared-codex/test', async route => {
    await gate;
    await route.fulfill({ json: { connected: true, models: [] } });
  });
  await page.route('**/ai/shared-codex/credential', route => route.fulfill({ json: {} }));
  await page.goto('/admin#ai');
  const started = page.waitForRequest('**/ai/shared-codex/test');
  await page.getByRole('button', { name: 'Test shared Codex connection' }).click();
  await started;
  const saved = page.getByText('Shared Codex connection saved.');
  const finished = page.waitForResponse('**/ai/shared-codex/test');
  try {
    await page.getByRole('button', { name: 'Replace shared Codex connection' }).click();
    await expect(saved).toBeVisible();
  } finally {
    release();
  }
  await (await finished).finished();
  await page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))));
  await expect(saved).toBeVisible();
  expect(state.reads.filter(path => path === 'ai/shared-codex')).toHaveLength(2);
});

test('a pending credential replacement excludes tests and removal until the catalog reloads', async ({ page }) => {
  const state = await fixture(page);
  state.shared.sourceConnected = true;
  let release;
  const gate = new Promise(resolve => { release = resolve; });
  await page.route('**/ai/shared-codex/credential', async route => {
    await gate;
    state.shared.verifiedModels = [{ ...model, name: 'Replacement catalog' }];
    await route.fulfill({ json: {} });
  });
  await page.goto('/admin#ai');
  const replace = page.getByRole('button', { name: 'Replace shared Codex connection' });
  try {
    await replace.click();
    await expect(page.getByRole('button', { name: 'Test shared Codex connection' })).toBeDisabled();
    await expect(page.getByRole('button', { name: 'Remove shared Codex connection' })).toBeDisabled();
    for (let visit = 0; visit < 2; visit++) {
      await page.getByRole('link', { name: 'Diagnostics', exact: true }).click();
      await expect(page.getByRole('heading', { name: 'Diagnostics' })).toBeVisible();
      await page.getByRole('link', { name: 'AI Connections', exact: true }).click();
      await expect(page.getByText('Saving Shared Codex…')).toBeVisible();
      await expect(page.getByRole('button', { name: 'Test shared Codex connection' })).toHaveCount(0);
      await expect(replace).toHaveCount(0);
    }
  } finally {
    release();
  }
  await expect(page.getByText('Verified for this account: Replacement catalog.')).toBeVisible();
  await expect(replace).toBeEnabled();
  expect(state.reads.filter(path => path === 'ai/shared-codex')).toHaveLength(2);
});

test('partial AI save reports completed work and retries only remaining policy', async ({page}) => {
  const state = await fixture(page,{failSecondAi:true});
  state.role.user_ids.push(state.user.id);
  await page.route('**/auth/me', route => route.fulfill({
    json: { user: state.user, is_admin: true, capabilities: state.role.capabilities },
  }));
  await page.goto('/admin#roles/role_admin_fixture');
  await page.getByLabel('Schemoo — semantic models').check();
  const destination = page.locator('#account-navigation a[href="/schemoo"]');
  await expect(destination).toHaveCount(0);
  await stagePolicy(page,'minimal'); await stagePolicy(page,'high');
  await page.getByRole('button',{name:'Save role',exact:true}).click();
  await expect(page.getByRole('alert')).toContainText('permissions were saved');
  await expect(destination).toHaveCount(1);
  await expect(page.locator('#account-mobile-navigation a[href="/schemoo"]')).toHaveCount(1);
  await expect(page.getByText(/Pending addition/)).toHaveCount(1);
  expect(state.shared.roleGrants.map(g=>g.reasoningEffort)).toEqual(['minimal']);
  await page.getByRole('button',{name:'Save role',exact:true}).click();
  await expect(page).toHaveURL(/#roles$/);
  expect(state.shared.roleGrants.map(g=>g.reasoningEffort)).toEqual(['minimal','high']);
  expect(state.writes.filter(w=>w.path.endsWith('role-grants') && w.data.reasoningEffort==='minimal')).toHaveLength(1);
});

test('a provisioned viewer can sign in, see an empty report library, and sign out', async ({ browser, request, baseURL }, testInfo) => {
  const status = await (await request.get('/api/v1/auth/status')).json();
  test.skip(!status.enabled, 'Account authentication is disabled for this installation.');
  const suffix = randomUUID().replaceAll('-', '');
  const username = `qa_viewer_${suffix}`, password = `QA-${randomUUID()}`;
  const created = await request.post('/api/v1/admin/accounts', { data: { username, display_name: 'QA isolated report viewer', password, is_admin: false } });
  expect(created.ok()).toBeTruthy();
  const user = await created.json();
  let role, context;
  try {
    const granted = await request.post('/api/v1/admin/roles', { data: {
      name: `QA report viewer ${suffix}`, capabilities: ['schemer:access'], user_ids: [user.id],
    } });
    expect(granted.ok()).toBeTruthy();
    role = await granted.json();
    const { viewport, userAgent, deviceScaleFactor, isMobile, hasTouch } = testInfo.project.use;
    context = await browser.newContext({ viewport, userAgent, deviceScaleFactor, isMobile, hasTouch, baseURL, ignoreHTTPSErrors: true, storageState: { cookies: [], origins: [] } });
    const page = await context.newPage();
    await page.goto('/login');
    await page.getByRole('textbox', { name: 'Username', exact: true }).fill(username);
    await page.getByLabel('Password', { exact: true }).fill(password);
    await page.getByRole('button', { name: 'Sign in', exact: true }).click();
    await expect(page).toHaveURL(/\/schemer$/);
    await expect(page.getByRole('heading', { name: 'Reports shared with you' })).toBeVisible();
    await expect(page.getByRole('button', { name: 'Create dashboard', exact: true })).toBeHidden();
    await page.locator('.ui-product-navigation > summary').click();
    await expect(page.getByRole('link', { name: 'Administration', exact: true })).toHaveCount(0);
    await expect(page.getByRole('link', { name: 'Schemii Schema design', exact: true })).toHaveCount(0);
    await page.getByRole('button', { name: 'Sign out', exact: true }).click();
    await expect(page).toHaveURL(/\/login$/);
    await expect(page.getByRole('heading', { name: 'Welcome back' })).toBeVisible();
    // Streamed report exports navigate a native POST form. Exercise that browser
    // request mode without fixtures: a fresh viewer session can safely log out.
    await page.getByRole('textbox', { name: 'Username', exact: true }).fill(username);
    await page.getByLabel('Password', { exact: true }).fill(password);
    await page.getByRole('button', { name: 'Sign in', exact: true }).click();
    await expect(page).toHaveURL(/\/schemer$/);
    const submitted = context.waitForEvent('response', {
      predicate: response => response.url().endsWith('/api/v1/auth/logout') && response.request().method() === 'POST',
    });
    await page.evaluate(() => {
      const form = document.createElement('form');
      form.method = 'POST'; form.action = '/api/v1/auth/logout'; form.target = '_blank';
      document.body.append(form); form.submit(); form.remove();
    });
    const response = await submitted;
    expect((await response.request().allHeaders()).origin).toBe(new URL(baseURL).origin);
    expect(response.status()).toBe(200);
    expect((await context.request.get('/api/v1/auth/me')).status()).toBe(401);

  } finally {
    if (context) await context.close();
    if (role) {
      const deletedRole = await request.delete(`/api/v1/admin/roles/${role.id}`);
      expect(deletedRole.ok()).toBeTruthy();
    }
    const deletedUser = await request.delete(`/api/v1/admin/accounts/${user.id}`);
    expect(deletedUser.ok()).toBeTruthy();
  }
});
