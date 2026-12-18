import assert from 'node:assert/strict';
import test from 'node:test';
import { isDeepStrictEqual } from 'node:util';
import { accessEditor, roleAiScopes } from '#common/admin-access.js';
import { POOL } from '#common/admin-data.js';
import { editSubject } from '#common/admin-subjects.js';

const pg = { id: 'pg', owner_id: POOL, ownership: 'schemii', name: 'Books', username: 'reader' };
const report = { id: 'sales', owner_id: 'analyst', name: 'Sales' };
const resources = { connections: [pg], dashboards: [report] };
const grant = connection_id => ({ owner_id: POOL, connection_id, allow_authoring: true });
const snapshots = [grant('sqlite_first'), grant('sqlite_second')];
const snapshotOnly = { capabilities: ['schemii:access'], connections: snapshots, dashboards: [] };
const empty = { connections: [], dashboards: [] };
const mixed = {
  capabilities: ['schemii:access', 'schemoo:access', 'schemer:access', 'schemer:author'],
  connections: [grant(pg.id), ...snapshots],
  dashboards: [{
    dashboard_id: report.id, owner_id: report.owner_id, connection_id: pg.id,
    connection_owner_id: POOL, can_export: true, can_drill: false,
  }],
};
const pgOnly = { ...mixed, connections: [grant(pg.id)] };
const account = (direct_access, role_ids = []) => ({
  display_name: 'Reader', disabled: false, is_admin: false, role_ids, direct_access,
});
const team = (access, user_ids = []) => ({ name: 'Team', user_ids, ...access });
const policy = { path: 'zen', product: 'schemii', connectionOwnerId: POOL, connectionId: pg.id };
const conflict = () => Response.json({ error: { code: 'http_409', message: 'Access changed.' } }, { status: 409 });

// Run the actual subject save and policy handlers with just the DOM they use.
class Control extends EventTarget {
  constructor(tag) {
    super();
    this.tag = tag;
    this.children = [];
    this.classList = { add() {} };
    if (tag === 'template') this.content = { firstElementChild: new Control('svg') };
  }
  setAttribute(name, value) { this[name] = value; }
  focus() {}
  append(...nodes) { this.children.push(...nodes); }
  prepend(...nodes) { this.children.unshift(...nodes); }
  replaceChildren(...nodes) { this.children = nodes; }
  set textContent(value) { this.text = value; }
  get textContent() { return (this.text || '') + this.children.map(node => node.textContent).join(''); }
  get length() { return this.children.length; }
  get value() { return this.selection ?? this.children[0]?.value ?? ''; }
  set value(value) { this.selection = value; }
  get selectedOptions() { return this.children.filter(item => item.value === this.value); }
  find(predicate) {
    if (predicate(this)) return this;
    for (const child of this.children) {
      const match = child.find(predicate);
      if (match) return match;
    }
  }
}

test.beforeEach(t => {
  globalThis.Node = Control;
  globalThis.document = {
    createElement: tag => new Control(tag),
    createTextNode: text => Object.assign(new Control('#text'), { textContent: text }),
  };
  t.after(() => { delete globalThis.document; delete globalThis.Node; });
});

