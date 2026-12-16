import assert from 'node:assert/strict';
import test from 'node:test';
import {
  POOL, checkSnapshotGrants, readSnapshotInventory, registerSnapshot, removeSnapshot, snapshotLabel, testSnapshot,
} from '#common/admin-data.js';
import { accessEditor } from '#common/admin-access.js';
import { snapshotPage } from '#common/admin-snapshots.js';
import { editSubject } from '#common/admin-subjects.js';

const dataset = {
  label: 'North', snapshotId: 'snapshot_' + 'a'.repeat(32), generation: 1,
  mode: 'read_only', refreshedAt: '2026-10-01T00:00:00Z',
};
const profile = {
  name: dataset.label, snapshotId: dataset.snapshotId, mode: dataset.mode, generation: 1,
  backend: 'sqlite', id: 'sqlite_' + 'b'.repeat(32), ownership: 'schemii', ownerId: POOL, revision: 7,
};
const pg = { id: 'pg_books', name: 'Books', username: 'reader', owner_id: POOL, ownership: 'schemii' };
const resources = { connections: [pg], dashboards: [] };
const grant = { connection_id: profile.id, owner_id: POOL, allow_authoring: true };
const pgGrant = { ...grant, connection_id: pg.id, allow_authoring: false };
const access = { capabilities: ['schemii:access'], connections: [pgGrant, grant], dashboards: [] };
const signal = () => new AbortController().signal;
const problem = (status, code) => Response.json({ error: { code, message: 'Request failed' } }, { status });
const inventory = (saved, live) => async path => {
  const value = path.endsWith('/available') ? live : saved;
  return Array.isArray(value) ? Response.json({ snapshots: value }) : value();
};

test('status uses the exact dataset and generation, keeping retired and disabled registrations', async t => {
  const other = { ...dataset, snapshotId: 'snapshot_' + 'f'.repeat(32) };
  const fetch = t.mock.method(globalThis, 'fetch', inventory([profile], [other, { ...dataset, generation: 2 }]));
  const replaced = await readSnapshotInventory(signal());
  assert.equal(replaced.profiles.get(profile.id).status, 'Retired');
  assert.equal(replaced.profiles.get(profile.id).available, false);
  assert.equal(replaced.approved.length, 2);
  assert.notEqual(snapshotLabel(other), snapshotLabel(dataset));
  assert.notEqual(snapshotLabel(dataset), snapshotLabel(replaced.approved[1]));
  for (const [code, status] of [['target_backend_unavailable', 'Disabled'], ['snapshot_unavailable', 'Status unknown']]) {
    fetch.mock.mockImplementation(inventory([profile], () => problem(503, code)));
    const result = await readSnapshotInventory(signal());
    assert.equal(result.profiles.get(profile.id).status, status);
    assert.equal(result.profiles.get(profile.id).available, false);
    assert.ok(result.warnings.length);
    assert.deepEqual(result.approved, []);
  }
  fetch.mock.mockImplementation(inventory(() => problem(503), [dataset]));
  const partial = await readSnapshotInventory(signal());
  assert.equal(partial.savedLoaded, false);
  assert.deepEqual(partial.approved, []);
  fetch.mock.mockImplementation(inventory([profile], [dataset]));
  assert.equal((await readSnapshotInventory(signal())).profiles.get(profile.id).available, true);
});

test('unsafe or invalid generations cannot produce a rounded label, test, grant or registration', async t => {
  let writes = 0;
  let generation;
  t.mock.method(globalThis, 'fetch', async (url, options) => {
    if (options.method !== 'GET') writes++;
    return inventory([{ ...profile, generation }], [{ ...dataset, generation }])(url);
  });
  for (generation of [0, -1, 1.5, true, '1', Number.MAX_SAFE_INTEGER + 1, Number(2n ** 63n - 1n)]) {
    const state = await readSnapshotInventory(signal());
    assert.match(state.warnings.join(), /represented exactly/);
    assert.deepEqual(state.approved, []);
    const invalid = state.profiles.get(profile.id);
    assert.equal(invalid.generation, null);
    assert.equal(invalid.available, false);
    assert.match(snapshotLabel(invalid), /generation unavailable/);
    await assert.rejects(registerSnapshot({ ...dataset, generation }, signal()), /represented exactly/);
    await assert.rejects(testSnapshot(invalid, signal()), /Refresh/);
  }
  assert.equal(writes, 0);
});

