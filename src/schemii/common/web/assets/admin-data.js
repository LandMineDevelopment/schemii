import { requestJson } from './http.js';

export const POOL = 'user_schemii_connection_pool';
export const PROVIDERS = [
  { path: 'shared-codex', name: 'Shared Codex' },
  { path: 'zen', name: 'OpenCode Zen' },
];

export function readAdmin(path, signal) {
  return requestJson(`/api/v1/admin/${path}`, { signal });
}

// Both provider endpoints include the same profile inventory. A missing
// legacy label must not block an account edit or imply an empty AI policy.
export async function readLegacyProfiles(signal) {
  try {
    const state = await readAdmin('ai/zen', signal);
    return state.connections || [];
  } catch (error) {
    if (signal.aborted || error.status === 401 || error.status === 403) throw error;
    return [];
  }
}

export async function readPolicies(signal) {
  const providers = await Promise.all(PROVIDERS.map(async provider => ({
    ...provider, state: await readAdmin(`ai/${provider.path}`, signal),
  })));
  const bySubject = { role: new Map(), user: new Map() };
  for (const { path, state } of providers) {
    for (const [kind, grants] of [['user', state.grants], ['role', state.roleGrants]]) {
      const index = bySubject[kind];
      for (const grant of grants || []) {
        const id = grant[`${kind}Id`];
        if (!index.has(id)) index.set(id, []);
        index.get(id).push({ ...grant, path });
      }
    }
  }
  return { providers, subjectPolicies: (kind, id) => bySubject[kind].get(id) || [] };
}

export function rolesByUser(roles) {
  const index = new Map();
  for (const role of roles) {
    for (const id of role.user_ids) {
      if (!index.has(id)) index.set(id, []);
      index.get(id).push(role);
    }
  }
  return index;
}

// A new route always gets a fresh view of membership, access and revisions.
// Only permission editors need the full dashboard inventory.
export async function readSection(tab, id, mode, signal) {
  const read = path => readAdmin(path, signal);
  if (tab === 'roles' && !id) {
    const roles = await read('roles');
    if (roles.some(role => role.connections.some(grant => grant.owner_id === POOL))) {
      return { roles, managed: await read('schemii-connections') };
    }
    return { roles };
  }
  if (tab === 'users' || tab === 'roles') {
    const [users, roles, resources] = await Promise.all([
      tab === 'users' && id === 'new' ? undefined : read('accounts'),
      tab === 'roles' && id === 'new' ? undefined : read('roles'),
      id ? read('resources') : undefined,
    ]);
    return { users, roles, resources };
  }
  if (tab !== 'databases' || id === 'new') return {};
  if (id && mode === 'edit') return { profile: await read(`schemii-connections/${encodeURIComponent(decodeURIComponent(id))}`) };
  const [managed, roles, users] = await Promise.all([
    read('schemii-connections'), read('roles'), id ? read('accounts') : undefined,
  ]);
  return { managed, roles, users };
}
