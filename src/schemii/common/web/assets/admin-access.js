import { element as el } from './dom.js';
import { scopeIdentity } from './admin-policy.js';
import { button, check, label } from './accounts-controls.js';
import { paragraph, record, searchList, section } from './admin-components.js';
import { POOL, canAssign, grantSummary, managedGrants, missingProfileLabel, permissions, sourceLabel } from './admin-data.js';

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
const fileHelp = 'App tools allow direct access to the whole file. To share only a dashboard, enable Schemer viewing and Analytics, select the dashboard and leave App tools and AI off.';
const serverHelp = 'For server logins, check App tools for direct access. The database server controls data permissions.';
const schemiiTools = ['allow_row_updates', 'allow_schema_changes', 'allow_schema_apply', 'allow_import', 'allow_ai_write'];
const workingRequirements = 'Enable Schemii and App tools for row edits, imports or schema changes.';
const workingHelp = 'Edit existing rows allows updates. Import data inserts up to 100 rows per committed batch. Apply schema requires Review schema and a verified backup. AI schema apply requires AI, Apply schema and confirmation of the reviewed rebuild.';
const writes = {
  allow_schema_apply: 'Rebuild tables', allow_row_updates: 'Update existing rows',
  allow_import: 'Insert rows', allow_ai_write: 'Apply confirmed rebuilds with AI',
};
const dashboardKey = (owner, id) => JSON.stringify([owner, id]);

export function accessPanel({ users, roles, go }, profile, source) {
  const assignable = canAssign(source);
  const rows = [];
  const select = el('select', { attrs: { 'aria-label': 'Role or user' } });
  select.append(el('option', { text: 'Choose a role or user', attrs: { value: '' } }));
  for (const [kind, subjects] of [['roles', roles], ['users', users]]) {
    const role = kind === 'roles';
    for (const subject of subjects) {
      const access = role ? subject : directAccess(subject);
      const label = role ? `Role · ${subject.name}` : `User · ${subject.display_name} (${subject.username})`;
      const route = `${kind}/${encodeURIComponent(subject.id)}/${profile.id}`;
      const grant = managedGrants(access).find(grant => grant.connection_id === profile.id);
      if (grant) {
        const scope = role ? `All members (${subject.user_ids.length})` : subject.disabled ? 'Disabled user' : 'Direct user access';
        rows.push(record(label, scope, grantSummary(grant),
          button(role ? 'Edit role' : 'Edit user', () => go(route))));
      } else if (assignable && !subject.disabled) {
        select.append(el('option', { text: label, attrs: { value: route } }));
      }
    }
  }
  const panel = section(source?.mode === 'read_only' ? 'Access to this generation' : 'Access through this profile',
    source?.mode === 'server' ? serverHelp : fileHelp,
    rows.length ? rows : [paragraph('No role or user has a saved grant for this profile.')]);
  const grants = el('div', { className: 'account-list' });
  if (assignable) {
    const create = button('Create role', () => go(`roles/new/${profile.id}`));
    if (select.length > 1) {
      const choice = wrappingChoice('Grant access through', select);
      choice.sync();
      const review = button('Review access', () => go(select.value), true);
      review.disabled = true;
      select.onchange = () => { review.disabled = !select.value; };
      grants.append(choice.node, el('div', { className: 'account-actions' }, [review, create]));
    } else grants.append(create);
    panel.append(grants);
  } else panel.append(paragraph('New grants are unavailable. Refresh to check status or edit a saved grant to reduce access.'));
  return { panel, grants, inUse: rows.length > 0 };
}