test('only an ID and exact generation are registered, the shared test and revisioned delete use profile IDs', async t => {
  const calls = [];
  const generation = Number.MAX_SAFE_INTEGER;
  t.mock.method(globalThis, 'fetch', async (url, { method, body }) => {
    calls.push([url, method, body && JSON.parse(body)]);
    if (method === 'DELETE') return new Response(null, { status: 204 });
    if (url.endsWith('/test')) return Response.json({ ok: true, database: profile.name });
    return Response.json({ ...profile, generation });
  });
  const saved = await registerSnapshot({ ...dataset, generation, ignored: 'metadata' }, signal());
  await testSnapshot({ ...saved, available: true }, signal());
  await removeSnapshot(saved, signal());
  assert.deepEqual(calls, [
    ['/api/v1/admin/schemii-snapshots', 'POST', { snapshotId: dataset.snapshotId, generation }],
    [`/api/v1/admin/schemii-connections/${profile.id}/test`, 'POST', undefined],
    [`/api/v1/admin/schemii-snapshots/${profile.id}?expectedRevision=7`, 'DELETE', undefined],
  ]);
});

test('denied inventories, conflicts and uncertain responses never become success or trigger another write', async t => {
  const fetch = t.mock.method(globalThis, 'fetch', inventory([profile], () => problem(403)));
  await assert.rejects(readSnapshotInventory(signal()), { status: 403 });
  fetch.mock.mockImplementation(inventory(() => problem(401), []));
  await assert.rejects(readSnapshotInventory(signal()), { status: 401 });
  fetch.mock.mockImplementation(async () => problem(409, 'connection_in_use'));
  await assert.rejects(removeSnapshot(profile, signal()), { status: 409, code: 'connection_in_use' });
  fetch.mock.mockImplementation(async () => problem(409, 'snapshot_stale'));
  await assert.rejects(registerSnapshot(dataset, signal()), { code: 'snapshot_stale' });
  fetch.mock.mockImplementation(async () => Response.json({ ...profile, generation: 2 }));
  await assert.rejects(registerSnapshot(dataset, signal()), /could not be verified/);
  assert.equal(fetch.mock.callCount(), 7);
});

test('late responses on a cancelled route cannot update availability or report a successful test', async t => {
  const controller = new AbortController();
  let release;
  const gate = new Promise(resolve => { release = resolve; });
  const fetch = t.mock.method(globalThis, 'fetch', async path => {
    await gate;
    if (path.endsWith('/test')) return Response.json({ ok: true, database: profile.name });
    return inventory([profile], [dataset])(path);
  });
  const read = readSnapshotInventory(controller.signal);
  const probe = testSnapshot({ ...profile, available: true }, controller.signal);
  controller.abort();
  release();
  for (const operation of [read, probe, registerSnapshot(dataset, controller.signal), removeSnapshot(profile, controller.signal)]) {
    await assert.rejects(operation, { name: 'AbortError' });
  }
  assert.equal(fetch.mock.callCount(), 3);
});