function openEditor(t, kind, access, {
  inventory = resources, roles, refreshAccess, latest, response = () => Response.json({}),
  snapshotInventory, inheritedMember = false, missingMember = false, inheritedPolicies = [],
  policies = [], creating = false, inherited = { ...snapshotOnly, connections: [grant('sqlite_inherited')] },
} = {}) {
  const user = { id: 'reader', username: 'reader', ...account(access), effective_capabilities: ['schemii:access'] };
  const personal = ['pg_personal', 'sqlite_unlisted'].map(connectionId => ({
    connectionId, product: 'schemii', userId: user.id, connectionOwnerId: user.id,
  }));
  const role = { id: 'team', ...team(kind === 'user' ? inherited : access, inheritedMember ? [user.id] : []) };
  user.role_ids = (roles ?? [role]).filter(r => r.user_ids.includes(user.id)).map(r => r.id);
  if (missingMember) (kind === 'role' ? role.user_ids : user.role_ids).push('not-in-directory');
  const view = new Control('main');
  const writes = [], reads = [];
  t.mock.method(globalThis, 'fetch', async (url, options) => {
    if (options.method === 'GET') {
      reads.push(url);
      return Response.json([latest ? latest() : kind === 'role' ? role : user]);
    }
    writes.push({ url, method: options.method, body: JSON.parse(options.body) });
    return typeof response === 'function' ? response(writes.at(-1)) : response;
  });
  editSubject({
    users: [user], roles: roles ?? [role], resources: inventory, signal: new AbortController().signal,
    actor: refreshAccess ? user.id : 'admin', refreshAccess,
    snapshots: snapshotInventory,
    dbName: g => g.connection_id, appNames: set => set.capabilities.join(', '), roleSummary: r => r.name,
    readPolicies: async () => ({
      providers: [{ path: 'zen', name: 'Zen', state: { connected: true, connections: personal } }],
      subjectPolicies: source => [
        ...(source === kind ? policies : inheritedPolicies), { ...policy, connectionId: 'sqlite_hidden' },
      ],
    }),
    editor(title, description, back, submit, save) {
      view.save = save;
      return {
        content: view,
        markDirty() {},
        tabs(tabs, initial, activate) {
          view.append(...tabs.flatMap(([, , nodes]) => nodes));
          view.ai = () => activate('ai');
          return tab => { view.active = tab; };
        },
      };
    },
  }, kind, creating ? null : kind === 'role' ? role : user);
  const input = caption => view.find(n => n.tag === 'label' && n.textContent.startsWith(caption))
    .find(n => n.tag === 'input');
  return { view, input, writes, reads };
}

// Membership additions require the selected role's exact generations to be available.
const available = {
  warnings: [],
  profiles: new Map([...snapshots, grant('sqlite_inherited')].map(({ connection_id: id }) => [
    id, { id, name: id, generation: 1, status: 'Available', available: true },
  ])),
};

async function stageRemoval(view) {
  await view.ai();
  view.find(node => node.tag === 'button' && node.textContent === 'Remove policy').onclick();
  assert.match(view.textContent, /Pending removal/);
}

const firstDataset = { ...snapshotOnly, connections: [snapshots[0]] };
const otherDataset = { ...snapshotOnly, connections: [snapshots[1]] };

for (const [change, before, after] of [
  ['a replacement snapshot', firstDataset, otherDataset],
  ['a first snapshot', pgOnly, mixed],
  ['a role rename', pgOnly, { ...pgOnly, name: 'New name' }],
  ['a removed role', firstDataset, null],
]) {
  test(`account assignments reject ${change} before applying staged policies`, async t => {
    const reviewed = { id: 'chosen', name: 'Chosen', ...before };
    const row = structuredClone({ ...reviewed, user_ids: ['other'], display_label: 'ignored' });
    const current = after && { id: reviewed.id, name: reviewed.name, ...after };
    let applied = 0;
    const { view, input, reads, writes } = openEditor(t, 'user', pgOnly, {
      roles: [row], snapshotInventory: available, policies: [policy],
      response({ body }) {
        if (body.expected_roles && !isDeepStrictEqual(body.expected_roles, [current])) return conflict();
        applied++;
        return Response.json({});
      },
    });
    input('Chosen').checked = true;
    await stageRemoval(view);
    // Even a directory object updated in place must not replace the review.
    row.name = 'Latest';
    row.connections[0].connection_id = 'sqlite_second';
    row.capabilities.length = 0;
    await assert.rejects(view.save(), { status: 409, message: /reopen|reload/i });
    assert.equal(applied, 0);
    assert.deepEqual(reads, []);
    assert.deepEqual(writes.map(write => write.body), [{
      role_ids: ['chosen'], expected_roles: [reviewed], expected: account(pgOnly),
    }]);
    assert.equal(input('Chosen').checked, true);
    assert.match(view.textContent, /Pending removal/);
  });
}

test('account creation guards all selected roles and keeps the draft after a conflict', async t => {
  const reviewed = [
    { id: 'one', name: 'One', ...firstDataset },
    { id: 'two', name: 'Two', ...pgOnly },
  ];
  const roles = [...reviewed, { id: 'three', name: 'Three', ...otherDataset }]
    .map(role => ({ ...role, user_ids: ['other'] }));
  const { view, input, writes, reads } = openEditor(t, 'user', null, {
    creating: true, roles, snapshotInventory: available, response: conflict(),
  });
  input('Display name').value = 'New account';
  input('Username').value = 'new-account';
  input('Initial password').value = 'fixture-only';
  input('One').checked = input('Two').checked = true;
  await assert.rejects(view.save(), { status: 409, message: /reopen|reload/i });
  assert.deepEqual(reads, []);
  assert.equal(writes.length, 1);
  const [{ method, body }] = writes;
  assert.equal(method, 'POST');
  assert.ok(!('expected' in body));
  assert.deepEqual(body.role_ids, ['one', 'two']);
  assert.deepEqual(body.expected_roles, reviewed);
  assert.equal(input('One').checked && input('Two').checked, true);
});

