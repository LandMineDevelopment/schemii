import { element as el } from './dom.js';
import { POOL } from './admin-data.js';
import { scopeIdentity } from './admin-policy.js';
import { check, label } from './accounts-controls.js';

const AI_PRODUCTS = [
  ['schemii', 'Schemii'],
  ['schemoo', 'Schemoo'],
  ['schemer', 'Schemer'],
];
const ACCESS_CAPABILITIES = [
  ['schemii:access', 'Schemii — schema design and SQL'],
  ['schemoo:access', 'Schemoo — semantic models'],
  ['schemer:access', 'Schemer — view granted dashboards'],
  ['schemer:author', 'Schemer — create and edit dashboards'],
];
// The server reserves this prefix even when the snapshot registry is disabled.
export const isSnapshotId = id => id?.startsWith('sqlite_');
export const isSnapshotGrant = grant => grant.owner_id === POOL && isSnapshotId(grant.connection_id);

export function directAccess(user) {
  return user?.direct_access || { capabilities: [], connections: [], dashboards: [] };
}

// The editor uses inventory order. Match the rights in each grant independently of row order.
export function sameAccess(saved, draft) {
  function sameItems(before, after, key) {
    if (before.length !== after.length) return false;
    const remaining = new Set(before.map(key));
    return after.every(item => remaining.delete(key(item)));
  }
  return sameItems(saved.capabilities, draft.capabilities, id => id) &&
    sameItems(saved.connections, draft.connections, grant => JSON.stringify([
      grant.owner_id, grant.connection_id, grant.allow_authoring ?? false,
    ])) &&
    sameItems(saved.dashboards, draft.dashboards, grant => JSON.stringify([
      grant.owner_id, grant.dashboard_id, grant.connection_owner_id, grant.connection_id,
      grant.can_export ?? false, grant.can_drill ?? false,
    ]));
}

