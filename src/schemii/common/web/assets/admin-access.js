import { element as el } from './dom.js';
import { scopeIdentity } from './admin-policy.js';
import { button, check, label } from './accounts-controls.js';
import { searchList, section } from './admin-components.js';
import { POOL, isSQLite, isSnapshot, isWorkingCopy, sqliteGrants, sqliteLabel } from './admin-data.js';

const AI_PRODUCTS = [
  ['schemii', 'Schemii'],
  ['schemoo', 'Schemoo'],
  ['schemer', 'Schemer'],
];
const ACCESS_CAPABILITIES = [
  ['schemii:access', 'Schemii — data, schema design and SQL'],
  ['schemoo:access', 'Schemoo — semantic models'],
  ['schemer:access', 'Schemer — view granted dashboards'],
  ['schemer:author', 'Schemer — create and edit dashboards'],
];
export function directAccess(user) {
  return user?.direct_access || { capabilities: [], connections: [], dashboards: [] };
}
// A collapsed native select cannot wrap a long option label.
export function wrappingChoice(caption, select) {
  const value = el('span', { attrs: { 'aria-hidden': 'true' } });
  const sync = () => { value.textContent = select.selectedOptions[0]?.text || ''; };
  select.addEventListener('change', sync);
  return { node: label(caption, el('span', { className: 'admin-choice' }, [select, value])), sync };
}
export const snapshotHelp = 'Enable Schemii in the same role or direct access set. Each checked snapshot grants read-only access to the whole dataset. Changes, models, dashboards and AI are unavailable for snapshots.';
export const workingHelp = 'Enable Schemii in this role or direct access set. Browse shares the whole copy. Editing eligible rows requires a separate check for each profile.';

function sqliteGrant(id, profile, grant) {
  const working = isWorkingCopy(id);
  const name = profile ? sqliteLabel(profile) : `Unavailable profile · …${id.slice(-8)}`;
  const { node: label, input } = check(`${working ? 'Browse' : 'Read'} ${name}`, !!grant);
  const updates = working ? check('Edit existing rows', grant?.allow_row_updates === true) : null;
  const revoke = working ? 'Clear Browse to revoke on save' : 'Clear to revoke on save';
  const details = [profile?.status || 'Status unknown', grant && revoke];
  const hint = el('small', { text: details.filter(Boolean).join(' · ') });
  const node = el('div', { className: 'account-grant', attrs: { role: 'group', 'aria-label': name } }, [label, hint]);
  if (updates) {
    updates.node.classList.add('admin-row-updates');
    node.append(updates.node);
  }
  let available = !!profile?.available;
  function sync() {
    // A saved permission can always be revoked, even if the file is offline.
    input.disabled = !available && !grant && !input.checked;
    if (!updates) return;
    if (!input.checked) updates.input.checked = false;
    updates.node.hidden = !input.checked;
    updates.input.disabled = !available && grant?.allow_row_updates !== true && !updates.input.checked;
  }
  input.onchange = sync;
  if (updates) updates.input.onchange = sync;
  sync();
  function invalidate() {
    available = false;
    hint.textContent = grant ? `Status unknown · ${revoke}` : 'Refresh required';
    sync();
  }
  function value() {
    if (grant && grant.allow_authoring !== true) {
      throw new Error('This SQLite grant is invalid. Clear it to revoke access or review it through the admin API.');
    }
    const edit = updates?.input.checked === true;
    if (!available && (!grant || (edit && grant.allow_row_updates !== true))) {
      throw new Error('Reload the editor and choose an available SQLite profile.');
    }
    return { connection_id: id, owner_id: POOL, allow_authoring: true, ...(working && { allow_row_updates: edit }) };
  }
  return { id, node, input, invalidate, value };
}