for (const [scenario, status] of [
  ['can finish offline', 200],
  ['rejects a competing rename', 409],
  ['still validates an edited role', 503],
]) {
  test(`a guarded policy retry after partial snapshot revocation ${scenario}`, async t => {
    const original = team(mixed, ['reader']);
    const remaining = { ...original, connections: [grant(pg.id), snapshots[1]] };
    let current = original, policyAttempts = 0, changes = 0;
    const { view, input, writes } = openEditor(t, 'role', mixed, {
      policies: [policy], inheritedMember: true, latest: () => ({ id: 'team', ...current }),
      response({ method, body }) {
        if (method === 'DELETE') {
          policyAttempts++;
          return Response.json({}, { status: policyAttempts === 1 ? 503 : 200 });
        }
        const { expected, ...next } = body;
        if (!isDeepStrictEqual(expected, current)) return conflict();
        // The guarded PUT compares the original role first. Only an exact
        // no-op can proceed offline without republishing the retained grant.
        if (isDeepStrictEqual(next, current)) return Response.json({ id: 'team' });
        if (changes) return Response.json({
          error: { code: 'target_backend_unavailable', message: 'Snapshots offline' },
        }, { status: 503 });
        current = next;
        changes++;
        return Response.json({ id: 'team' });
      },
    });
    input('Read Unavailable profile · …te_first').checked = false;
    await stageRemoval(view);
    await assert.rejects(view.save(), /permissions were saved.*AI changes remain/);
    assert.deepEqual(current, remaining);
    if (status === 409) {
      current = { ...current, name: 'Changed by another administrator' };
      await assert.rejects(view.save(), { status, message: /reopen|reload/i });
    } else if (status === 503) {
      input('Role name').value = 'Edited locally';
      await assert.rejects(view.save(), { status, code: 'target_backend_unavailable' });
    } else await view.save();
    assert.equal(changes, 1);
    assert.equal(policyAttempts, status === 200 ? 2 : 1);
    assert.deepEqual(writes.map(w => w.method), status === 200 ? ['PUT', 'DELETE', 'PUT', 'DELETE'] : ['PUT', 'DELETE', 'PUT']);
    assert.deepEqual(writes[0].body, { ...remaining, expected: original });
    const retry = status === 503 ? { ...remaining, name: 'Edited locally' } : remaining;
    assert.deepEqual(writes[2].body, { ...retry, expected: remaining });
    assert.equal(writes[1].body.connectionId, pg.id);
    if (status !== 200) assert.match(view.textContent, /Pending removal/);
    else assert.deepEqual(writes[3], writes[1]);
  });
}

