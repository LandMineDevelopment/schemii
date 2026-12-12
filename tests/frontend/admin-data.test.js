import test from 'node:test';
import assert from 'node:assert/strict';
import { readLegacyProfiles, readPolicies, readSection, rolesByUser } from '#common/admin-data.js';
import { currentAccount } from '#common/accounts-session.js';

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
  await assert.rejects(readPolicies(signal), { status: 503 });
  status = 403;
  await assert.rejects(readLegacyProfiles(signal), { status: 403 });
  status = 200;
  assert.deepEqual(await readLegacyProfiles(signal), [{ name: 'Old login' }]);
});