// Minimal DOM for exercising the shared editors and their actual submit handlers.
function controls(t) {
  class Node extends EventTarget {
    constructor(tag) {
      super();
      this.tag = tag;
      this.children = [];
      this.classList = { add() {} };
      if (tag === 'template') this.content = { firstElementChild: new Node('svg') };
    }
    setAttribute(key, value) { this[key] = value; }
    append(...nodes) { this.children.push(...nodes); }
    prepend(...nodes) { this.children.unshift(...nodes); }
    replaceChildren(...nodes) { this.children = nodes; }
    get textContent() { return this.children.map(child => child.textContent ?? child).join(''); }
    set textContent(value) { this.children = [value]; }
    get length() { return this.children.length; }
    get selectedOptions() { return this.children.filter(option => option.value === this.value); }
    get text() { return this.textContent; }
    focus() {}
    find(tag, text = '') {
      if (this.tag === tag && this.textContent.includes(text)) return this;
      for (const child of this.children) {
        const found = child instanceof Node && child.find(tag, text);
        if (found) return found;
      }
    }
  }
  globalThis.Node = Node;
  globalThis.document = { createElement: tag => new Node(tag), createTextNode: text => text };
  t.after(() => { delete globalThis.document; delete globalThis.Node; });
  return new Node('main');
}

test('a grant is explicit and needs Schemii in the same set, never an inherited capability or dashboard binding', async t => {
  controls(t);
  t.mock.method(globalThis, 'fetch', inventory([profile], [dataset]));
  const snapshots = await readSnapshotInventory(signal());
  const editor = accessEditor(null, {
    connections: [pg, { ...profile, owner_id: POOL }], dashboards: [{ name: 'Report', id: 'r', owner_id: 'u' }],
  }, { snapshots, selectedConnection: profile });
  assert.deepEqual(editor.values(), { capabilities: [], connections: [], dashboards: [] });
  assert.deepEqual(editor.profiles.map(item => item.connection), [pg]);
  const item = editor.snapshots.card.find('input');
  item.checked = true;
  editor.capabilities.find(item => item.id === 'schemoo:access').input.checked = true;
  assert.throws(editor.values, /same role or direct access set/);
  editor.capabilities.find(item => item.id === 'schemii:access').input.checked = true;
  assert.deepEqual(editor.values().connections, [grant]);
  const report = editor.dashboards[0];
  report.enabled.input.checked = true;
  report.enabled.input.onchange();
  assert.doesNotMatch(report.select.textContent, /North/);
  assert.match(report.select.textContent, /Books/);
});

test('a failed inventory preserves mixed grants until explicit revocation and blocks new grants', async t => {
  controls(t);
  const fetch = t.mock.method(globalThis, 'fetch', inventory(() => problem(503), [dataset]));
  const editor = accessEditor(access, resources, { snapshots: await readSnapshotInventory(signal()) });
  assert.deepEqual(editor.values(), access);
  const card = editor.snapshots.card;
  assert.match(card.textContent, /Unavailable profile/);
  card.find('input').checked = false;
  assert.deepEqual(editor.values(), { ...access, connections: [pgGrant] });
  fetch.mock.mockImplementation(inventory([profile], []));
  const retired = accessEditor(null, resources, { snapshots: await readSnapshotInventory(signal()) });
  const input = retired.snapshots.card.find('input');
  assert.equal(input.disabled, true);
  input.checked = true;
  retired.capabilities[0].input.checked = true;
  assert.throws(retired.values, /available SQLite generation/);
});

test('saved grants are checked before replacement and verified after saving roles and direct access', () => {
  for (const kind of ['role', 'user']) {
    const row = data => [{ id: 'one', ...(kind === 'role' ? data : { direct_access: data }) }];
    checkSnapshotGrants(row(access), 'one', access, kind);
    const revoked = { ...access, connections: [pgGrant] };
    assert.throws(() => checkSnapshotGrants(row(revoked), 'one', access, kind), /access changed/);
    assert.throws(() => checkSnapshotGrants(row(access), 'one', revoked, kind), /access changed/);
    assert.throws(() => checkSnapshotGrants([], 'one', revoked, kind), /access changed/);
  }
});