for (const kind of ['user', 'role']) {
  const role = kind === 'role';
  const saved = rights => role ? team(rights, ['reader']) : account(rights, ['team']);
  const original = saved(pgOnly);
  const changes = [
    ['PostgreSQL revocation', saved({ ...pgOnly, connections: [], dashboards: [] })],
    ['membership removal', role ? team(pgOnly) : account(pgOnly)],
    ['first snapshot grant', saved(mixed)],
    ['dashboard scope change', saved({ ...pgOnly, dashboards: [{ ...pgOnly.dashboards[0], can_export: false }] })],
  ];
  if (!role) changes.push(['sign-in disable', { ...original, disabled: true }]);
  for (const [change, concurrent] of changes) {
    test(`${kind} save protects against a concurrent ${change} before applying AI changes`, async t => {
      // The directory at open has no direct snapshots. The competing write
      // happens at the server even if a pre-save read would still look current.
      let stored = concurrent;
      const { view, writes, reads } = openEditor(t, kind, pgOnly, {
        inheritedMember: true, inherited: pgOnly, policies: [policy],
        response({ body: { expected, ...fields } }) {
          if (expected && !isDeepStrictEqual(expected, stored)) return conflict();
          stored = { ...stored, ...fields };
          return Response.json({});
        },
      });
      await stageRemoval(view);
      await assert.rejects(view.save(), { status: 409, message: /reopen|reload/i });
      assert.deepEqual(stored, concurrent);
      assert.deepEqual(reads, []);
      assert.equal(writes.length, 1);
      assert.deepEqual(writes[0].body, role ? { ...original, expected: original } : { expected: original });
      assert.match(view.textContent, /Pending removal/);
    });
  }

  test(`${kind} retries a partial AI save against the newly saved permissions`, async t => {
    let attempts = 0;
    const { view, input, writes } = openEditor(t, kind, pgOnly, {
      policies: [policy, { ...policy, connectionId: null, connectionOwnerId: null }],
      response({ method }) {
        if (method === 'DELETE' && ++attempts === 2) return Response.json({}, { status: 503 });
        return Response.json({});
      },
    });
    input(role ? 'Role name' : 'Display name').value = 'Updated';
    input('Allow export').checked = false;
    if (!role) input('Reset password').value = 'fixture-only';
    await stageRemoval(view);
    view.find(node => node.tag === 'button' && node.textContent === 'Remove policy').onclick();
    await assert.rejects(view.save(), /permissions were saved.*AI changes remain/);
    if (!role) assert.equal(input('Reset password').value, '');
    await view.save();
    const method = role ? 'PUT' : 'PATCH';
    assert.deepEqual(writes.map(w => w.method), [method, 'DELETE', 'DELETE', method, 'DELETE']);
    const updated = { ...pgOnly, dashboards: [{ ...pgOnly.dashboards[0], can_export: false }] };
    const next = role ? { ...team(updated), name: 'Updated' } : { ...account(updated), display_name: 'Updated' };
    assert.deepEqual(writes[0].body, role ? { ...next, expected: team(pgOnly) } : {
      display_name: 'Updated', direct_access: updated, password: 'fixture-only', expected: account(pgOnly),
    });
    assert.deepEqual(writes[3].body, role ? { ...next, expected: next } : { expected: next });
    assert.deepEqual(writes.filter(w => w.method === 'DELETE').map(w => w.body.connectionId), [pg.id, null, null]);
  });

  test(`creating a ${kind} sends no expected state and guards a follow-up after AI failure`, async t => {
    const { view, input, writes } = openEditor(t, kind, pgOnly, {
      creating: true,
      response({ method, url }) {
        if (method === 'POST') return Response.json({ id: 'created' });
        if (url.includes('/ai/')) return Response.json({}, { status: 503 });
        return conflict();
      },
    });
    input(role ? 'Role name' : 'Display name').value = 'Created';
    if (!role) {
      input('Username').value = 'fixture';
      input('Initial password').value = 'fixture-only';
    }
    input('Schemii —').checked = true;
    await view.ai();
    view.find(node => node.tag === 'button' && node.textContent === 'Add AI policy').onclick();
    view.find(node => node.tag === 'button' && node.textContent === 'Stage AI policy').onclick();
    assert.match(view.textContent, /Pending addition/);
    await assert.rejects(view.save(), /permissions were saved/);
    await assert.rejects(view.save(), { status: 409, message: /reopen|reload/i });
    assert.deepEqual(writes.map(w => w.method), ['POST', 'PUT', role ? 'PUT' : 'PATCH']);
    assert.equal(writes[1].body[role ? 'roleId' : 'userId'], 'created');
    assert.ok(!('expected' in writes[0].body));
    assert.ok(!('disabled' in writes[0].body));
    assert.match(writes[2].url, /\/created$/);
    const rights = { capabilities: ['schemii:access'], ...empty };
    const expected = role ? { ...team(rights), name: 'Created' } : { ...account(rights), display_name: 'Created' };
    assert.deepEqual(writes[2].body, role ? { ...expected, expected } : { expected });
  });
}

test('an explicitly empty account still guards an unchanged save without inventory reads', async t => {
  const rights = { capabilities: [], ...empty };
  const { view, writes, reads } = openEditor(t, 'user', rights, { inherited: rights, response: conflict() });
  await assert.rejects(view.save(), { status: 409, message: /reopen|reload/i });
  assert.deepEqual(reads, []);
  assert.deepEqual(writes.map(w => w.body), [{ expected: account(rights) }]);
});

test('a PostgreSQL edit cannot overwrite a first snapshot grant added after open', async t => {
  const { view, input, writes, reads } = openEditor(t, 'user', pgOnly, {
    inherited: pgOnly, response: conflict(),
  });
  input('Allow export').checked = false;
  await assert.rejects(view.save(), { status: 409, message: /reopen|reload/i });
  assert.deepEqual(reads, []);
  assert.deepEqual(writes.map(w => w.body), [{
    expected: account(pgOnly), direct_access: { ...pgOnly, dashboards: [{ ...pgOnly.dashboards[0], can_export: false }] },
  }]);
  assert.equal(input('Allow export').checked, false);
});