function sqliteEditor(kind, current, { snapshots, workingCopies, selectedConnection, loadSQLite, reload }) {
  const working = kind === 'working-copies';
  const initial = working ? workingCopies : snapshots;
  const title = working ? 'SQLite working copies' : 'SQLite snapshots';
  const saved = new Map(sqliteGrants(current, working ? isWorkingCopy : isSnapshot).map(grant => [grant.connection_id, grant]));
  const card = section(title, working ? workingHelp : snapshotHelp);
  const list = el('div', { className: 'account-list' });
  const status = el('p', { className: 'admin-sqlite-status', attrs: { role: 'status', tabindex: '-1' } });
  const choose = button(`Choose ${title}`, async () => {
    choose.disabled = true;
    status.textContent = `Checking ${title}…`;
    try {
      const inventory = await loadSQLite(kind);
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
    items = [...ids].map(id => sqliteGrant(id, inventory.profiles.get(id), saved.get(id)));
    items.sort((a, b) => Number(b.id === selectedConnection?.id) - Number(a.id === selectedConnection?.id));
    const selected = items.find(item => item.id === selectedConnection?.id);
    if (selected) selected.node.prepend(el('strong', { text: working ? 'Review this working copy' : 'Review this snapshot' }));
    const rows = items.map(item => item.node);
    list.replaceChildren(...(rows.length > 5 ? [searchList(working ? 'working copies' : 'snapshots', rows)] : rows));
    status.textContent = inventory.warnings.join(' ') || (items.length
      ? 'Only checked profiles are shared.' : `No profiles registered. Open ${title} in Databases to register one.`);
    choose.hidden = !inventory.warnings.length;
    choose.disabled = false;
    choose.textContent = `Refresh ${title}`;
    if (initial || items.length) choose.onclick = reload;
  }
  if (initial) show(initial);
  else if (saved.size) show({ profiles: new Map(), warnings: [`Refresh to check saved ${title}.`] });
  function invalidate() {
    status.textContent = `Availability changed. Reload to review ${title} or clear saved grants to revoke access.`;
    for (const item of items) item.invalidate();
    choose.hidden = false;
    choose.textContent = 'Reload editor';
    choose.onclick = reload;
  }
  function values(capabilities) {
    return items.filter(item => item.input.checked).map(({ value }) => {
      if (!capabilities.includes('schemii:access')) {
        throw new Error('Keep Schemii access enabled in the same role or direct access set, or clear the SQLite grants to revoke them.');
      }
      return value();
    });
  }
  return { card, values, invalidate };
}

export function accessEditor(access, resources, options = {}) {
  const { selectedConnection } = options;
  const current = access || { capabilities: [], connections: [], dashboards: [] };
  const snapshots = sqliteEditor('snapshots', current, options);
  const workingCopies = sqliteEditor('working-copies', current, options);
  const capabilities = ACCESS_CAPABILITIES.map(([id, label]) => ({
    id,
    ...check(label, current.capabilities.includes(id)),
  }));
  // Saves replace the entire grant set, but /admin/resources only lists PostgreSQL.
  const managed = resources.connections.filter(c => c.ownership === 'schemii' && !isSQLite(c.id));
  const key = (owner, id) => JSON.stringify([owner, id]);
  const byProfile = new Map(current.connections.map(grant => [key(grant.owner_id, grant.connection_id), grant]));
  const byDashboard = new Map(current.dashboards.map(grant => [key(grant.owner_id, grant.dashboard_id), grant]));
  const profileIndex = new Map(managed.map((connection, i) => [key(connection.owner_id, connection.id), i]));
  const missingProfile = current.connections.some(grant =>
    grant.owner_id === POOL && !isSQLite(grant.connection_id) && !profileIndex.has(key(grant.owner_id, grant.connection_id)),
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
    if (current.dashboards.some(grant => isSQLite(grant.connection_id))) {
      throw new Error('A dashboard cannot use a SQLite profile. Review the binding through the admin API before saving.');
    }
    if (byProfile.size !== current.connections.length || byDashboard.size !== current.dashboards.length ||
        [...byDashboard.keys()].some(key => !dashboardKeys.has(key))) {
      throw new Error('Some saved grants are missing or duplicated. Reload the editor or review them through the admin API.');
    }
    const chosenSnapshots = snapshots.values(chosenCapabilities);
    const chosenCopies = workingCopies.values(chosenCapabilities);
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
        ...chosenCopies,
      ],
      dashboards: chosenDashboards,
    };
  }
  return { capabilities, profiles, dashboards, snapshots, workingCopies, values };
}
export function roleAiScopes(role) {
  if (!role) return [];
  const scopes = new Map();
  const add = (product, connectionOwnerId, connectionId) => {
    if (isSQLite(connectionId)) return;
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
