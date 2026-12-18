import test from 'node:test';
import assert from 'node:assert/strict';
import {
  POOL, accountPatch, createProviderAccess, editableSubject, readLegacyProfiles, readPolicies, readSection, rolesByUser,
} from '#common/admin-data.js';
import { currentAccount } from '#common/accounts-session.js';

test('subject comparisons copy only editable fields and preserve unordered grants and memberships', () => {
  const rights = {
    capabilities: ['schemii:access', 'schemer:access'],
    connections: ['pg_a', 'pg_b'].map(connection_id => ({ owner_id: POOL, connection_id, allow_authoring: true })),
    dashboards: ['pg_a', 'pg_b'].map(connection_id => ({
      dashboard_id: 'sales', owner_id: connection_id, connection_id, connection_owner_id: POOL,
      can_export: false, can_drill: true,
    })),
  };
  const user = { display_name: 'Viewer', disabled: true, is_admin: false, role_ids: ['b', 'a'], direct_access: rights };
  const other = { id: 'id', username: 'viewer', effective_capabilities: ['other'], audit: [], password: 'omitted' };
  const record = structuredClone({ ...user, ...other });
  record.direct_access.connections[0].credentialStored = true;
  record.direct_access.dashboards[0].label = 'Sales';
  const expected = editableSubject('user', record);
  const role = { name: 'Team', user_ids: ['z', 'a'], ...rights };
  assert.deepEqual(editableSubject('role', { ...other, ...role }), role);
  record.role_ids.reverse();
  for (const list of Object.values(record.direct_access)) list.reverse();
  const reordered = editableSubject('user', record);
  assert.deepEqual(accountPatch(expected, reordered), { expected: user });
  record.direct_access.dashboards[0].connection_owner_id = 'different';
  record.direct_access.connections[0].allow_authoring = false;
  assert.deepEqual(expected, user);
  const changed = editableSubject('user', record);
  assert.deepEqual(accountPatch(expected, changed), { expected, direct_access: changed.direct_access });
  assert.deepEqual(accountPatch(expected, { ...reordered, role_ids: [], disabled: false, is_admin: true }),
    { expected, role_ids: [], disabled: false, is_admin: true });
});

test('administration reads only the active view and preserves membership order', async t => {
  const paths = [];
  const roles = [{ user_ids: ['b', 'a'], connections: [] }, { user_ids: ['a'], connections: [] }];
  t.mock.method(globalThis, 'fetch', async path => {
    paths.push(path.replace('/api/v1/admin/', ''));
    return Response.json(path.endsWith('/roles') ? roles : []);
  });
  const users = await readSection('users');
  assert.deepEqual(paths.splice(0), ['accounts', 'roles']);
  assert.deepEqual(rolesByUser(users.roles).get('a'), roles);
  await readSection('diagnostics');
  await readSection('databases', 'new');
  assert.deepEqual(paths, []);
  await readSection('roles');
  assert.deepEqual(paths.splice(0), ['roles']);
  await readSection('roles', 'new');
  assert.deepEqual(paths.splice(0), ['accounts', 'resources']);
  await readSection('users', 'a');
  assert.deepEqual(paths, ['accounts', 'roles', 'resources']);
});

test('identity reads share only an in-flight request, including after a denial', async t => {
  let reads = 0;
  t.mock.method(globalThis, 'fetch', async () =>
    ++reads === 1 ? Response.json({}, { status: 401 }) : Response.json({ is_admin: reads === 2 }));
  const first = currentAccount();
  assert.equal(first, currentAccount());
  await assert.rejects(first, { status: 401 });
  assert.equal((await currentAccount()).is_admin, true);
  assert.equal((await currentAccount()).is_admin, false);
});

test('legacy profile labels are optional while AI policies and authorization are required', async t => {
  const { signal } = new AbortController();
  let status = 503;
  t.mock.method(globalThis, 'fetch', async path => Response.json(
    { connections: [{ name: 'Old login' }] }, { status: path.endsWith('/zen') ? status : 200 },
  ));
  assert.deepEqual(await readLegacyProfiles(signal), []);
  await assert.rejects(readPolicies(signal, createProviderAccess(assert.fail)), { status: 503 });
  status = 403;
  await assert.rejects(readLegacyProfiles(signal), { status: 403 });
  status = 200;
  assert.deepEqual(await readLegacyProfiles(signal), [{ name: 'Old login' }]);
});

