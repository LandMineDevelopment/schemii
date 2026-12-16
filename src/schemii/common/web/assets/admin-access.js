import { element as el } from './dom.js';
import { scopeIdentity } from './admin-policy.js';
import { button, check, label } from './accounts-controls.js';
import { searchList, section } from './admin-components.js';
import { POOL, isSnapshot, snapshotGrants, snapshotLabel } from './admin-data.js';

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
export const snapshotHelp = 'Enable Schemii in the same role or direct access set. Each checked snapshot grants read-only access to the whole dataset. Changes, models, dashboards and AI are unavailable for snapshots.';

function snapshotEditor(current, { snapshots, selectedConnection, loadSnapshots, reload }) {
  const saved = new Map(snapshotGrants(current).map(grant => [grant.connection_id, grant]));
  const card = section('SQLite snapshots', snapshotHelp);
  if (saved.size) card.append(el('p', {
    text: `${saved.size} SQLite snapshot${saved.size === 1 ? '' : 's'} saved. Grants stay unchanged unless you clear or add a selection.`,
  }));
  const list = el('div', { className: 'account-list' });
  const status = el('p', { className: 'admin-snapshot-status', attrs: { role: 'status', tabindex: '-1' } });
  const choose = button('Choose SQLite snapshots', async () => {
    choose.disabled = true;
    status.textContent = 'Checking snapshots…';
    try {
      const inventory = await loadSnapshots();
      if (!inventory) return;
      show(inventory);
      if (document.activeElement === document.body || document.activeElement === choose) status.focus();
    } catch (error) {
      status.textContent = error.message;
      choose.disabled = false;
    }
  });
  card.append(status, list, choose);
  let items = [];
  function show(inventory) {
    // A failed inventory must never turn an existing grant into a deletion.
    const ids = new Set([...saved.keys(), ...inventory.profiles.keys()]);
    items = [...ids].map(id => {
      const profile = inventory.profiles.get(id);
      const grant = saved.get(id);
      const name = profile ? snapshotLabel(profile) : `Unavailable profile · …${id.slice(-8)}`;
      const choice = check(`Read ${name}`, !!grant);
      choice.input.disabled = !grant && !profile?.available;
      const details = [profile?.status || 'Status unknown', grant && 'Clear to revoke on save'];
      const hint = el('small', { text: details.filter(Boolean).join(' · ') });
      const node = el('div', { className: 'account-grant' }, [choice.node, hint]);
      return { id, profile, grant, node, hint, input: choice.input };
    });
    items.sort((a, b) => Number(b.id === selectedConnection?.id) - Number(a.id === selectedConnection?.id));
    const selected = items.find(item => item.id === selectedConnection?.id);
    if (selected) selected.node.prepend(el('strong', { text: 'Review this snapshot' }));
    const rows = items.map(item => item.node);
    list.replaceChildren(...(rows.length > 5 ? [searchList('snapshots', rows)] : rows));
    status.textContent = inventory.warnings.join(' ') || (items.length
      ? 'Only checked profiles are shared.' : 'No snapshots registered. Choose SQLite snapshots in Databases to register one.');
    choose.hidden = !inventory.warnings.length;
    choose.disabled = false;
    choose.textContent = 'Retry snapshot inventory';
    if (snapshots || items.length) choose.onclick = reload;
  }
  if (snapshots) show(snapshots);
  else if (saved.size) show({ profiles: new Map(), warnings: ['Refresh to check saved snapshots.'] });
  function invalidate() {
    status.textContent = 'Availability changed. Reload to review the current snapshots. Ask the operator to restore unavailable datasets or clear their grants here to revoke access.';
    for (const item of items) {
      item.hint.textContent = item.grant ? 'Status unknown · Clear to revoke on save' : 'Refresh required';
      if (item.grant) continue;
      item.profile = null;
      item.input.disabled = !item.input.checked;
      item.input.onchange = () => { item.input.disabled = !item.input.checked; };
    }
    choose.hidden = false;
    choose.textContent = 'Reload editor';
    choose.onclick = reload;
  }
  function values(capabilities) {
    return items.filter(item => item.input.checked).map(({ profile, id, grant }) => {
      if (!capabilities.includes('schemii:access')) {
        throw new Error('Keep Schemii access enabled in the same role or direct access set, or clear the SQLite grants to revoke them.');
      }
      if (grant && grant.allow_authoring !== true) {
        throw new Error('This SQLite grant is invalid. Clear it to revoke access or review it through the admin API.');
      }
      if (grant) return grant;
      if (!profile?.available) throw new Error('Refresh and select an available SQLite generation.');
      // The API calls permission to use a database in app tools allow_authoring.
      // For SQLite this authorizes only whole-dataset reads.
      return { connection_id: id, owner_id: POOL, allow_authoring: true };
    });
  }
  return { card, values, invalidate };
}

export function accessEditor(access, resources, options = {}) {
  const { selectedConnection } = options;
  const current = access || { capabilities: [], connections: [], dashboards: [] };
  const snapshots = snapshotEditor(current, options);
  const capabilities = ACCESS_CAPABILITIES.map(([id, label]) => ({
    id,
    ...check(label, current.capabilities.includes(id)),
  }));
  // Saves replace the entire grant set, but /admin/resources only lists PostgreSQL.
  const managed = resources.connections.filter(c => c.ownership === 'schemii' && !isSnapshot(c.id));
  const key = (owner, id) => JSON.stringify([owner, id]);
  const byProfile = new Map(current.connections.map(grant => [key(grant.owner_id, grant.connection_id), grant]));
  const byDashboard = new Map(current.dashboards.map(grant => [key(grant.owner_id, grant.dashboard_id), grant]));
  const profileIndex = new Map(managed.map((connection, i) => [key(connection.owner_id, connection.id), i]));
  const missingProfile = current.connections.some(grant =>
    grant.owner_id === POOL && !isSnapshot(grant.connection_id) && !profileIndex.has(key(grant.owner_id, grant.connection_id)),
  );
  const dashboardKeys = new Set(resources.dashboards.map(dashboard => key(dashboard.owner_id, dashboard.id)));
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
    const grant = byDashboard.get(key(dashboard.owner_id, dashboard.id));
    const index = grant && profileIndex.get(key(grant.connection_owner_id, grant.connection_id));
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
      if (index !== undefined) select.value = String(index);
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
    if (missingProfile) {
      throw new Error('A saved PostgreSQL profile is missing. Reload the editor or review the grants through the admin API.');
    }
    if (current.dashboards.some(grant => isSnapshot(grant.connection_id))) {
      throw new Error('A dashboard cannot use a SQLite snapshot. Review the binding through the admin API before saving.');
    }
    if (byProfile.size !== current.connections.length || byDashboard.size !== current.dashboards.length ||
        [...byDashboard.keys()].some(key => !dashboardKeys.has(key))) {
      throw new Error('Some saved grants are missing or duplicated. Reload the editor or review them through the admin API.');
    }
    const chosenSnapshots = snapshots.values(chosenCapabilities);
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
      connections: [
        ...profiles.filter(profile => profile.input.checked).map(profile => ({
          connection_id: profile.connection.id,
          owner_id: profile.connection.owner_id,
          allow_authoring: profile.authoring.input.checked,
        })),
        ...chosenSnapshots,
      ],
      dashboards: chosenDashboards,
    };
  }
  return { capabilities, profiles, dashboards, snapshots, values };
}
export function roleAiScopes(role) {
  if (!role) return [];
  const scopes = new Map();
  const add = (product, connectionOwnerId, connectionId) => {
    if (isSnapshot(connectionId)) return;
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
