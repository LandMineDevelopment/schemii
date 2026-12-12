import { element as el } from './dom.js';
import { requestJson } from './http.js';
import { confirmAction } from './confirmation.js';
import { button, icon } from './accounts-controls.js';
import { directoryRow, editButton, editorTabs, paragraph, record, searchList, section } from './admin-components.js';
import { directAccess } from './admin-access.js';
import { databaseWorkspace } from './admin-databases.js';
import { editSubject } from './admin-subjects.js';
import { sharedCodexAdministration, zenAdministration } from './admin-providers.js';

const API = '/api/v1/admin';
const POOL = 'user_schemii_connection_pool';
const APPS = { 'schemii:access': 'Schemii', 'schemoo:access': 'Schemoo', 'schemer:access': 'Schemer viewer', 'schemer:author': 'Schemer author' };
const SECTIONS = [
  ['users', 'Users', 'account'], ['roles', 'Roles', 'administration'], ['databases', 'Databases', 'database'],
  ['ai', 'AI Connections', 'assistant'], ['diagnostics', 'Diagnostics', 'analyze'],
];
const appNames = access => access.capabilities.map(c => APPS[c] || c).join(', ');
const count = (n, unit) => `${n} ${unit}${n === 1 ? '' : 's'}`;

function stylesheet() {
  const href = new URL('./admin-workspace.css', import.meta.url).href;
  if (document.querySelector(`link[href="${href}"]`)) return;
  return new Promise((resolve, reject) => {
    const link = el('link', { attrs: { rel: 'stylesheet', href } });
    link.onload = resolve;
    link.onerror = () => {
      link.remove();
      reject(new Error('Couldn’t load the administration layout. Check your connection and try again.'));
    };
    document.head.append(link);
  });
}

export async function loadAdministration(main) {
  document.title = 'Administration · Schemii';
  let dispose = () => {};
  // A peer can replace this session as well as revoke it. Clear before navigation.
  window.addEventListener('schemii:sessionchange', () => {
    dispose();
    document.body.replaceChildren(el('p', { text: 'Session changed.', attrs: { role: 'status' } }));
  }, { once: true });
  async function reload(message = '') {
    dispose();
    main.className = 'admin-workspace';
    main.replaceChildren(el('p', { text: 'Loading administration…', attrs: { role: 'status' } }));
    const load = path => requestJson(`${API}/${path}`);
    const optional = path => load(path).catch(error => ({ error }));
    try {
      const [users, roles, resources, managedResult, zen, codex] = await Promise.all([
        load('accounts'), load('roles'), load('resources'), optional('schemii-connections'),
        optional('ai/zen'), optional('ai/shared-codex'), stylesheet(),
      ]);
      dispose = workspace({ main, users, roles, resources, managedResult, zen, codex, reload, message });
    } catch (error) {
      main.replaceChildren(section('Administration unavailable', error.message, [
        button('Try again', () => reload(message), false, 'refresh'),
      ]));
      if (message) main.prepend(el('p', { text: message, attrs: { role: 'status' } }));
    }
  }
  await reload();
}

