import { requestJson } from './http.js';

export const POOL = 'user_schemii_connection_pool';
export const PROVIDERS = [
  { path: 'shared-codex', name: 'Shared Codex' },
  { path: 'zen', name: 'OpenCode Zen' },
];

export function readAdmin(path, signal) {
  return requestJson(`/api/v1/admin/${path}`, { signal });
}

const denied = error => error.status === 401 || error.status === 403;

// Only descriptive labels are optional. Never mistake failed inventory
// reads for empty permissions, a zero database count or permission to stay.
async function optionalInventory(path, signal) {
  try {
    return await readAdmin(path, signal);
  } catch (error) {
    if (signal?.aborted || denied(error)) throw error;
    return undefined;
  }
}

// Both providers include the same profile inventory.
export async function readLegacyProfiles(signal) {
  return (await optionalInventory('ai/zen', signal))?.connections || [];
}

// One owner for the workspace lifetime. Track only unsettled writes,
// never a catalog or access decision from a previous visit.
export function createProviderAccess(leaveAdministration) {
  const writes = new Map();
  async function write(path, method, body, message) {
    if (writes.has(path)) throw new Error('A connection change is already in progress.');
    const operation = requestJson(`/api/v1/admin/ai/${path}/credential`, { method, body })
      .then(() => message);
    writes.set(path, operation);
    try {
      return await operation;
    } catch (error) {
      if (denied(error)) leaveAdministration(error.status);
      throw error;
    } finally {
      writes.delete(path);
    }
  }
  async function read(path, signal) {
    const pending = writes.get(path);
    // A failed write can have an uncertain outcome. Read the actual state.
    if (pending) await pending.catch(error => {
      if (denied(error)) throw error;
    });
    signal.throwIfAborted();
    try {
      return await readAdmin(`ai/${path}`, signal);
    } catch (error) {
      if (!signal.aborted && denied(error)) leaveAdministration(error.status);
      throw error;
    }
  }
  return { write, read, pending: path => writes.get(path) };
}

export async function readPolicies(signal, access) {
  const providers = await Promise.all(PROVIDERS.map(async provider => ({
    ...provider, state: await access.read(provider.path, signal),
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
      return { roles, managed: await optionalInventory('schemii-connections', signal) };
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