for (const status of ['Disabled', 'Retired', 'Unavailable']) {
  test(`disable sends only the changed field with ${status.toLowerCase()} snapshots and reordered rights`, async t => {
    const reordered = {
      ...mixed, capabilities: [...mixed.capabilities].reverse(), connections: [...mixed.connections].reverse(),
    };
    const snapshotInventory = status === 'Unavailable' ? undefined : {
      warnings: [status],
      profiles: new Map([...available.profiles].map(([id, profile]) => [id, { ...profile, status, available: false }])),
    };
    const { view, input, reads, writes } = openEditor(t, 'user', reordered, {
      snapshotInventory, inheritedMember: true,
      response: ({ body }) => 'direct_access' in body || 'role_ids' in body
        ? Response.json({}, { status: 503 }) : Response.json({ disabled: true }),
    });
    input('Disable sign-in').checked = true;
    const verify = await view.save();
    assert.deepEqual(reads, []);
    assert.deepEqual(writes, [{
      method: 'PATCH', url: '/api/v1/admin/accounts/reader',
      body: { disabled: true, expected: account(reordered, ['team']) },
    }]);
    assert.match(verify({ users: [{ id: 'reader', ...account(mixed, ['team']), disabled: true }] }), /saved/);
  });
}

for (const kind of ['user', 'role']) {
  test(`${kind} rename and membership change keep exactly the saved snapshot grants alongside PostgreSQL`, async t => {
    const { view, input, writes, reads } = openEditor(t, kind, mixed, { snapshotInventory: available });
    const role = kind === 'role';
    input(role ? 'Role name' : 'Display name').value = 'Updated';
    const membershipInput = input(role ? 'Reader (' : 'Team');
    assert.ok(!membershipInput.disabled);
    membershipInput.checked = true;
    const verify = await view.save();
    assert.deepEqual(reads, [role ? '/api/v1/admin/roles' : '/api/v1/admin/accounts']);
    assert.deepEqual(writes, [role ? {
      url: '/api/v1/admin/roles/team', method: 'PUT',
      body: { name: 'Updated', user_ids: ['reader'], ...mixed, expected: team(mixed) },
    } : {
      url: '/api/v1/admin/accounts/reader', method: 'PATCH',
      body: {
        display_name: 'Updated', role_ids: ['team'], expected: account(mixed),
        expected_roles: [{ id: 'team', name: 'Team', ...snapshotOnly, connections: [grant('sqlite_inherited')] }],
      },
    }]);
    const saved = { id: role ? 'team' : 'reader', ...writes[0].body.expected, ...writes[0].body };
    assert.match(verify({ [role ? 'roles' : 'users']: [saved] }), /saved/);
    const databaseAccess = view.find(node => node['aria-label'] === 'SQLite snapshots');
    assert.match(databaseAccess.textContent, /2 SQLite snapshots/);
    assert.match(databaseAccess.textContent, /read-only access to the whole dataset/i);
    assert.match(databaseAccess.textContent, /unchanged/i);
    const membership = view.find(node => node['aria-label'] === (role ? 'Members & impact' : 'Access through roles'));
    assert.match(membership.textContent, /SQLite snapshot.*read-only access to the whole dataset/i);
  });

  test(`${kind} snapshot grants cannot become AI scopes or dashboard databases`, async t => {
    const { view, input } = openEditor(t, kind, mixed, { snapshotInventory: available });
    if (kind === 'user') {
      assert.ok(!input('Team').disabled);
      input('Team').checked = true;
    }
    await view.ai();
    assert.doesNotMatch(view.textContent, /…hidden|AI access unavailable/);
    const scopes = view.find(n => n['aria-label'] === 'App and database scope');
    const expected = [null, 'pg', 'pg', 'pg'];
    if (kind === 'user') expected.push('pg_personal');
    assert.deepEqual(scopes.children.map(option => JSON.parse(option.value)[2]), expected);
    const databases = view.find(n => n['aria-label'] === 'Database connection for Sales');
    assert.deepEqual(databases.children.map(option => option.textContent), [
      'Choose an authorized connection', 'Schemii-owned · Books',
    ]);
  });

  test(`${kind} keeps unlisted and inherited grants unless explicitly revoked`, async t => {
    const { view, input, writes } = openEditor(t, kind, mixed, { inheritedMember: true });
    const role = kind === 'role';
    const membership = input(role ? 'Reader (' : 'Team');
    assert.equal(membership.checked, true);
    assert.ok(!membership.disabled);
    await view.ai();
    const scopes = view.find(n => n['aria-label'] === 'App and database scope');
    assert.deepEqual(scopes.children.map(option => JSON.parse(option.value)[2]),
      role ? [null, 'pg', 'pg', 'pg'] : [null, 'pg', 'pg', 'pg', 'pg_personal']);
    assert.doesNotMatch(view.textContent, /…hidden|AI access unavailable/);
    const first = input('Read Unavailable profile · …te_first');
    assert.equal(first.checked, true);
    first.checked = false;
    await view.save();
    const { body } = writes[0];
    assert.deepEqual(body.expected, role ? team(mixed, ['reader']) : account(mixed, ['team']));
    if (role) assert.deepEqual(body.user_ids, ['reader']);
    else assert.ok(!('role_ids' in body));
    const saved = body.direct_access ?? body;
    assert.deepEqual(saved.connections, [grant(pg.id), snapshots[1]]);
    assert.deepEqual(saved.capabilities, mixed.capabilities);
    assert.deepEqual(saved.dashboards, mixed.dashboards);
  });

  test(`${kind} refuses to replace an unrepresented membership`, async t => {
    const { view, writes } = openEditor(t, kind, mixed, { missingMember: true });
    await assert.rejects(view.save(), /memberships.*Reload/);
    assert.equal(view.active, kind === 'role' ? 'members' : 'access');
    assert.deepEqual(writes, []);
  });

  test(`${kind} cannot remove Schemii access while keeping SQLite grants`, async t => {
    const { view, input, writes } = openEditor(t, kind, mixed);
    input('Schemii —').checked = false;
    await assert.rejects(view.save(), /Keep Schemii access.*same role or direct access set.*clear the SQLite grants/);
    assert.equal(view.active, kind === 'role' ? 'permissions' : 'access');
    assert.deepEqual(writes, []);
    input('Schemii —').checked = true;
    await view.save();
    const { body } = writes[0];
    if (kind === 'user') assert.deepEqual(body, { expected: account(mixed) });
    else assert.deepEqual(body.connections, mixed.connections);
  });
}