function openSubject(body, kind, subject, snapshots, roles = []) {
  let save;
  const context = {
    users: [], roles, resources, snapshots, signal: signal(), actor: 'admin',
    roleSummary: role => role.name, dbName: grant => grant.connection_id, appNames: () => 'Schemii',
    editor(title, description, returnTo, label, onSave) {
      save = onSave;
      return {
        tabs(definitions) {
          for (const [, , nodes] of definitions) body.append(...nodes);
          return () => {};
        },
      };
    },
  };
  editSubject(context, kind, subject, snapshots.profiles.get(profile.id));
  return save;
}

for (const kind of ['role', 'user']) {
  test(`${kind} editor revokes a disabled snapshot without removing PG grants or bypassing legacy review`, async t => {
    const body = controls(t);
    const fetch = t.mock.method(globalThis, 'fetch', inventory([profile], () => problem(503, 'target_backend_unavailable')));
    const snapshots = await readSnapshotInventory(signal());
    const mixed = {
      ...access, connections: [...access.connections, { ...pgGrant, connection_id: 'pg_old', owner_id: 'private' }],
    };
    const role = { id: 'r', name: 'Reviewers', user_ids: [], ...mixed };
    const subject = kind === 'role' ? role : {
      id: 'u', username: 'viewer', display_name: 'Viewer', direct_access: mixed, role_ids: [], is_admin: false, disabled: false,
    };
    const path = kind === 'role' ? 'roles' : 'accounts';
    const writes = [];
    fetch.mock.mockImplementation(async (url, options) => {
      if (options.method === 'GET') return Response.json([subject]);
      writes.push([url, options.method, JSON.parse(options.body)]);
      return Response.json({ id: subject.id });
    });
    const save = openSubject(body, kind, subject, snapshots, [role]);
    if (kind === 'user') assert.equal(body.find('label', 'Reviewers').find('input').disabled, true);
    const choice = body.find('label', 'Read North').find('input');
    assert.equal(choice.checked, true);
    assert.equal(choice.disabled, false);
    choice.checked = false;
    await assert.rejects(save(), /legacy database grants/);
    assert.equal(writes.length, 0);
    body.find('label', 'Remove these inactive legacy grants').find('input').checked = true;
    const verify = await save();
    const [url, method, payload] = writes[0];
    assert.equal(url, `/api/v1/admin/${path}/${subject.id}`);
    assert.equal(method, kind === 'role' ? 'PUT' : 'PATCH');
    assert.deepEqual(payload.expected, kind === 'role' ? { name: 'Reviewers', user_ids: [], ...mixed } : {
      display_name: 'Viewer', direct_access: mixed, role_ids: [], is_admin: false, disabled: false,
    });
    assert.deepEqual((payload.direct_access || payload).connections, [pgGrant]);
    const key = kind === 'role' ? 'roles' : 'users';
    assert.throws(() => verify({ [key]: [subject] }), /access changed/);
    assert.match(verify({ [key]: [{ ...subject, ...payload }] }), /saved/);
  });
}

test('the picker requires an explicit choice and confirmation, then verifies that exact registration', async t => {
  const body = controls(t);
  const other = { ...dataset, label: 'South', snapshotId: 'snapshot_' + 'c'.repeat(32), generation: 2 };
  const fetch = t.mock.method(globalThis, 'fetch', inventory([], [dataset, other]));
  const snapshots = await readSnapshotInventory(signal());
  let confirm;
  snapshotPage({
    body, snapshots, signal: signal(), page() {},
    saveSnapshot(options, operation) { confirm = operation; },
  });
  const select = body.find('select');
  const register = body.find('button', 'Register snapshot');
  assert.equal(register.disabled, true);
  select.value = '1';
  select.onchange();
  assert.equal(register.disabled, false);
  register.onclick();
  assert.equal(fetch.mock.callCount(), 2);
  const created = { ...profile, snapshotId: other.snapshotId, name: other.label, generation: 2 };
  fetch.mock.mockImplementation(async () => Response.json(created));
  const result = await confirm();
  assert.deepEqual(JSON.parse(fetch.mock.calls.at(-1).arguments[1].body), { snapshotId: other.snapshotId, generation: 2 });
  assert.equal(result.route, `databases/snapshots/${created.id}`);
  assert.throws(() => result.message({ snapshots }), /verify registration/);
  assert.match(result.message({ snapshots: { profiles: new Map([[created.id, created]]) } }), /registered/);
});