function profileGrant(id, sources, saved, preselected, onChange, schemii) {
  const source = sources?.get(id);
  const name = source ? sourceLabel(source) : missingProfileLabel(id, sources);
  const server = source?.mode === 'server';
  const enabled = check(name, !!saved || preselected);
  const hint = el('small', { attrs: { role: 'status' } });
  const fields = new Map();
  const options = el('div', { className: 'account-editor admin-grant-options' });
  for (const [key, label] of Object.entries(permissions)) {
    const common = key === 'allow_authoring' || (!server && ['allow_analytics', 'allow_ai'].includes(key));
    if (!saved?.[key] && (!source || (!common && source.mode !== 'read_write'))) continue;
    const field = check(label, saved?.[key]);
    fields.set(key, field.input);
    options.append(field.node);
  }
  const node = el('div', { className: 'account-grant', attrs: { role: 'group', 'aria-label': name } },
    [enabled.node, hint, options]);
  let available = canAssign(source);
  function sync() {
    options.hidden = !enabled.input.checked;
    enabled.input.disabled = !available && !saved && !enabled.input.checked;
    for (const [key, input] of fields) {
      const needsTools = key !== 'allow_analytics' && key !== 'allow_authoring';
      const needsReview = key === 'allow_schema_apply' && !fields.get('allow_schema_changes')?.checked;
      const needsAI = key === 'allow_ai_write' && (!fields.get('allow_ai')?.checked ||
        !fields.get('allow_schema_changes')?.checked || !fields.get('allow_schema_apply')?.checked);
      const needsSchemii = schemiiTools.includes(key);
      input.disabled = !input.checked && ((!available && !saved?.[key]) || needsReview || needsAI ||
        (needsSchemii && !schemii.checked) || (needsTools && !fields.get('allow_authoring')?.checked));
    }
    const additions = Object.keys(writes).filter(key => fields.get(key)?.checked && !saved?.[key]);
    hint.textContent = [
      saved && `Saved · ${grantSummary(saved)}`,
      enabled.input.checked && additions.length > 0 && `New write access · ${additions.map(key => writes[key]).join(' · ')}`,
      !available && `${sources ? 'Unavailable' : 'Status unknown'} · Keep, reduce or remove saved access.`,
      saved && !enabled.input.checked && 'Removed on save',
    ].filter(Boolean).join(' · ');
    hint.hidden = !hint.textContent;
  }
  node.onchange = () => { sync(); onChange(); };
  if (source?.mode === 'read_write') schemii.addEventListener('change', sync);
  sync();
  function value() {
    const grant = { owner_id: POOL, connection_id: id };
    for (const [key, input] of fields) grant[key] = input.checked;
    if (!available && (!saved || [...fields].some(([key, input]) => input.checked && !saved[key]))) {
      throw new Error(`Reload before adding permissions for “${name}”.`);
    }
    return grant;
  }
  return {
    id, source, name, node, input: enabled.input, value,
    get available() { return available; },
    get analytics() { return fields.get('allow_analytics')?.checked; },
    invalidate() { available = false; sync(); },
  };
}

function dashboardGrant(dashboard, saved, profiles) {
  const owner = dashboard?.owner_id ?? saved.owner_id;
  const id = dashboard?.id ?? saved.dashboard_id;
  const name = dashboard?.name || `Unavailable dashboard · …${id.slice(-8)}`;
  const enabled = check(name, !!saved);
  const exp = check('Allow export', saved?.can_export);
  const drill = check('Allow drill-through', saved?.can_drill);
  const select = el('select', { attrs: { 'aria-label': `Database connection for ${name}` } });
  const field = wrappingChoice('Run using', select);
  const options = el('div', { className: 'account-editor', hidden: !saved }, [
    field.node, el('div', { className: 'admin-grant-options' }, [exp.node, drill.node]),
  ]);
  const node = el('div', { className: 'account-grant', attrs: { role: 'group', 'aria-label': name } },
    [enabled.node, options]);
  const original = saved?.connection_owner_id === POOL ? saved.connection_id : '';
  function eligible(item) {
    if (!item?.input.checked || !item.available || !dashboard) return false;
    if (item.source.mode === 'server') return !('source_connection_id' in dashboard);
    return item.analytics && dashboard.source_owner_id === POOL && dashboard.source_connection_id === item.id;
  }
  function sync() {
    const unavailable = !eligible(profiles.get(select.value));
    exp.input.disabled = unavailable && !saved?.can_export && !exp.input.checked;
    drill.input.disabled = unavailable && !saved?.can_drill && !drill.input.checked;
    field.sync();
  }
  function refresh() {
    options.hidden = !enabled.input.checked;
    if (options.hidden) return;
    // Keep the exact reviewed binding across discovery failures and draft changes.
    const prior = select.length ? select.value : original;
    const choices = [...profiles.values()].filter(eligible);
    const option = (value, text) => el('option', { text, attrs: { value } });
    select.replaceChildren(option('', 'Choose a checked database'), ...choices.map(item => option(item.id, item.name)));
    if (prior && !choices.some(item => item.id === prior)) {
      select.append(option(prior, `${profiles.get(prior)?.name || 'Saved source'} · unavailable`));
    }
    select.value = prior || (choices.length === 1 && dashboard?.source_connection_id ? choices[0].id : '');
    sync();
  }
  enabled.input.onchange = refresh;
  select.onchange = sync;
  refresh();
  function value() {
    const connection = profiles.get(select.value);
    const keeping = original && select.value === original;
    if (!connection?.input.checked || (!eligible(connection) &&
        (!keeping || (exp.input.checked && !saved.can_export) || (drill.input.checked && !saved.can_drill)))) {
      throw new Error(`Choose the matching database for “${name}” or clear the dashboard. File dashboards require Analytics.`);
    }
    if (connection.source && connection.source.mode !== 'server' && !connection.analytics) {
      throw new Error(`Check Analytics on “${connection.name}” or clear “${name}”.`);
    }
    return { dashboard_id: id, owner_id: owner, connection_id: connection.id, connection_owner_id: POOL,
      can_export: exp.input.checked, can_drill: drill.input.checked };
  }
  return { node, name, input: enabled.input, refresh, value };
}

