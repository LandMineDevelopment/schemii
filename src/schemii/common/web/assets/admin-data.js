import { requestJson } from './http.js';

export const POOL = 'user_schemii_connection_pool';
export const PROVIDERS = [
  { path: 'shared-codex', name: 'Shared Codex' },
  { path: 'zen', name: 'OpenCode Zen' },
];

export function readAdmin(path, signal) {
  return requestJson(`/api/v1/admin/${path}`, { signal });
}

export const denied = error => error.status === 401 || error.status === 403;

// The server reserves these prefixes even when a SQLite backend is disabled.
export const isSnapshot = id => id?.startsWith('sqlite_');
export const isWorkingCopy = id => id?.startsWith('work_');
export const isSQLite = id => isSnapshot(id) || isWorkingCopy(id);
export const sqliteGrants = (access, matches = isSQLite) => (access?.connections || []).filter(
  grant => grant.owner_id === POOL && matches(grant.connection_id),
);
export const workingPermission = grant => grant.allow_row_updates === true ? 'Browse and edit existing rows' : 'Browse only';

// Copy only grant fields, never credentials or derived rights.
function editableAccess(access) {
  return {
    capabilities: [...access.capabilities],
    // Match the API defaults so an omitted off switch is not a new grant edit.
    connections: access.connections.map(({ connection_id, owner_id, allow_authoring = false, allow_row_updates = false }) => ({
      connection_id, owner_id, allow_authoring, ...(isWorkingCopy(connection_id) && { allow_row_updates }),
    })),
    dashboards: access.dashboards.map(({
      dashboard_id, owner_id, connection_id, connection_owner_id, can_export = false, can_drill = false,
    }) => ({ dashboard_id, owner_id, connection_id, connection_owner_id, can_export, can_drill })),
  };
}

// An account assignment depends on what this role grants, independently
// of who else is a member. Keep the values presented when the editor opened.
export function reviewedRole(role) {
  return { id: role.id, name: role.name, ...editableAccess(role) };
}

export function editableSubject(kind, record) {
  return kind === 'role' ? { name: record.name, user_ids: [...record.user_ids], ...editableAccess(record) } : {
    display_name: record.display_name, is_admin: record.is_admin, disabled: record.disabled,
    role_ids: [...record.role_ids], direct_access: editableAccess(record.direct_access),
  };
}

// Projected grants have a fixed field order. Directory and control order
// can differ, so compare whole grants as unordered sets without sorting the UI.
function sameSet(left, right) {
  const keys = items => items.map(item => JSON.stringify(item)).sort();
  if (left.length !== right.length) return false;
  const sorted = keys(right);
  return keys(left).every((key, i) => key === sorted[i]);
}

export function accountPatch(expected, next) {
  const patch = { expected };
  for (const key of ['display_name', 'is_admin', 'disabled']) {
    if (next[key] !== expected[key]) patch[key] = next[key];
  }
  if (!sameSet(expected.role_ids, next.role_ids)) patch.role_ids = next.role_ids;
  if (['capabilities', 'connections', 'dashboards'].some(key =>
    !sameSet(expected.direct_access[key], next.direct_access[key]),
  )) patch.direct_access = next.direct_access;
  return patch;
}

// Role and direct access writes replace the whole set. Check that a stale
// form won't restore revoked access or discard a newly added grant.
export function checkSQLiteGrants(records, id, expected, kind) {
  const record = records.find(item => item.id === id);
  const saved = kind === 'role' ? record : record?.direct_access;
  const grants = access => sqliteGrants(access).map(g => [g.connection_id, g.allow_authoring, g.allow_row_updates ?? false]);
  if (!saved || !sameSet(grants(saved), grants(expected)) ||
      saved.capabilities.includes('schemii:access') !== expected.capabilities.includes('schemii:access')) {
    throw new Error('SQLite access changed. Reopen the record and review the saved grants.');
  }
}

const safeNumber = value => Number.isSafeInteger(value) && value > 0;
const unsafeGeneration = 'A generation cannot be represented exactly. Ask the operator for a generation between 1 and 9,007,199,254,740,991.';
const validLabel = value => typeof value === 'string' && value.trim() &&
  !/[\\/:\p{Cc}]/u.test(value.normalize('NFKC'));