for (const [kind, status, code, editRights] of [
  ['role', 409, 'snapshot_stale'],
  ['user', 503, 'target_backend_unavailable'],
  ['user', 503, 'target_backend_unavailable', true],
]) {
  const draft = editRights ? 'grant draft' : 'draft';
  test(`${code} leaves the ${kind} ${draft} intact without retrying a reduced grant set`, async t => {
    const response = Response.json({ error: { code, message: 'Unavailable' } }, { status });
    const { view, input, writes } = openEditor(t, kind, snapshotOnly, { inventory: empty, response });
    const name = input(kind === 'role' ? 'Role name' : 'Display name');
    name.value = 'New name';
    if (editRights) input('Schemoo —').checked = true;
    await assert.rejects(view.save(), { code, status });
    assert.equal(name.value, 'New name');
    assert.match(view.textContent, /operator.*restore.*clear their grants.*revoke access/);
    assert.match(view.textContent, /Reload editor/);
    assert.equal(input('Read Unavailable profile').checked, true);
    assert.equal(writes.length, 1);
    const { body } = writes[0];
    if (kind === 'role') assert.deepEqual(body.connections, snapshots);
    else assert.deepEqual(body, {
      display_name: 'New name', expected: account(snapshotOnly),
      ...(editRights && { direct_access: { ...snapshotOnly, capabilities: ['schemii:access', 'schemoo:access'] } }),
    });
  });
}

const secondReport = { ...report, id: 'weekly', name: 'Weekly' };
const reordered = {
  capabilities: [...mixed.capabilities].reverse(),
  connections: [...mixed.connections].reverse(),
  dashboards: [{ ...mixed.dashboards[0], dashboard_id: secondReport.id, can_drill: true }, ...mixed.dashboards],
};
const offline = ({ body }) => body.direct_access
  ? Response.json({ error: { code: 'target_backend_unavailable', message: 'Snapshots offline' } }, { status: 503 })
  : Response.json({});
const unrelated = { id: 'reports', name: 'Reports', user_ids: ['reader'], ...empty, capabilities: ['schemer:access'] };