test('Roles tolerates missing labels but never swallows denied access or a failed database directory', async t => {
  const { signal } = new AbortController();
  const roles = [{ name: 'Readers', connections: [{ owner_id: POOL, connection_id: 'db' }] }];
  let status = 503;
  t.mock.method(globalThis, 'fetch', async path => path.endsWith('/roles')
    ? Response.json(roles) : Response.json({}, { status }));
  const directory = () => readSection('roles', null, null, signal);
  assert.deepEqual(await directory(), { roles, managed: undefined });
  await assert.rejects(readSection('databases', null, null, signal), { status: 503 });
  for (status of [401, 403]) {
    await assert.rejects(directory(), { status });
    await assert.rejects(readLegacyProfiles(signal), { status });
  }
});

test('only active policy reads resume after a credential change', async t => {
  const access = createProviderAccess(assert.fail);
  const previous = new AbortController();
  const active = new AbortController();
  const reads = [];
  let release;
  const gate = new Promise(resolve => { release = resolve; });
  t.mock.method(globalThis, 'fetch', async path => {
    if (path.endsWith('/credential')) return gate;
    reads.push(path.split('/').at(-1));
    return Response.json({});
  });
  const write = access.write('shared-codex', 'PUT', {}, 'Saved');
  const stale = access.read('shared-codex', previous.signal);
  previous.abort();
  const fresh = readPolicies(active.signal, access);
  await assert.rejects(access.write('shared-codex', 'DELETE'), /already in progress/);
  assert.deepEqual(reads, ['zen']);
  release(Response.json({}));
  await write;
  await assert.rejects(stale, { name: 'AbortError' });
  await fresh;
  assert.deepEqual(reads, ['zen', 'shared-codex']);
  assert.equal(access.pending('shared-codex'), undefined);
});

test('snapshot inventory is opt-in, and stays separate from PG resources and provider reads', async t => {
  const paths = [];
  const role = { id: 'r', connections: [{ owner_id: POOL, connection_id: 'pg_a' }] };
  const users = [{ id: 'u', direct_access: { connections: [] } }];
  const resources = { connections: [], dashboards: [] };
  const data = {
    roles: [role], accounts: users, resources, 'schemii-connections': { connections: [] },
    'schemii-snapshots': { snapshots: [] }, 'schemii-snapshots/available': { snapshots: [] },
  };
  t.mock.method(globalThis, 'fetch', async url => {
    const path = url.replace('/api/v1/admin/', '');
    paths.push(path);
    return Response.json(data[path]);
  });
  const inventory = ['schemii-snapshots', 'schemii-snapshots/available'];
  await readSection('databases');
  assert.deepEqual(paths.splice(0), ['schemii-connections', 'roles']);
  await readSection('databases', 'snapshots');
  assert.deepEqual(paths.splice(0), inventory);
  await readSection('databases', 'snapshots', 'sqlite_a');
  assert.deepEqual(paths.splice(0), [...inventory, 'roles', 'accounts']);
  await readSection('roles', 'r');
  assert.deepEqual(paths.splice(0), ['accounts', 'roles', 'resources']);
  users[0].direct_access.connections.push({ owner_id: POOL, connection_id: 'sqlite_a' });
  await readSection('users');
  assert.deepEqual(paths.splice(0), ['accounts', 'roles']);
  const editor = await readSection('users', 'u');
  assert.deepEqual(paths.splice(0), ['accounts', 'roles', 'resources', ...inventory]);
  assert.deepEqual(editor.resources, resources);
  role.connections.push({ owner_id: POOL, connection_id: 'sqlite_b' });
  await readSection('roles');
  assert.deepEqual(paths.splice(0), ['roles', 'schemii-connections', ...inventory]);
  role.connections.shift();
  await readSection('roles');
  assert.deepEqual(paths.splice(0), ['roles', ...inventory]);
  await readSection('roles', 'new', 'sqlite_a');
  assert.deepEqual(paths.splice(0), ['accounts', 'resources', ...inventory]);
});