const validDataset = (item, working) => working
  ? typeof item?.writableId === 'string' && /^writable_[0-9a-f]{32}$/.test(item.writableId) &&
    item.snapshotId === undefined && item.generation === undefined
  : item?.mode === 'read_only' && item.writableId === undefined &&
    typeof item.snapshotId === 'string' && /^snapshot_[0-9a-f]{32}$/.test(item.snapshotId);
const isProfile = (item, working) => validDataset(item, working) && typeof item.id === 'string' &&
  (working ? /^work_[0-9a-f]{32}$/ : /^sqlite_[0-9a-f]{32}$/).test(item.id) &&
  item.backend === 'sqlite' && item.ownership === 'schemii' && item.ownerId === POOL && safeNumber(item.revision);

async function sqliteList(kind, available, signal) {
  const working = kind === 'working-copies';
  try {
    const result = await readAdmin(`schemii-${kind}${available ? '/available' : ''}`, signal);
    signal?.throwIfAborted();
    const items = working ? result?.workingCopies : result?.snapshots;
    if (!Array.isArray(items) || !items.every(item => available
      ? validDataset(item, working) && validLabel(item.label)
      : isProfile(item, working) && validLabel(item.name))) throw new Error('Invalid SQLite inventory');
    return { items };
  } catch (error) {
    if (signal?.aborted || denied(error)) throw error;
    if (available && (error.code === 'target_backend_unavailable' || error.code === 'sqlite_unavailable')) {
      const feature = working ? 'working copies' : 'snapshots';
      return { disabled: true, error: `Ask the operator to enable SQLite ${feature} for this installation.` };
    }
    return { error: available ? 'Couldn’t check approved datasets. Refresh to check availability.'
      : 'Couldn’t load registered profiles. Refresh before granting or registering a dataset.' };
  }
}

export const sameDataset = (a, b) => a.writableId
  ? a.writableId === b.writableId
  : safeNumber(a.generation) && a.snapshotId === b.snapshotId && a.generation === b.generation;

// Saved references and the live registry have independent lifetimes. Never
// infer availability from a label, or substitute a newer generation.
export async function readSQLiteInventory(kind, signal) {
  const working = kind === 'working-copies';
  const [saved, live] = await Promise.all([sqliteList(kind, false, signal), sqliteList(kind, true, signal)]);
  signal?.throwIfAborted();
  const warnings = [saved.error, live.error].filter(Boolean);
  const approved = (live.items || []).filter(item => working || safeNumber(item.generation));
  if (!working && [...(saved.items || []), ...(live.items || [])].some(item => !safeNumber(item.generation))) {
    warnings.push(unsafeGeneration);
  }
  const profiles = new Map();
  for (const item of saved.items || []) {
    const available = approved.some(dataset => sameDataset(dataset, item));
    const status = !working && !safeNumber(item.generation) ? 'Unsupported generation' : live.disabled ? 'Disabled'
      : !live.items ? 'Status unknown' : available ? 'Available' : working ? 'Unavailable' : 'Retired';
    const profile = { ...item, status, available };
    if (!working && !safeNumber(item.generation)) profile.generation = null;
    profiles.set(item.id, profile);
  }
  return { profiles, warnings, approved: saved.items ? approved : [], savedLoaded: !!saved.items };
}

export function sqliteLabel(profile) {
  if (profile.writableId) {
    const id = profile.id || profile.writableId;
    return `${profile.name || profile.label} · ${profile.id ? 'profile' : 'copy'} …${id.slice(-8)}`;
  }
  const generation = safeNumber(profile.generation) ? `generation ${profile.generation}` : 'generation unavailable';
  return `${profile.name || profile.label} · ${generation} · …${(profile.id || profile.snapshotId).slice(-8)}`;
}