// A collapsed native select cannot wrap a long option label.
export function wrappingChoice(caption, select) {
  const value = el('span', { attrs: { 'aria-hidden': 'true' } });
  const sync = () => { value.textContent = select.selectedOptions[0]?.text || ''; };
  select.addEventListener('change', sync);
  return { node: label(caption, el('span', { className: 'admin-choice' }, [select, value])), sync };
}
export function accessEditor(access, resources, { selectedConnection = null } = {}) {
  const current = access || { capabilities: [], connections: [], dashboards: [] };
  const capabilities = ACCESS_CAPABILITIES.map(([id, label]) => ({
    id,
    ...check(label, current.capabilities.includes(id)),
  }));
  // Saves replace the entire grant set, but /admin/resources only lists PostgreSQL.
  const managed = resources.connections.filter(
    connection => connection.ownership === 'schemii' && !isSnapshotId(connection.id),
  );
  const key = (owner, id) => JSON.stringify([owner, id]);
  const byProfile = new Map(current.connections.map(grant => [key(grant.owner_id, grant.connection_id), grant]));
  const byDashboard = new Map(current.dashboards.map(grant => [key(grant.owner_id, grant.dashboard_id), grant]));
  const profileIndex = new Map(managed.map((connection, i) => [key(connection.owner_id, connection.id), i]));
  const unlisted = current.connections.filter(grant =>
    grant.owner_id === POOL && !profileIndex.has(key(grant.owner_id, grant.connection_id)),
  );
  const snapshots = unlisted.filter(isSnapshotGrant);
  const profiles = managed.map((connection) => {
    const grant = byProfile.get(key(connection.owner_id, connection.id));
    const preselected = !access && selectedConnection?.id === connection.id;
    const enabled = check(`${connection.name || connection.database} · ${connection.username}`, !!grant || preselected);
    const authoring = check('Use in Schemii and Schemoo tools or Schemer editing', grant?.allow_authoring);
    const options = el('div', { className: 'account-editor', hidden: !grant && !preselected }, [
      authoring.node,
      el('p', { text: 'Enable for tool use, including read-only profiles. PostgreSQL still controls data access.' }),
    ]);
    enabled.input.onchange = () => {
      options.hidden = !enabled.input.checked;
    };
    return {
      connection,
      input: enabled.input,
      authoring,
      node: el('div', { className: 'account-grant' }, [enabled.node, options]),
    };
  });
  const dashboards = resources.dashboards.map((dashboard) => {
    const saved = byDashboard.get(key(dashboard.owner_id, dashboard.id));
    const index = saved && profileIndex.get(key(saved.connection_owner_id, saved.connection_id));
    const grant = index === undefined ? null : saved;
    const enabled = check(dashboard.name || dashboard.id, !!grant);
    const exp = check('Allow export', grant?.can_export),
      drill = check('Allow drill-through', grant?.can_drill);
    const select = el('select', { attrs: { 'aria-label': `Database connection for ${dashboard.name || dashboard.id}` } });
    const connectionField = wrappingChoice('Run using', select);
    // Unassigned dashboards do not need a hidden copy of the entire database list.
    function populate() {
      if (select.length) return;
      select.append(el('option', { text: 'Choose an authorized connection', attrs: { value: '' } }));
      managed.forEach((connection, i) =>
        select.append(el('option', {
          text: `Schemii-owned · ${connection.name || connection.id}`, attrs: { value: String(i) },
        })),
      );
      if (grant) select.value = String(index);
      connectionField.sync();
    }
    if (grant) populate();
    const options = el('div', { className: 'account-editor', hidden: !grant }, [
      connectionField.node,
      exp.node,
      drill.node,
    ]);
    enabled.input.onchange = () => {
      if (enabled.input.checked) populate();
      options.hidden = !enabled.input.checked;
    };
    return {
      dashboard,
      enabled,
      select,
      exp,
      drill,
      node: el('div', { className: 'account-grant' }, [enabled.node, options]),
    };
  });
  function values() {
    const selected = new Set(profiles.filter(profile => profile.input.checked).map(profile => profile.connection));
    const chosenCapabilities = capabilities
      .filter((capability) => capability.input.checked)
      .map((capability) => capability.id);
    if (snapshots.length && !chosenCapabilities.includes('schemii:access')) {
      throw new Error('Keep Schemii access enabled here or remove the SQLite grants through the admin API first.');
    }
    if (snapshots.length && snapshots.length !== unlisted.length) {
      throw new Error('A saved PostgreSQL profile is missing. Reload the editor or review the grants through the admin API.');
    }
    if (snapshots.some(grant => grant.allow_authoring !== true) ||
        current.dashboards.some(grant => isSnapshotId(grant.connection_id))) {
      throw new Error('This editor cannot preserve these SQLite permissions. Review them through the admin API before saving.');
    }
    if (chosenCapabilities.includes('schemer:author') && !chosenCapabilities.includes('schemer:access')) {
      throw new Error('Schemer editing requires Schemer access in the same access set.');
    }
    if (
      profiles.some((profile) => profile.input.checked && profile.authoring.input.checked) &&
      !['schemii:access', 'schemoo:access', 'schemer:author'].some((capability) => chosenCapabilities.includes(capability))
    ) {
      throw new Error('Enable an app capability in this access set before allowing database tool use.');
    }
    const chosenDashboards = dashboards
      .filter((item) => item.enabled.input.checked)
      .map((item) => {
        const connection = item.select.value === '' ? null : managed[Number(item.select.value)];
        if (!connection || !selected.has(connection))
          throw new Error(`Select an authorized connection for “${item.dashboard.name || item.dashboard.id}”.`);
        return {
          dashboard_id: item.dashboard.id,
          owner_id: item.dashboard.owner_id,
          connection_id: connection.id,
          connection_owner_id: connection.owner_id,
          can_export: item.exp.input.checked,
          can_drill: item.drill.input.checked,
        };
      });
    if (chosenDashboards.length && !chosenCapabilities.includes('schemer:access')) {
      throw new Error('Shared dashboards require Schemer access in the same access set.');
    }
    return {
      capabilities: chosenCapabilities,
      connections: profiles
        .filter((profile) => profile.input.checked)
        .map((profile) => ({
          connection_id: profile.connection.id,
          owner_id: profile.connection.owner_id,
          allow_authoring: profile.authoring.input.checked,
        }))
        .concat(snapshots),
      dashboards: chosenDashboards,
    };
  }
  return { capabilities, profiles, dashboards, snapshots, values };
}
export function roleAiScopes(role) {
  if (!role) return [];
  const scopes = new Map();
  const add = (product, connectionOwnerId, connectionId) => {
    if (isSnapshotId(connectionId)) return;
    const scope = { product, connectionOwnerId, connectionId };
    scopes.set(scopeIdentity(scope), scope);
  };
  for (const [product] of AI_PRODUCTS) {
    if (!role.capabilities.includes(`${product}:access`)) continue;
    if (product === 'schemii') add(product, null, null);
    for (const grant of role.connections) {
      if (
        grant.owner_id === POOL &&
        grant.allow_authoring &&
        (product !== 'schemer' || role.capabilities.includes('schemer:author'))
      ) {
        add(product, grant.owner_id, grant.connection_id);
      }
    }
    if (product === 'schemer')
      for (const grant of role.dashboards) {
        if (grant.connection_owner_id === POOL)
          add(product, grant.connection_owner_id, grant.connection_id);
      }
  }
  return [...scopes.values()];
}
export function aiScopeLabel(scope, resources) {
  const app = AI_PRODUCTS.find(([id]) => id === scope.product)?.[1] || scope.product;
  if (scope.connectionId === null) return `${app} · no database`;
  const profile = resources.connections.find(
    (connection) => connection.id === scope.connectionId && connection.owner_id === scope.connectionOwnerId,
  );
  return `${app} · ${
    profile?.name || profile?.database || `Unavailable database · …${String(scope.connectionId || '').slice(-6)}`
  }`;
}