test('a membership edit guards only additions and leaves disabled direct and inherited grants alone', async t => {
  const added = { id: 'books', name: 'Books team', ...pgOnly };
  const roles = [
    { id: 'retained', name: 'Retained', user_ids: ['reader'], ...firstDataset },
    unrelated,
    structuredClone({ ...added, user_ids: ['other'] }),
  ];
  const { view, input, writes } = openEditor(t, 'user', mixed, { roles, response: offline });
  input('Reports').checked = false;
  input('Books team').checked = true;
  roles[2].dashboards[0].can_export = false;
  await view.save();
  assert.deepEqual(writes, [{
    url: '/api/v1/admin/accounts/reader', method: 'PATCH',
    body: {
      expected: account(mixed, ['retained', 'reports']), role_ids: ['retained', 'books'], expected_roles: [added],
    },
  }]);
});

for (const [name, access, inventory] of [
  ['SQLite only', snapshotOnly, empty],
  ['mixed', mixed, resources],
  ['reordered mixed grants', reordered, { connections: [pg], dashboards: [report, secondReport] }],
]) {
  test(`disabling sign-in during a snapshot outage preserves ${name} and existing memberships`, async t => {
    const { view, input, writes } = openEditor(t, 'user', access, { inventory, roles: [unrelated], response: offline });
    input('Disable sign-in').checked = true;
    await view.save();
    assert.deepEqual(writes, [{
      url: '/api/v1/admin/accounts/reader', method: 'PATCH', body: { disabled: true, expected: account(access, ['reports']) },
    }]);
  });

  test(`removing a role during a snapshot outage preserves ${name}`, async t => {
    const { view, input, writes } = openEditor(t, 'user', access, { inventory, roles: [unrelated], response: offline });
    input('Reports').checked = false;
    await view.save();
    assert.deepEqual(writes, [{
      url: '/api/v1/admin/accounts/reader', method: 'PATCH', body: { role_ids: [], expected: account(access, ['reports']) },
    }]);
  });
}

test('PostgreSQL grants and dashboards stay editable independently of saved snapshots', () => {
  for (const retained of [[], snapshots]) {
    const access = { ...mixed, connections: [grant(pg.id), ...retained] };
    const editor = accessEditor(access, resources);
    assert.deepEqual(editor.values(), access);
    editor.profiles[0].input.checked = false;
    assert.throws(editor.values, /authorized connection/);
    editor.dashboards[0].enabled.input.checked = false;
    assert.deepEqual(editor.values(), { capabilities: mixed.capabilities, connections: retained, dashboards: [] });
  }
});

test('omitted optional PostgreSQL and dashboard rights stay off during an offline disable', async t => {
  const saved = {
    ...mixed, connections: [{ connection_id: pg.id, owner_id: POOL }, ...snapshots],
    dashboards: [{ dashboard_id: report.id, owner_id: report.owner_id, connection_id: pg.id, connection_owner_id: POOL }],
  };
  const { view, input, writes } = openEditor(t, 'user', saved, { response: offline });
  input('Disable sign-in').checked = true;
  await view.save();
  const rights = {
    ...mixed, connections: [{ ...grant(pg.id), allow_authoring: false }, ...snapshots],
    dashboards: [{ ...mixed.dashboards[0], can_export: false }],
  };
  assert.deepEqual(writes.map(write => write.body), [{ disabled: true, expected: account(rights) }]);
});

for (const [caption, group, right] of [
  ['Use in Schemii', 'connections', 'allow_authoring'],
  ['Allow export', 'dashboards', 'can_export'],
  ['Allow drill-through', 'dashboards', 'can_drill'],
]) {
  test(`changing only ${right} sends the complete direct grant set without republishing memberships`, async t => {
    const { view, input, writes } = openEditor(t, 'user', mixed, { roles: [unrelated] });
    const changed = structuredClone(mixed);
    changed[group][0][right] = !mixed[group][0][right];
    input(caption).checked = changed[group][0][right];
    await view.save();
    assert.deepEqual(writes, [{
      url: '/api/v1/admin/accounts/reader', method: 'PATCH', body: { direct_access: changed, expected: account(mixed, ['reports']) },
    }]);
  });
}