function grantRows(name, items) {
  const nodes = items.map(item => item.node);
  if (name === 'dashboards' && items.length <= 5) return nodes;
  return [searchList(name, nodes, undefined, { searchText: i => items[i].name })];
}

export function accessEditor(access, { resources, sources, reload, direct }, selected) {
  const current = access || { capabilities: [], connections: [], dashboards: [] };
  const capabilities = ACCESS_CAPABILITIES.map(([id, label]) => ({ id, ...check(label, current.capabilities.includes(id)) }));
  const schemiiAccess = capabilities.find(item => item.id === 'schemii:access').input;
  const apps = section(direct ? 'Direct app access' : 'App access',
    direct ? 'Choose direct permissions here. Access through roles stays separate.' :
      'These permissions apply alongside the databases and dashboards selected here.', [
    el('div', { className: 'admin-capabilities' }, capabilities.map(item => item.node)),
  ]);
  const saved = managedGrants(current);
  const byProfile = new Map(saved.map(grant => [grant.connection_id, grant]));
  const byDashboard = new Map(current.dashboards.map(g => [dashboardKey(g.owner_id, g.dashboard_id), g]));
  const profiles = new Map();
  const dashboards = [];
  const refresh = () => dashboards.forEach(item => item.refresh());
  const selectedId = selected?.profile?.id;
  const ids = new Set([...byProfile.keys(), ...(sources?.keys() || [])]);
  const ordered = [...ids].sort((a, b) => Number(b === selectedId) - Number(a === selectedId));
  const preselect = selected?.mode === 'server' && canAssign(selected) && !byProfile.has(selectedId);
  for (const id of ordered) {
    const source = sources?.get(id);
    if (!byProfile.has(id) && !canAssign(source)) continue;
    const item = profileGrant(id, sources, byProfile.get(id), preselect && selectedId === id, refresh, schemiiAccess);
    if (id === selectedId && source?.mode === 'server') item.node.prepend(el('strong', { text: 'Review this profile' }));
    profiles.set(id, item);
  }

  const rows = [...profiles.values()];
  const target = profiles.get(selectedId);
  const selectedFile = target?.source && target.source.mode !== 'server' ? target : null;
  const choices = rows.filter(item => item !== selectedFile);
  const hasServer = rows.some(item => item.available && item.source.mode === 'server');
  const listed = new Map((resources?.dashboards || []).map(d => [dashboardKey(d.owner_id, d.id), d]));
  for (const key of new Set([...byDashboard.keys(), ...listed.keys()])) {
    const dashboard = listed.get(key);
    if (!byDashboard.has(key) && !(dashboard.source_connection_id
      ? profiles.get(dashboard.source_connection_id)?.available : hasServer)) continue;
    dashboards.push(dashboardGrant(dashboard, byDashboard.get(key), profiles));
  }
  const retry = button('Reload editor', reload, false, 'refresh');
  const warning = el('p', { className: 'admin-warning', attrs: { role: 'status' } });
  const databases = section(direct ? 'Direct database access' : 'Database access',
    direct ? 'Clearing a checked profile and its linked dashboards removes direct access only.'
      : 'Clear a checked profile and its linked dashboards to remove role access on save.');
  if (!selectedFile) databases.append(warning, retry);
  function warn(text) {
    warning.textContent = text;
    warning.hidden = retry.hidden = !text;
  }
  warn(!sources ? 'Profile lookup failed. Availability is unknown. You can still review or remove saved grants.'
    : !resources ? 'Some choices could not be loaded. Saved grants are shown for review or removal.' : '');
  if (choices.some(item => item.source?.mode === 'server')) databases.append(paragraph(serverHelp));
  if (!selectedFile && choices.some(item => item.source && item.source.mode !== 'server')) databases.append(paragraph(fileHelp));
  if (selectedFile?.source.mode !== 'read_write' && choices.some(item => item.source?.mode === 'read_write')) {
    databases.append(paragraph(`Working copies · ${workingRequirements} ${workingHelp}`));
  }
  if (choices.length) databases.append(...grantRows('profiles', choices));
  if (!rows.length && sources) databases.append(paragraph('No profiles are available. Register one in Databases.'));
  const cards = [];
  if (!selectedFile || rows.length > 1) cards.push(databases);
  const inherited = direct && selectedFile ? el('div', { className: 'admin-inherited', attrs: { role: 'status' } }) : null;
  let review;
  if (selectedFile) {
    review = section(direct ? 'Direct access to this file' : 'Role access to this file',
      selected.mode === 'read_write'
        ? workingRequirements
        : 'This snapshot is read-only. Select App tools for direct use in an enabled app.',
      [warning, retry, selectedFile.node, inherited, paragraph(fileHelp)]);
    if (selected.mode === 'read_write') review.append(paragraph(workingHelp));
  }
  function showRoleAccess(roles) {
    if (!inherited) return;
    const grants = roles.flatMap(role => managedGrants(role)
      .filter(grant => grant.connection_id === selectedId)
      .map(grant => el('p', {}, [el('strong', { text: role.name }), ` · ${grantSummary(grant)}`])));
    inherited.replaceChildren();
    if (grants.length) inherited.append(el('strong', { text: 'Inherited through selected roles' }), ...grants,
      paragraph('Clearing a direct grant leaves role access in place. To remove inherited access, change membership under Access through roles or edit the role’s permissions.'));
  }
  if (dashboards.length) cards.push(section('Shared dashboards',
    'Enable Schemer and choose the matching database above. Export and drill-through are separate permissions.',
    grantRows('dashboards', dashboards)));
  function values() {
    if (byProfile.size !== saved.length || byDashboard.size !== current.dashboards.length) {
      throw new Error('Some saved grants are duplicated. Reload the editor before making changes.');
    }
    const apps = capabilities.filter(item => item.input.checked).map(item => item.id);
    const selected = items => items.filter(item => item.input.checked).map(item => item.value());
    const connections = selected(rows);
    const reports = selected(dashboards);
    if (!apps.includes('schemer:access') && (apps.includes('schemer:author') || reports.length)) {
      throw new Error('Enable Schemer viewing here before sharing or editing dashboards.');
    }
    for (const grant of connections) {
      const { source, name } = profiles.get(grant.connection_id);
      const schemii = apps.includes('schemii:access');
      if (grant.allow_ai_write && !(grant.allow_ai && grant.allow_schema_apply)) {
        throw new Error(`Check AI and Apply schema for “${name}” or clear AI schema apply.`);
      }
      if (grant.allow_schema_apply && !grant.allow_schema_changes) {
        throw new Error(`Check Review schema for “${name}” or clear Apply schema.`);
      }
      if (schemiiTools.some(key => grant[key]) && !(schemii && grant.allow_authoring)) {
        throw new Error(`Row edits, schema access and imports for “${name}” require both Schemii and App tools.`);
      }
      if (!source) continue;
      const file = source.mode !== 'server';
      if (grant.allow_authoring && !schemii && !((!file || grant.allow_analytics) &&
          (apps.includes('schemoo:access') || apps.includes('schemer:author')))) {
        throw new Error(`Enable Schemii for “${name}” or choose a matching authoring app${file ? ' with Analytics' : ''}.`);
      }
      if (!file) continue;
      if (!grant.allow_authoring && (grant.allow_ai || !grant.allow_analytics ||
          !reports.some(report => report.connection_id === grant.connection_id))) {
        throw new Error(`For dashboard-only access to “${name}”, check Analytics and a matching dashboard, and leave AI off. Clear the profile to remove this grant.`);
      }
    }
    return { capabilities: apps, connections, dashboards: reports };
  }
  function invalidate() {
    warn('Availability changed. Reload before adding permissions or reduce saved access.');
    for (const item of rows) item.invalidate();
    refresh();
  }
  return { apps, cards, review, showRoleAccess, preselect, values, invalidate };
}

export function roleAiScopes(role, sources) {
  if (!role) return [];
  const scopes = new Map();
  const add = (product, connectionOwnerId, connectionId) => {
    const source = sources?.get(connectionId);
    if (connectionId && (source?.mode !== 'server' || !source.available)) return;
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
  const profile = resources?.connections.find(
    (connection) => connection.id === scope.connectionId && connection.owner_id === scope.connectionOwnerId,
  );
  return `${app} · ${
    profile?.name || profile?.database || `Unavailable database · …${String(scope.connectionId || '').slice(-6)}`
  }`;
}