function workspace({ main, users, roles, resources, managedResult, zen, codex, reload, message }) {
  const connections = managedResult.connections || [];
  const providers = [{ path: 'shared-codex', name: 'Shared Codex', state: codex }, { path: 'zen', name: 'OpenCode Zen', state: zen }];
  const body = el('div', { className: 'admin-content' });
  const navigation = el('nav', { className: 'admin-nav', attrs: { 'aria-label': 'Administration sections' } });
  for (const [id, name, glyph] of SECTIONS) {
    const item = el('a', { attrs: { href: `#${id}`, 'data-section': id, 'aria-label': name } }, [icon(glyph), name]);
    const total = { users: users.length, roles: roles.length, databases: managedResult.connections?.length }[id];
    if (total != null) item.append(el('span', { text: total }));
    navigation.append(item);
  }
  const sidebar = el('div', { className: 'admin-sidebar' }, [
    el('h1', { text: 'Access & connections' }), navigation,
  ]);
  main.replaceChildren(sidebar, body);
  let dirty = false, currentRoute = '', saving = false;

  function discard(action) {
    if (saving) return;
    if (!dirty) return action();
    void confirmAction({
      title: 'Discard unsaved changes?', message: 'Leave this editor and discard pending changes?',
      details: 'Changes already saved will remain.', confirmLabel: 'Discard changes', busyLabel: 'Discarding…',
      onConfirm: async () => { dirty = false; action(); },
    });
  }
  const go = route => discard(() => { location.hash = route; });
  const leaveWarning = event => { if (dirty || saving) { event.preventDefault(); event.returnValue = ''; } };
  const navigate = event => {
    const anchor = event.target.closest('a[href]');
    if (!anchor || anchor.target || event.defaultPrevented) return;
    if (saving || dirty) {
      event.preventDefault();
      discard(() => { location.href = anchor.href; });
    }
  };
  const hashChanged = () => {
    const target = location.hash.slice(1) || 'users';
    if (dirty || saving) {
      history.replaceState(null, '', `#${currentRoute}`);
      go(target);
      return;
    }
    render(target);
  };

  function page(title, description, action) {
    const heading = el('h2', { text: title, attrs: { tabindex: '-1' } });
    body.replaceChildren(el('div', { className: 'admin-page-heading' }, [
      el('div', {}, [heading, paragraph(description)]), action,
    ]));
    if (message) {
      body.append(el('p', { className: 'account-message', attrs: { role: 'status' } }, [icon('check'), message]));
      message = '';
    }
    window.scrollTo(0, 0);
    heading.focus({ preventScroll: true });
  }

  async function finish(route, result) {
    dirty = false;
    history.replaceState(null, '', `#${route}`);
    await reload(result);
  }

  function editor(title, description, returnTo, saveLabel, onSave) {
    page(title, description);
    body.prepend(button('Back', () => go(returnTo), false, 'earlier'));
    const form = el('form', { className: 'admin-detail-form' });
    const content = el('div', { className: 'admin-detail-content' });
    const status = el('span', { text: 'No unsaved changes', attrs: { role: 'status' } });
    const error = el('p', { className: 'account-error', attrs: { role: 'alert' } });
    const save = el('button', { type: 'submit', className: 'ui-button primary' }, [icon('check'), saveLabel]);
    const cancel = button('Cancel', () => go(returnTo));
    const footer = el('footer', { className: 'admin-savebar' }, [
      el('div', {}, [status, error]), el('div', { className: 'account-actions' }, [cancel, save]),
    ]);
    function markDirty(event) {
      if (event?.target.matches('[type=search], .admin-ai-composer *')) return;
      dirty = true;
      status.className = 'admin-warning';
      status.textContent = 'Unsaved changes';
    }
    form.addEventListener('input', markDirty);
    form.addEventListener('change', markDirty);
    form.onsubmit = async event => {
      event.preventDefault();
      if (saving) return;
      saving = true;
      content.inert = save.disabled = cancel.disabled = true;
      status.textContent = 'Saving changes…';
      error.textContent = '';
      try {
        await onSave();
        await finish(returnTo, { users: 'User saved.', roles: 'Role saved.', databases: 'Database profile saved.' }[returnTo]);
      } catch (e) {
        dirty = true;
        error.textContent = e.message;
        status.textContent = 'Save incomplete — review and retry';
      } finally {
        saving = false;
        content.inert = save.disabled = cancel.disabled = false;
      }
    };
    form.append(content, footer);
    body.append(form);
    return { content, markDirty, tabs: (...args) => editorTabs(form, content, ...args) };
  }

  const dbName = grant => {
    const id = grant.connection_id || grant.connectionId, owner = grant.owner_id || grant.connectionOwnerId;
    const profile = resources.connections.find(c => c.id === id && c.owner_id === owner)
      || providers.flatMap(p => p.state.connections || []).find(c => (c.connectionId || c.id) === id && (c.connectionOwnerId || c.owner_id) === owner);
    if (profile) return `${profile.name || profile.database}${owner !== POOL ? ' · inactive personal profile' : ''}`;
    return `Unavailable ${owner === POOL ? 'managed' : 'private'} profile · …${(id || '').slice(-6)}`;
  };
  const roleSummary = role => `${appNames(role) || 'No apps'} · ${role.connections.map(dbName).join(', ') || 'No database'}`;
  const subjectPolicies = (kind, id) => providers.flatMap(provider =>
    (provider.state[kind === 'role' ? 'roleGrants' : 'grants'] || [])
      .filter(grant => grant[kind === 'role' ? 'roleId' : 'userId'] === id)
      .map(grant => ({ ...grant, path: provider.path })));
  const context = { users, roles, providers, resources, body, page, editor, go, removed: finish, dbName, roleSummary, subjectPolicies, appNames };
  const { databasePage, editConnection } = databaseWorkspace(context);

  function usersPage() {
    const active = users.filter(user => !user.disabled).length;
    page('Users', `${count(active, 'active user')} · ${users.length - active} disabled`, button('Add user', () => go('users/new'), true, 'add'));
    const rows = [...users].sort((a, b) => Number(a.disabled) - Number(b.disabled)).map(user => {
      const memberships = roles.filter(role => role.user_ids.includes(user.id));
      const profiles = directAccess(user).connections.length;
      return directoryRow({
        name: user.display_name || user.username, subtitle: user.username,
        status: user.disabled ? 'Disabled' : user.is_admin ? 'Administrator' : 'Active', warning: user.disabled,
        filters: [user.disabled ? 'Disabled' : 'Active', ...(user.is_admin ? ['Administrator'] : [])],
        detail: [memberships.map(role => role.name).join(', ') || 'No roles', profiles && count(profiles, 'direct profile')].filter(Boolean).join(' · '),
        action: editButton(user.username, () => go(`users/${encodeURIComponent(user.id)}`)),
      });
    });
    body.append(searchList('users', rows, 'No users match your search.', { filters: ['Active', 'Administrator', 'Disabled'] }));
  }

  function render(route) {
    const [tab, id, mode] = route.split('/');
    currentRoute = route;
    dirty = false;
    for (const anchor of navigation.children) {
      if (anchor.dataset.section === tab) anchor.setAttribute('aria-current', 'page');
      else anchor.removeAttribute('aria-current');
    }
    const unavailable = () => page('Record unavailable', 'Choose another record or reload the list.', button('Reload', () => reload()));
    if (id && (tab === 'users' || tab === 'roles')) {
      const records = tab === 'users' ? users : roles;
      const subject = id === 'new' ? null : records.find(item => encodeURIComponent(item.id) === id);
      if (subject === undefined) return unavailable();
      const selected = connections.find(c => encodeURIComponent(c.id) === mode);
      return editSubject(context, tab === 'users' ? 'user' : 'role', subject, selected, mode === 'members' ? mode : null);
    }
    if (tab === 'databases' && id) {
      if (id === 'new') return editConnection();
      const connection = connections.find(c => encodeURIComponent(c.id) === id);
      if (!connection) return unavailable();
      return mode === 'edit' ? editConnection(connection) : databasePage(connection);
    }
    if (tab === 'users') return usersPage();
    if (tab === 'roles') {
      page('Roles', 'Members inherit every app, database, dashboard and AI policy in a role.', button('Create role', () => go('roles/new'), true, 'add'));
      body.append(searchList('roles', roles.map(role => directoryRow({
        name: role.name, subtitle: count(role.dashboards.length, 'dashboard'), glyph: 'administration',
        status: count(role.user_ids.length, 'member'), detail: roleSummary(role),
        action: editButton(role.name, () => go(`roles/${encodeURIComponent(role.id)}`)),
      })), 'No roles yet. Create a role to share permissions with a team.'));
    } else if (tab === 'databases') {
      page('Databases', 'Manage access to installation-owned PostgreSQL profiles.', button('Add database profile', () => go('databases/new'), true, 'add'));
      if (managedResult.error) body.append(section('Database profiles unavailable', managedResult.error.message, [button('Retry', () => reload())]));
      else body.append(searchList('databases', connections.map(c => directoryRow({
        name: c.name, subtitle: `${c.database} · ${c.username}@${c.host}`, glyph: 'database',
        detail: count(roles.filter(r => r.connections.some(g => g.connection_id === c.id && g.owner_id === POOL)).length, 'role'),
        status: c.credentialStored ? 'Credential stored' : 'Credential missing', warning: !c.credentialStored,
        action: button('Manage access', () => go(`databases/${encodeURIComponent(c.id)}`)),
      })), 'No database profiles yet. Add an existing PostgreSQL login to share it with users.'));
    } else if (tab === 'ai') {
      page('AI Connections', 'Connect a provider here, then grant access through a user or role. App and database permissions still apply.');
      body.append(el('div', { className: 'admin-providers' }, [sharedCodexAdministration(codex, reload), zenAdministration(zen, reload)]));
    } else if (tab === 'diagnostics') {
      page('Diagnostics', 'Inspect how this installation handles requests and database operations.');
      for (const [name, description, url] of [['Live system map','Follow request journeys through the application.','/system-map'],['API lens','Inspect routes and request contracts.','/api-map'],['Database lens','Trace application calls into database operations.','/db-map']]) {
        body.append(record(name, description, '', el('a', { className: 'ui-button', text: `Open ${name.toLowerCase()}`, attrs: { href: url } })));
      }
    } else page('Page unavailable', 'Choose an administration section to continue.');
  }

  render(location.hash.slice(1) || 'users');
  window.addEventListener('beforeunload', leaveWarning);
  window.addEventListener('hashchange', hashChanged);
  document.addEventListener('click', navigate);
  return () => {
    window.removeEventListener('beforeunload', leaveWarning);
    window.removeEventListener('hashchange', hashChanged);
    document.removeEventListener('click', navigate);
  };
}