test('rebinding a dashboard is a direct change even when both databases were already granted', async t => {
  const inventory = { ...resources, connections: [pg, { ...pg, id: 'archive', name: 'Archive' }] };
  const access = { ...mixed, connections: [grant(pg.id), grant('archive'), ...snapshots] };
  const { view, writes } = openEditor(t, 'user', access, { inventory });
  view.find(node => node['aria-label'] === 'Database connection for Sales').value = '1';
  await view.save();
  const dashboards = [{ ...mixed.dashboards[0], connection_id: 'archive' }];
  assert.deepEqual(writes[0].body, { direct_access: { ...access, dashboards }, expected: account(access) });
});

test('a same-size role swap and grant edit are saved once even if the account refresh fails', async t => {
  const roles = [unrelated, { ...unrelated, id: 'sales', name: 'Sales team', user_ids: [], capabilities: ['schemii:access'] }];
  let refreshes = 0;
  const { view, input, writes } = openEditor(t, 'user', snapshotOnly, {
    roles, refreshAccess: async () => { if (!refreshes++) throw new Error('refresh failed'); },
    inheritedPolicies: [{ ...policy, connectionId: null, connectionOwnerId: null }],
  });
  input('Reports').checked = false;
  input('Sales team').checked = true;
  input('Schemoo —').checked = true;
  await view.ai();
  assert.match(view.textContent, /Active after save · Source: role Sales team · Pending role assignment/);
  await assert.rejects(view.save(), /Permissions saved.*refresh failed/);
  assert.match(view.textContent, /Active · Source: role Sales team/);
  assert.doesNotMatch(view.textContent, /Pending role assignment/);
  await view.save();
  const changed = { ...snapshotOnly, capabilities: ['schemii:access', 'schemoo:access'] };
  assert.deepEqual(writes.map(write => write.body), [
    {
      expected: account(snapshotOnly, ['reports']), role_ids: ['sales'], direct_access: changed,
      expected_roles: [{ id: 'sales', name: 'Sales team', ...empty, capabilities: ['schemii:access'] }],
    },
    { expected: account(changed, ['sales']) },
  ]);
});

test('creating an account still submits both access sets', async t => {
  const { view, input, writes } = openEditor(t, 'user', null, {
    creating: true, response: () => Response.json({ id: 'new-reader' }),
  });
  input('Display name').value = 'New reader';
  input('Username').value = 'new-reader';
  input('Initial password').value = 'fixture-only';
  await view.save();
  assert.deepEqual(writes, [{
    url: '/api/v1/admin/accounts', method: 'POST',
    body: {
      username: 'new-reader', display_name: 'New reader', password: 'fixture-only', is_admin: false,
      role_ids: [], direct_access: { capabilities: [], connections: [], dashboards: [] },
    },
  }]);
});

test('legacy removal still requires confirmation and cannot remove managed snapshots', async t => {
  const legacy = { ...grant('pg_private'), owner_id: 'other' };
  const { view, input, writes } = openEditor(t, 'role', { ...mixed, connections: [...mixed.connections, legacy] });
  await assert.rejects(view.save(), /confirm removal/);
  assert.deepEqual(writes, []);
  input('Remove these inactive legacy grants').checked = true;
  await view.save();
  assert.deepEqual(writes[0].body.connections, mixed.connections);
});

test('an incomplete PostgreSQL inventory or malformed snapshot blocks a mixed replacement', () => {
  assert.throws(accessEditor(mixed, empty).values, /PostgreSQL profile is missing.*Reload/);
  assert.throws(accessEditor(mixed, { ...resources, dashboards: [] }).values, /grants are missing.*Reload/);
  const duplicate = { ...mixed, connections: [...mixed.connections, snapshots[0]] };
  assert.throws(accessEditor(duplicate, resources).values, /duplicated.*Reload/);
  const malformed = { ...mixed, connections: [grant(pg.id), { ...snapshots[0], allow_authoring: false }] };
  assert.throws(accessEditor(malformed, resources).values, /admin API/);
});

test('a reserved snapshot ID cannot be preselected or used through a dashboard', () => {
  const selectedConnection = { ...pg, id: snapshots[0].connection_id };
  const inventory = { ...resources, connections: [pg, selectedConnection] };
  const editor = accessEditor(null, inventory, { selectedConnection });
  assert.deepEqual(editor.profiles.map(p => p.connection), [pg]);
  assert.deepEqual(editor.values().connections, []);
  const invalid = { ...mixed, dashboards: [{ ...mixed.dashboards[0], connection_id: selectedConnection.id }] };
  assert.throws(accessEditor(invalid, inventory).values, /admin API/);
  assert.ok(roleAiScopes(invalid).every(scope => !scope.connectionId || scope.connectionId === pg.id));
});
