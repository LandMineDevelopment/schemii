import assert from 'node:assert/strict';
import test from 'node:test';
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

function openEditor(t, kind, access, inventory = resources, response = Response.json({})) {
  const user = { id: 'reader', username: 'reader', display_name: 'Reader', direct_access: access };
  const inherited = { ...snapshotOnly, connections: [grant('sqlite_inherited')] };
  const personal = ['pg_personal', 'sqlite_unlisted'].map(connectionId => ({
    connectionId, product: 'schemii', userId: user.id, connectionOwnerId: user.id,
  }));
  const role = { id: 'team', name: 'Team', user_ids: [], ...(kind === 'user' ? inherited : access) };
  const view = new Control('main');
  const writes = [];
  t.mock.method(globalThis, 'fetch', async (url, options) => {
    writes.push({ url, method: options.method, body: JSON.parse(options.body) });
    return response;
  });
  editSubject({
    users: [user], roles: [role], resources: inventory, signal: new AbortController().signal,
    dbName: g => g.connection_id, appNames: set => set.capabilities.join(', '), roleSummary: r => r.name,
    readPolicies: async () => ({
      providers: [{ path: 'zen', name: 'Zen', state: { connected: true, connections: personal } }],
      subjectPolicies: () => [],
    }),
    editor(title, description, back, submit, save) {
      view.save = save;
      return {
        content: view,
        tabs(tabs, initial, activate) {
          view.append(...tabs.flatMap(([, , nodes]) => nodes));
          view.ai = () => activate('ai');
          return tab => { view.active = tab; };
        },
      };
    },
  }, kind, kind === 'role' ? role : user);
  const input = caption => view.find(n => n.tag === 'label' && n.textContent.startsWith(caption))
    .find(n => n.tag === 'input');
  return { view, input, writes };
}

for (const kind of ['user', 'role']) {
  test(`${kind} rename and membership change keep exactly the saved snapshot grants alongside PostgreSQL`, async t => {
    const { view, input, writes } = openEditor(t, kind, mixed);
    const role = kind === 'role';
    input(role ? 'Role name' : 'Display name').value = 'Updated';
    input(role ? 'Reader (' : 'Team').checked = true;
    await view.save();
    assert.deepEqual(writes, [role ? {
      url: '/api/v1/admin/roles/team', method: 'PUT', body: { name: 'Updated', user_ids: ['reader'], ...mixed },
    } : {
      url: '/api/v1/admin/accounts/reader', method: 'PATCH',
      body: { display_name: 'Updated', disabled: false, is_admin: false, role_ids: ['team'], direct_access: mixed },
    }]);
    const databaseAccess = view.find(node => node['aria-label'] === 'Database access');
    assert.match(databaseAccess.textContent, /2 SQLite snapshots/);
    assert.match(databaseAccess.textContent, /read-only access to the whole dataset/i);
    assert.match(databaseAccess.textContent, /unchanged/i);
    const membership = view.find(node => node['aria-label'] === (role ? 'Members & impact' : 'Access through roles'));
    assert.match(membership.textContent, /SQLite snapshot.*read-only access to the whole dataset/i);
  });

  test(`${kind} snapshot grants cannot become AI scopes or dashboard databases`, async t => {
    const { view, input } = openEditor(t, kind, mixed);
    if (kind === 'user') input('Team').checked = true;
    await view.ai();
    const scopes = view.find(n => n['aria-label'] === 'App and database scope');
    const expected = [null, 'pg', 'pg', 'pg'];
    if (kind === 'user') expected.push('pg_personal');
    assert.deepEqual(scopes.children.map(option => JSON.parse(option.value)[2]), expected);
    const databases = view.find(n => n['aria-label'] === 'Database connection for Sales');
    assert.deepEqual(databases.children.map(option => option.textContent), [
      'Choose an authorized connection', 'Schemii-owned · Books',
    ]);
  });

  test(`${kind} cannot remove Schemii access while keeping SQLite grants`, async t => {
    const { view, input, writes } = openEditor(t, kind, mixed);
    input('Schemii —').checked = false;
    await assert.rejects(view.save(), /Keep Schemii access.*admin API/);
    assert.equal(view.active, kind === 'role' ? 'permissions' : 'access');
    assert.deepEqual(writes, []);
    input('Schemii —').checked = true;
    await view.save();
    assert.deepEqual((writes[0].body.direct_access ?? writes[0].body).connections, mixed.connections);
  });
}

for (const [kind, status, code] of [['role', 409, 'snapshot_stale'], ['user', 503, 'target_backend_unavailable']]) {
  test(`${code} leaves the ${kind} draft intact without retrying a reduced grant set`, async t => {
    const response = Response.json({ error: { code, message: 'Unavailable' } }, { status });
    const { view, input, writes } = openEditor(t, kind, snapshotOnly, empty, response);
    const name = input(kind === 'role' ? 'Role name' : 'Display name');
    name.value = 'New name';
    await assert.rejects(view.save(), { code, status });
    assert.equal(name.value, 'New name');
    assert.match(view.textContent, /operator.*admin API/);
    assert.equal(writes.length, 1);
    assert.deepEqual((writes[0].body.direct_access ?? writes[0].body).connections, snapshots);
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