export async function registerSQLite(kind, dataset, signal) {
  const working = kind === 'working-copies';
  if (!validDataset(dataset, working)) throw new Error('Choose an approved dataset.');
  if (!working && !safeNumber(dataset.generation)) throw new Error(unsafeGeneration);
  const { writableId, snapshotId, generation } = dataset;
  signal.throwIfAborted();
  const profile = await requestJson(`/api/v1/admin/schemii-${kind}`, {
    method: 'POST', body: working ? { writableId } : { snapshotId, generation }, signal,
  });
  signal.throwIfAborted();
  if (!isProfile(profile, working) || !sameDataset(dataset, profile)) {
    throw new Error('Registration could not be verified. Refresh the profiles before trying again.');
  }
  return profile;
}

export async function removeSQLite(kind, profile, signal) {
  if (!isProfile(profile, kind === 'working-copies')) throw new Error('Refresh the profile before removing it.');
  signal.throwIfAborted();
  await requestJson(`/api/v1/admin/schemii-${kind}/${profile.id}?expectedRevision=${profile.revision}`, {
    method: 'DELETE', signal,
  });
  signal.throwIfAborted();
}

export async function testSQLite(profile, signal) {
  if (!isProfile(profile, isWorkingCopy(profile?.id)) || !profile.available) {
    throw new Error('Refresh to check this profile before testing.');
  }
  signal.throwIfAborted();
  const result = await requestJson(`/api/v1/admin/schemii-connections/${profile.id}/test`, { method: 'POST', signal });
  signal.throwIfAborted();
  if (result?.ok !== true || result.database !== profile.name) throw new Error('Couldn’t verify this SQLite profile.');
}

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

// Only read the inventories needed for saved grants or the selected profile.
// The other pickers load on demand, independently of backend availability.
async function readGrantProfiles(sets, selected, signal) {
  const needed = matches => matches(selected) || sets.some(access => sqliteGrants(access, matches).length);
  const [snapshots, workingCopies] = await Promise.all([
    needed(isSnapshot) ? readSQLiteInventory('snapshots', signal) : undefined,
    needed(isWorkingCopy) ? readSQLiteInventory('working-copies', signal) : undefined,
  ]);
  return { snapshots, workingCopies };
}

// A new route always gets a fresh view of membership, access and revisions.
// Only permission editors need the full dashboard inventory.
export async function readSection(tab, id, mode, signal) {
  const read = path => readAdmin(path, signal);
  if (tab === 'roles' && !id) {
    const roles = await read('roles');
    const postgres = roles.some(role => role.connections.some(g => g.owner_id === POOL && !isSQLite(g.connection_id)));
    const [managed, sqlite] = await Promise.all([
      postgres && optionalInventory('schemii-connections', signal), readGrantProfiles(roles, null, signal),
    ]);
    return { roles, ...(postgres && { managed }), ...sqlite };
  }
  if (tab === 'users' || tab === 'roles') {
    const [users, roles, resources] = await Promise.all([
      tab === 'users' && id === 'new' ? undefined : read('accounts'),
      tab === 'roles' && id === 'new' ? undefined : read('roles'),
      id ? read('resources') : undefined,
    ]);
    if (id) {
      const user = tab === 'users' && users?.find(item => encodeURIComponent(item.id) === id);
      const visible = tab === 'roles' ? roles?.filter(item => encodeURIComponent(item.id) === id) : roles;
      const sqlite = await readGrantProfiles([user?.direct_access, ...(visible || [])], mode, signal);
      return { users, roles, resources, ...sqlite };
    }
    return { users, roles, resources };
  }
  if (tab !== 'databases' || id === 'new') return {};
  if (id === 'snapshots' || id === 'working-copies') {
    const [inventory, roles, users] = await Promise.all([
      readSQLiteInventory(id, signal), mode ? read('roles') : undefined, mode ? read('accounts') : undefined,
    ]);
    return { inventory, roles, users };
  }
  if (id && mode === 'edit') return { profile: await read(`schemii-connections/${encodeURIComponent(decodeURIComponent(id))}`) };
  const [managed, roles, users] = await Promise.all([
    read('schemii-connections'), read('roles'), id ? read('accounts') : undefined,
  ]);
  return { managed, roles, users };
}
