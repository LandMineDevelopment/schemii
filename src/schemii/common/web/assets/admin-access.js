import { element as el } from './dom.js';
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
export function directAccess(user) {
  return user?.direct_access || { capabilities: [], connections: [], dashboards: [] };
}
export function accessEditor(access, resources, { selectedConnection = null } = {}) {
  const current = access || { capabilities: [], connections: [], dashboards: [] };
  const capabilities = ACCESS_CAPABILITIES.map(([id, label]) => ({
    id,
    ...check(label, current.capabilities.includes(id)),
  }));
  const managed = resources.connections.filter((connection) => connection.ownership === 'schemii');
  const profiles = managed.map((connection) => {
    const grant = current.connections.find(
      (item) => item.connection_id === connection.id && item.owner_id === connection.owner_id,
    );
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
    const saved = current.dashboards.find(
      (grant) => grant.dashboard_id === dashboard.id && grant.owner_id === dashboard.owner_id,
    );
    const grant =
      saved &&
      managed.some(
        (connection) => connection.id === saved.connection_id && connection.owner_id === saved.connection_owner_id,
      )
        ? saved
        : null;
    const enabled = check(dashboard.name || dashboard.id, !!grant);
    const exp = check('Allow export', grant?.can_export),
      drill = check('Allow drill-through', grant?.can_drill);
    const select = el('select', { attrs: { 'aria-label': `Database connection for ${dashboard.name || dashboard.id}` } });
    select.append(el('option', { text: 'Choose an authorized connection', attrs: { value: '' } }));
    managed.forEach((connection, index) =>
      select.append(
        el('option', { text: `Schemii-owned · ${connection.name || connection.id}`, attrs: { value: String(index) } }),
      ),
    );
    if (grant)
      select.value = String(
        managed.findIndex(
          (connection) => connection.id === grant.connection_id && connection.owner_id === grant.connection_owner_id,
        ),
      );
    const options = el('div', { className: 'account-editor', hidden: !grant }, [
      label('Run using', select),
      exp.node,
      drill.node,
    ]);
    enabled.input.onchange = () => {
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
    const selected = profiles.filter((profile) => profile.input.checked).map((profile) => profile.connection);
    const chosenCapabilities = capabilities
      .filter((capability) => capability.input.checked)
      .map((capability) => capability.id);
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
        if (!connection || !selected.includes(connection))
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
        })),
      dashboards: chosenDashboards,
    };
  }
  return { capabilities, profiles, dashboards, values };
}
export function roleAiScopes(role) {
  if (!role) return [];
  const scopes = [];
  const add = (product, connectionOwnerId, connectionId) => {
    if (
      !scopes.some(
        (scope) =>
          scope.product === product && scope.connectionOwnerId === connectionOwnerId && scope.connectionId === connectionId,
      )
    ) {
      scopes.push({ product, connectionOwnerId, connectionId });
    }
  };
  for (const [product] of AI_PRODUCTS) {
    if (!role.capabilities.includes(`${product}:access`)) continue;
    if (product === 'schemii') add(product, null, null);
    for (const grant of role.connections) {
      if (
        grant.owner_id === 'user_schemii_connection_pool' &&
        grant.allow_authoring &&
        (product !== 'schemer' || role.capabilities.includes('schemer:author'))
      ) {
        add(product, grant.owner_id, grant.connection_id);
      }
    }
    if (product === 'schemer')
      for (const grant of role.dashboards) {
        if (grant.connection_owner_id === 'user_schemii_connection_pool')
          add(product, grant.connection_owner_id, grant.connection_id);
      }
  }
  return scopes;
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
