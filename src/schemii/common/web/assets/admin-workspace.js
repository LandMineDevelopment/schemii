import { element as el } from './dom.js';
import { currentAccount } from './accounts-session.js';
import { loginUrl } from './login-return.js';
import {
  POOL, createProviderAccess, denied, readSection, readLegacyProfiles, readPolicies,
  canAssign, grantSummary, managedGrants, rolesByUser, sourceLabel,
} from './admin-data.js';
import { confirmAction } from './confirmation.js';
import { button, icon } from './accounts-controls.js';
import { directoryRow, editButton, editorTabs, paragraph, record, searchList } from './admin-components.js';
import { directAccess } from './admin-access.js';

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

export async function loadAdministration(main, account, updateNavigation) {
  document.title = 'Administration · Schemii';
  await stylesheet();
  main.className = 'admin-workspace';
  let controller, disposed = false;
  const providerAccess = createProviderAccess(leaveAdministration);
  let message = '', navigationStale = false;
  const body = el('div', { className: 'admin-content' });
  const navigation = el('nav', { className: 'admin-nav', attrs: { 'aria-label': 'Administration sections' } });
  for (const [id, name, glyph] of SECTIONS) {
    const item = el('a', { attrs: { href: `#${id}`, 'data-section': id, 'aria-label': name } }, [icon(glyph), name]);
    navigation.append(item);
  }
  const sidebar = el('div', { className: 'admin-sidebar' }, [
    el('h1', { text: 'Access & connections' }), navigation,
  ]);
  main.replaceChildren(sidebar, body);
  let dirty = false, currentRoute = '', saving = false;

  function discard(action) {
    if (saving || disposed) return;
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
    if (target === currentRoute) return;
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
    // The account header is usable before the directory arrives. Moving focus out closes its menu.
    if (!document.querySelector('.accounts-header:focus-within, .accounts-header details[open]')) {
      heading.focus({ preventScroll: true });
    }
  }

  async function refreshAccess() {
    // The permission write is durable even if a later policy write fails.
    navigationStale = true;
    const { signal } = controller;
    const updated = await currentAccount();
    if (signal.aborted) return;
    if (!updated.is_admin || updated.user.id !== account.user.id) return leaveAdministration();
    updateNavigation(updated);
    navigationStale = false;
  }

  async function finish(route, result, refreshAccount = false) {
    if (disposed) return;
    dirty = saving = false;
    history.replaceState(null, '', `#${route}`);
    navigationStale ||= refreshAccount;
    await render(route, result);
  }

  function editor(title, description, returnTo, saveLabel, onSave) {
    page(title, description);
    const form = el('form', { className: 'admin-detail-form' });
    const content = el('div', { className: 'admin-detail-content' });
    const status = el('span', { text: 'No unsaved changes', attrs: { role: 'status' } });
    const error = el('p', { className: 'account-error', attrs: { role: 'alert' } });
    const save = el('button', { type: 'submit', className: 'ui-button primary' }, [icon('check'), saveLabel]);
    const cancel = button('Cancel', () => go(returnTo));
    const footer = el('footer', { className: 'admin-savebar' }, [
      el('div', {}, [status, error]), el('div', { className: 'account-actions' }, [cancel, save]),
    ]);
    // Native focus scrolling considers controls behind the sticky bar in view.
    function revealEditorFocus() {
      const control = document.activeElement;
      if (!content.contains(control) || !control.matches(':focus-visible')) return;
      const bar = footer.getBoundingClientRect();
      const bounds = control.getBoundingClientRect();
      const style = getComputedStyle(control);
      const ring = Math.max(4, parseFloat(style.outlineWidth) + parseFloat(style.outlineOffset));
      const overlap = bounds.bottom + ring - bar.top;
      if (overlap > 0 && bounds.top < bar.bottom) {
        window.scrollBy({ top: Math.ceil(overlap) + 4, behavior: 'instant' });
      }
    }
    content.addEventListener('focusin', revealEditorFocus);
    const barResize = new ResizeObserver(revealEditorFocus);
    barResize.observe(footer, { box: 'border-box' });
    controller.signal.addEventListener('abort', () => barResize.disconnect(), { once: true });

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
      if (saving || disposed) return;
      saving = true;
      content.inert = save.disabled = cancel.disabled = true;
      status.textContent = 'Saving changes…';
      error.textContent = '';
      try {
        const verify = await onSave();
        await finish(returnTo, verify || { users: 'User saved.', roles: 'Role saved.', databases: 'Database profile saved.' }[returnTo]);
      } catch (e) {
        if (disposed) return;
        if (e.status === 401 || (e.status === 403 && returnTo !== 'databases')) return leaveAdministration(e.status);
        dirty = true;
        error.textContent = e.message;
        status.textContent = 'Save incomplete — review and retry';
      } finally {
        if (form.isConnected) saving = false;
        content.inert = save.disabled = cancel.disabled = false;
      }
    };
    form.append(content, footer);
    body.append(form);
    return { content, markDirty, tabs: (...args) => editorTabs(form, content, ...args) };
  }

  function usersPage(users, roles) {
    const byUser = rolesByUser(roles);
    const active = users.filter(user => !user.disabled).length;
    page('Users', `${count(active, 'active user')} · ${users.length - active} disabled`, button('Add user', () => go('users/new'), true, 'add'));
    const rows = [...users].sort((a, b) => Number(a.disabled) - Number(b.disabled)).map(user => {
      const memberships = byUser.get(user.id) || [];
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

  async function render(route, result = '') {
    if (disposed) return;
    controller?.abort();
    controller = new AbortController();
    const { signal } = controller;
    const [tab, id, mode] = route.split('/');
    currentRoute = route;
    dirty = false;
    message = typeof result === 'string' ? result : '';
    for (const anchor of navigation.children) {
      if (anchor.dataset.section === tab) anchor.setAttribute('aria-current', 'page');
      else anchor.removeAttribute('aria-current');
    }
    const name = SECTIONS.find(([key]) => key === tab)?.[1] || 'section';
    body.replaceChildren(el('p', { text: `Loading ${name}…`, attrs: { role: 'status' } }));
    try {
      const [data, module] = await Promise.all([
        readSection(tab, id, mode, signal),
        tab === 'ai' ? import('./admin-providers.js')
          : tab === 'databases' && ['snapshots', 'working-copies'].includes(id) ? import('./admin-sqlite.js')
          : id && tab === 'databases' ? import('./admin-databases.js')
          : id && (tab === 'users' || tab === 'roles') ? import('./admin-subjects.js') : null,
        navigationStale && refreshAccess(),
      ]);
      if (signal.aborted) return;
      if (typeof result === 'function') message = result(data);
      const { users, roles, managed } = data;
      const totals = { users: users?.length, roles: roles?.length, databases: managed?.connections.length };
      for (const anchor of navigation.children) {
        const total = totals[anchor.dataset.section];
        if (total == null) continue;
        anchor.querySelector('span')?.remove();
        anchor.append(el('span', { text: anchor.dataset.section === 'databases' ? `${total} PG` : total }));
      }
      await show(tab, id, mode, data, module, signal);
    } catch (error) {
      if (signal.aborted) return;
      controller.abort();
      if (error.status === 401 || error.status === 403) return leaveAdministration(error.status);
      message = '';
      page(`${name} unavailable`, error.message, button('Try again', () => render(route), false, 'refresh'));
    }
  }

  async function show(tab, id, mode, data, module, signal) {
    const { users = [], roles = [], managed, resources, profile, sources } = data;
    const connections = managed?.connections || [];
    const profiles = new Map();
    const key = (owner, id) => JSON.stringify([owner, id]);
    for (const c of resources?.connections || connections) profiles.set(key(c.owner_id || c.ownerId || POOL, c.id), c);
    // Older grants can refer to personal profiles outside the managed inventory.
    const missingPrivate = grant => grant.owner_id !== POOL && !profiles.has(key(grant.owner_id, grant.connection_id));
    const records = tab === 'users' ? users : roles;
    const subject = id && id !== 'new' ? records.find(item => encodeURIComponent(item.id) === id) : null;
    const visibleRoles = tab === 'roles' && id ? (subject ? [subject] : []) : roles;
    if ((tab === 'roles' || (tab === 'users' && id)) &&
        (visibleRoles.some(role => role.connections.some(missingPrivate)) || directAccess(subject).connections.some(missingPrivate))) {
      const legacy = await readLegacyProfiles(signal);
      if (signal.aborted) return;
      for (const c of legacy) {
        if (c.connectionOwnerId !== POOL) profiles.set(key(c.connectionOwnerId, c.connectionId), c);
      }
    }
    const dbName = grant => {
      const { connection_id: id, owner_id: owner } = grant;
      if (owner === POOL) {
        const source = sources?.get(id);
        if (source) return `${sourceLabel(source)}${canAssign(source) ? '' : ' · Unavailable'}`;
        return `Unavailable profile · …${id.slice(-8)}`;
      }
      const profile = profiles.get(key(owner, id));
      return profile ? `${profile.name || profile.database} · inactive personal profile` : `Unavailable private profile · …${id.slice(-8)}`;
    };
    const dashboardSummary = grant => {
      const dashboard = resources?.dashboards.find(d => d.id === grant.dashboard_id && d.owner_id === grant.owner_id);
      return [dashboard?.name || `Dashboard …${grant.dashboard_id.slice(-8)}`, 'View', grant.can_drill && 'Drill-through',
        grant.can_export && 'Export'].filter(Boolean).join(' · ');
    };
    const roleSummary = role => [
      appNames(role) || 'No apps', ...role.connections.map(g => `${dbName(g)} · ${grantSummary(g)}`),
      ...role.dashboards.map(dashboardSummary),
    ].join(' / ');
    const context = { users, roles, resources, sources, body, page, editor, go, dbName, roleSummary, dashboardSummary, appNames,
      reload: () => discard(() => render(currentRoute)),
      leaveAdministration,
      async saveSQLite(confirmation, operation) {
        if (signal.aborted || saving) return;
        let result, attempted = false;
        await confirmAction({ ...confirmation, onConfirm: async () => {
          if (signal.aborted) return;
          attempted = saving = true;
          try {
            result = await operation();
          } catch (error) {
            if (denied(error)) return leaveAdministration(error.status);
            throw new Error(`${error.message} Close to refresh and review the saved profiles.`);
          } finally {
            saving = false;
          }
        } });
        if (signal.aborted || !attempted) return;
        if (result) await finish(result.route, result.message);
        else await render(currentRoute);
      },
      readPolicies: () => readPolicies(signal, providerAccess),
      signal, actor: account.user.id, refreshAccess, removed: (...args) => !signal.aborted && finish(...args) };
    const unavailable = () => page('Record unavailable', 'Choose another record or reload the list.', button('Reload', () => render(currentRoute)));
    if (id && (tab === 'users' || tab === 'roles')) {
      if (subject === undefined) return unavailable();
      const access = tab === 'users' ? directAccess(subject) : subject;
      // A failed profile lookup must still let a grant holder revoke by ID.
      const saved = managedGrants(access).some(g => g.connection_id === mode);
      const selected = sources?.get(mode) || (saved && { profile: { id: mode } });
      if (mode && mode !== 'members' && !saved && !canAssign(selected)) return unavailable();
      return module.editSubject(context, tab === 'users' ? 'user' : 'role', subject, selected, mode === 'members' ? mode : null);
    }
    if (tab === 'databases' && id) {
      if (data.inventory) return module.sqlitePage(context, id, data.inventory, mode);
      const { editConnection, databasePage } = module.databaseWorkspace(context);
      if (id === 'new') return editConnection();
      const connection = profile || connections.find(c => encodeURIComponent(c.id) === id);
      if (!connection) return unavailable();
      if (mode === 'edit') return editConnection(connection);
      return databasePage(connection);
    }
    if (tab === 'users') return usersPage(users, roles);
    if (tab === 'roles') {
      page('Roles', 'Members inherit every app, database, dashboard and AI policy in a role.', button('Create role', () => go('roles/new'), true, 'add'));
      body.append(searchList('roles', roles.map(role => directoryRow({
        name: role.name, subtitle: count(role.dashboards.length, 'dashboard'), glyph: 'administration',
        status: count(role.user_ids.length, 'member'), detail: roleSummary(role),
        action: editButton(role.name, () => go(`roles/${encodeURIComponent(role.id)}`)),
      })), 'No roles yet. Create a role to share permissions with a team.'));
    } else if (tab === 'databases') {
      page('Databases', 'Manage PostgreSQL logins and approved SQLite datasets.',
        button('Add PostgreSQL profile', () => go('databases/new'), true, 'add'));
      body.append(el('div', {
        className: 'account-actions admin-database-actions',
      }, [
        button('SQLite snapshots', () => go('databases/snapshots'), false, 'database'),
        button('SQLite working copies', () => go('databases/working-copies'), false, 'edit'),
      ]));
      const roleCounts = new Map();
      for (const role of roles) {
        for (const grant of role.connections) {
          if (grant.owner_id === POOL) roleCounts.set(grant.connection_id, (roleCounts.get(grant.connection_id) || 0) + 1);
        }
      }
      body.append(searchList('databases', connections.map(c => directoryRow({
        name: c.name, subtitle: `${c.database} · ${c.username}@${c.host}`, glyph: 'database',
        detail: `PostgreSQL · ${count(roleCounts.get(c.id) || 0, 'role')}`,
        status: c.credentialStored ? 'Credential stored' : 'Credential missing', warning: !c.credentialStored,
        action: button('Manage access', () => go(`databases/${encodeURIComponent(c.id)}`)),
      })), 'No PostgreSQL profiles yet. Add an existing login to share it with users.'));
    } else if (tab === 'ai') {
      page('AI Connections', 'Connect a provider here, then grant access through a user or role. App and database permissions still apply.');
      body.append(module.providerPanels(signal, providerAccess));
    } else if (tab === 'diagnostics') {
      page('Diagnostics', 'Inspect how this installation handles requests and database operations.');
      for (const [name, description, url] of [['Live system map','Follow request journeys through the application.','/system-map'],['API lens','Inspect routes and request contracts.','/api-map'],['Database lens','Trace application calls into database operations.','/db-map']]) {
        body.append(record(name, description, '', el('a', { className: 'ui-button', text: `Open ${name}`, attrs: { href: url } })));
      }
    } else page('Page unavailable', 'Choose an administration section to continue.');
  }

  function dispose() {
    disposed = true;
    controller?.abort();
    window.removeEventListener('beforeunload', leaveWarning);
    window.removeEventListener('hashchange', hashChanged);
    document.removeEventListener('click', navigate);
    document.body.replaceChildren(el('p', { text: 'Session changed.', attrs: { role: 'status' } }));
  }
  function leaveAdministration(status) {
    if (disposed) return;
    dispose();
    location.replace(status === 401 ? loginUrl() : '/account');
  }
  window.addEventListener('schemii:sessionchange', dispose, { once: true });
  window.addEventListener('beforeunload', leaveWarning);
  window.addEventListener('hashchange', hashChanged);
  document.addEventListener('click', navigate);
  await render(location.hash.slice(1) || 'users');
}
