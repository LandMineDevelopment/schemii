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

export const managedGrants = access => (access?.connections || []).filter(grant => grant.owner_id === POOL);
export const permissions = {
  allow_authoring: 'App tools',
  allow_analytics: 'Analytics',
  allow_ai: 'AI',
  allow_row_updates: 'Edit existing rows',
  allow_schema_changes: 'Review schema',
  allow_schema_apply: 'Apply schema',
  allow_import: 'Import data',
  allow_ai_write: 'AI schema apply',
};
export const canAssign = source => source?.available === true && source.actions.includes('assign_role');

export function grantSummary(grant) {
  const rights = Object.entries(permissions).filter(([key]) => grant[key]).map(([, label]) => label);
  if (!grant.allow_authoring) rights.unshift('Dashboards only');
  return rights.join(' · ');
}

export function missingProfileLabel(id, sources) {
  return `${sources ? 'Unavailable profile' : 'Profile status unknown'} · …${id.slice(-8)}`;
}

export function sourceLabel({ profile, mode, generation, available }) {
  const type = mode === 'server' ? profile.username : mode === 'read_write' ? 'Working copy'
    : generation ? `Read-only · generation ${generation}` : 'Read-only';
  return [profile.name, type, `…${profile.id.slice(-8)}`, available === false && 'Unavailable'].filter(Boolean).join(' · ');
}

// Copy only grant fields, never credentials or derived rights.
function editableAccess(access) {
  return {
    capabilities: [...access.capabilities],
    // Match the API defaults so an omitted off switch is not a new grant edit.
    connections: access.connections.map(grant => ({
      connection_id: grant.connection_id, owner_id: grant.owner_id,
      ...Object.fromEntries(Object.keys(permissions).map(key => [key, grant[key] ?? false])),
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

const sameAccess = (a, b) => ['capabilities', 'connections', 'dashboards'].every(key => sameSet(a[key], b[key]));

// A strict reduction is safe offline. The server still checks the exact
// previous rights under the writer lock. Renaming a role is a regular save.
export function needsGrantCheck(previous, next) {
  if (!next) return false;
  if (!previous) return true;
  const names = role => ['user_ids', 'capabilities'].flatMap(key =>
    (role[key] || []).map(value => JSON.stringify([key, value])));
  const rights = role => {
    const result = new Set(names(role));
    for (const key of ['connections', 'dashboards']) {
      for (const grant of role[key]) {
        const identity = Object.values(grant).filter(value => typeof value === 'string');
        result.add(JSON.stringify([key, ...identity]));
        for (const [flag, value] of Object.entries(grant)) {
          if (value === true) result.add(JSON.stringify([flag, ...identity]));
        }
      }
    }
    return result;
  };
  const before = rights(previous);
  const after = rights(next);
  return [...after].some(right => !before.has(right))
    || (after.size === before.size && previous.name !== next.name);
}

export function accountPatch(expected, next) {
  const patch = { expected };
  for (const key of ['display_name', 'is_admin', 'disabled']) {
    if (next[key] !== expected[key]) patch[key] = next[key];
  }
  if (!sameSet(expected.role_ids, next.role_ids)) patch.role_ids = next.role_ids;
  if (!sameAccess(expected.direct_access, next.direct_access)) patch.direct_access = next.direct_access;
  return patch;
}

export function accountGrantChecks(previous, patch) {
  const checks = [...(patch.expected_roles || [])];
  // A smaller direct grant can accompany an account-wide increase in access.
  const activation = (previous?.disabled && patch.disabled === false)
    || (patch.is_admin && !previous?.is_admin) || checks.length > 0;
  if (patch.direct_access && (activation || needsGrantCheck(previous?.direct_access, patch.direct_access))) {
    checks.push(patch.direct_access);
  }
  return checks;
}

export function checkSavedSubject(records, id, expected, kind) {
  const record = records.find(item => item.id === id);
  const saved = record && editableSubject(kind, record);
  // accountPatch always carries expected. Any additional field is a change.
  const matches = saved && (kind === 'role'
    ? saved.name === expected.name && sameSet(saved.user_ids, expected.user_ids) && sameAccess(saved, expected)
    : Object.keys(accountPatch(expected, saved)).length === 1);
  if (!matches) throw new Error(`The saved ${kind} changed. Reopen the record to review its current details and permissions.`);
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
  if (!isProfile(profile, !!profile?.writableId) || !profile.available) {
    throw new Error('Refresh to check this profile before testing.');
  }
  signal.throwIfAborted();
  const result = await requestJson(`/api/v1/admin/schemii-connections/${profile.id}/test`, { method: 'POST', signal });
  signal.throwIfAborted();
  if (result?.ok !== true || result.database !== (profile.writableId || profile.snapshotId)) {
    throw new Error('Couldn’t verify this SQLite profile.');
  }
}

// A failed inventory cannot grant access or stand in for saved permissions.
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

async function readSources(signal) {
  const data = await optionalInventory('schemii-connections/discovery', signal);
  if (!Array.isArray(data?.connections)) return;
  const sources = new Map();
  for (const source of data.connections) {
    const profile = source?.profile;
    if (profile?.ownerId !== POOL || profile.ownership !== 'schemii' || typeof profile.id !== 'string' || !profile.id ||
        !['server', 'read_only', 'read_write'].includes(source.mode) || !Array.isArray(source.actions) ||
        sources.has(profile.id)) return;
    sources.set(profile.id, source);
  }
  return sources;
}

// A new route always gets a fresh view of membership, access and revisions.
// Only permission editors need the full dashboard inventory.
export async function readSection(tab, id, mode, signal) {
  const read = path => readAdmin(path, signal);
  if (tab === 'users' || tab === 'roles') {
    const needUsers = tab === 'users' ? id !== 'new' : !!id;
    const [users, roles, resources, sources] = await Promise.all([
      needUsers ? read('accounts') : undefined,
      tab === 'roles' && id === 'new' ? undefined : read('roles'),
      id ? optionalInventory('resources', signal) : undefined,
      id || tab === 'roles' ? readSources(signal) : undefined,
    ]);
    return { users, roles, resources, sources };
  }
  if (tab !== 'databases' || id === 'new') return {};
  if (id === 'snapshots' || id === 'working-copies') {
    const [inventory, roles, users, sources] = await Promise.all([
      readSQLiteInventory(id, signal), mode ? read('roles') : undefined, mode ? read('accounts') : undefined,
      mode ? readSources(signal) : undefined,
    ]);
    return { inventory, roles, users, sources };
  }
  if (id && mode === 'edit') return { profile: await read(`schemii-connections/${encodeURIComponent(decodeURIComponent(id))}`) };
  const [managed, roles, users, sources] = await Promise.all([
    read('schemii-connections'), read('roles'), id ? read('accounts') : undefined, id ? readSources(signal) : undefined,
  ]);
  return { managed, roles, users, sources };
}