test('an in-use retired profile permits grant review, then only the unused profile can be removed', async t => {
  const body = controls(t);
  t.mock.method(globalThis, 'fetch', inventory([profile], []));
  const snapshots = await readSnapshotInventory(signal());
  const context = {
    body, snapshots, signal: signal(), page() {}, users: [{ id: 'u', direct_access: access }], roles: [],
  };
  snapshotPage(context, profile.id);
  assert.ok(body.find('button', 'Edit user'));
  assert.equal(body.find('button', 'Test connection'), undefined);
  assert.equal(body.find('button', 'Review access'), undefined);
  assert.equal(body.find('button', 'Remove profile').disabled, true);
  body.replaceChildren();
  snapshotPage({ ...context, users: [] }, profile.id);
  assert.equal(body.find('button', 'Remove profile').disabled, false);
});

for (const kind of ['role', 'user']) {
  test(`${kind} grants require an explicit choice and refuse replay when the approved generation changes`, async t => {
    const body = controls(t);
    const fetch = t.mock.method(globalThis, 'fetch', inventory([profile], [dataset]));
    const snapshots = await readSnapshotInventory(signal());
    const original = { capabilities: [], connections: [pgGrant], dashboards: [] };
    const subject = kind === 'role'
      ? { ...original, id: 'r', name: 'Readers', user_ids: [] }
      : { direct_access: original, id: 'u', display_name: 'Viewer', username: 'viewer', disabled: false,
          is_admin: false, role_ids: [] };
    const writes = [];
    fetch.mock.mockImplementation(async (url, options) => {
      if (options.method === 'GET') return Response.json([subject]);
      writes.push(JSON.parse(options.body));
      return problem(409, 'snapshot_stale');
    });
    const save = openSubject(body, kind, subject, snapshots);
    const read = body.find('label', 'Read North').find('input');
    const schemii = body.find('label', 'Schemii —').find('input');
    assert.equal(read.checked, false);
    read.checked = true;
    assert.equal(schemii.checked, false);
    await assert.rejects(save(), /same role or direct access set/);
    assert.equal(writes.length, 0);
    schemii.checked = true;
    await assert.rejects(save(), { code: 'snapshot_stale' });
    assert.deepEqual(writes[0].expected, kind === 'role' ? { name: 'Readers', user_ids: [], ...original } : {
      display_name: 'Viewer', direct_access: original, role_ids: [], is_admin: false, disabled: false,
    });
    assert.deepEqual((writes[0].direct_access || writes[0]).connections, [pgGrant, grant]);
    assert.match(body.textContent, /Availability changed/);
    await assert.rejects(save(), /available SQLite generation/);
    assert.equal(writes.length, 1);
  });
}

test('an optional inventory retry leaves pending PostgreSQL changes intact', async t => {
  controls(t);
  const fetch = t.mock.method(globalThis, 'fetch', inventory(() => problem(503), []));
  const editor = accessEditor(null, resources, { loadSnapshots: () => readSnapshotInventory(signal()) });
  const choose = editor.snapshots.card.find('button', 'Choose SQLite');
  assert.equal(fetch.mock.callCount(), 0);
  editor.profiles[0].input.checked = true;
  await choose.onclick();
  assert.match(choose.textContent, /Retry/);
  fetch.mock.mockImplementation(inventory([profile], [dataset]));
  await choose.onclick();
  assert.match(editor.snapshots.card.textContent, /Read North/);
  assert.deepEqual(editor.values().connections, [pgGrant]);
});
