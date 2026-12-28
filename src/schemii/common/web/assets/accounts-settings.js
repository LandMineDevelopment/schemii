import { requestJson } from './http.js';
import { element as el } from './dom.js';
import { button, formWithSubmit, icon, link, passwordField } from './accounts-controls.js';
import { canAccessProduct, landingPath, sessionChanged, signOut } from './accounts-session.js';
import { installProductNavigation } from './product-navigation.js';

const nav = document.getElementById('account-navigation');
const mobileNav = document.getElementById('account-mobile-navigation');

function navigation(account, apps, beforeSignOut) {
  const destination = (name, path, glyph) => {
    const item = link(name, path);
    item.prepend(icon(glyph));
    if (location.pathname === path) item.setAttribute('aria-current', 'page');
    return item;
  };
  const personal = destination('Account', '/account', 'account');
  personal.classList.add('account-home');
  const logout = button('Sign out', async () => {
    if (beforeSignOut && !await beforeSignOut()) return;
    logout.disabled = true;
    try { await signOut(); }
    catch {
      logout.disabled = false;
      const error = el('p', { className: 'account-error', text: 'Couldn’t sign out. Check your connection and try again.', attrs: { role: 'alert' } });
      nav.after(error);
      logout.addEventListener('click', () => error.remove(), { once: true });
    }
  }, false, 'sign-out');
  nav.replaceChildren(...apps.map(([id, name, path]) => destination(name, path, id)), personal);
  if (account.is_admin) nav.append(destination('Administration', '/admin', 'administration'));
  nav.append(logout);
}

function accountPage(main, account, apps) {
  const { user } = account;
  const current = passwordField('Current password', true);
  const password = passwordField('New password');
  const confirmation = passwordField('Confirm new password');
  const form = formWithSubmit('Change password', async () => {
    if (password.input.value !== confirmation.input.value) throw new Error('The new passwords do not match.');
    await requestJson('/api/v1/auth/change-password', { method: 'POST', body: { current_password: current.input.value, password: password.input.value } });
    sessionChanged();
    location.replace('/login');
  }, [current.node, password.node, confirmation.node], { reset: true, busy: 'Changing password…' });
  const access = el('section', { className: 'account-access' }, [el('h2', { text: 'Application access' })]);
  for (const [id, name, href, description] of apps) {
    access.append(el('a', { attrs: { href } }, [
      icon(id), el('span', {}, [el('strong', { text: name }), el('small', { text: description })]), icon('later'),
    ]));
  }
  if (!apps.length) access.append(el('p', { text: 'No applications assigned. Contact an administrator for access.' }));
  main.className = 'account-settings';
  main.replaceChildren(
    el('div', { className: 'account-profile' }, [
      el('span', { className: 'ui-eyebrow', text: 'Personal account' }),
      el('h1', { text: user.display_name || user.username }),
      el('p', {}, [el('code', { text: user.username }), account.is_admin ? ' · Administrator' : '']),
      access,
    ]),
    el('section', { className: 'account-security' }, [
      el('h2', {}, [icon('administration'), 'Change password']),
      el('p', { text: 'Use at least 12 characters. Changing your password ends all sessions. Sign in again with your new password.' }),
      form,
    ]),
  );
}

export function showAccount(account, main, beforeSignOut) {
  const apps = [
    ['schemii', 'Schemii', '/', 'Schema design and SQL'],
    ['schemoo', 'Schemoo', '/schemoo', 'Semantic models'],
    ['schemer', 'Schemer', '/schemer', account.capabilities?.includes('schemer:author') ? 'View and edit dashboards' : 'View shared dashboards'],
  ].filter(([product]) => canAccessProduct(account, product));
  document.querySelector('.accounts-header .ui-brand').href = landingPath(account);
  navigation(account, apps, beforeSignOut);
  installProductNavigation(mobileNav, { account, beforeSignOut });
  if (location.pathname !== '/admin') accountPage(main, account, apps);
}
