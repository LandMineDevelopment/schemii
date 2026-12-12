import { loginUrl } from './login-return.js';
import { ApiError, requestJson } from './http.js';
import { element as el } from './dom.js';
import { button, field, formWithSubmit, icon, link } from './accounts-controls.js';
import { canAccessProduct, landingPath, signInDestination, signOut, sessionChanged } from './accounts-session.js';

const main = document.getElementById('accounts-main');
const nav = document.getElementById('account-navigation');
const mobileNav = document.getElementById('account-mobile-navigation');
const AUTH = '/api/v1/auth';
const signingIn = location.pathname === '/login';
document.body.classList.toggle('account-entry', signingIn);

function signInErrorMessage(error) {
  if (error instanceof ApiError) {
    if (error.code === 'invalid_credentials' && error.status === 401) return 'Incorrect username or password. Check both fields and try again.';
    if (error.code === 'sign_in_rate_limited' && error.status === 429) return 'Too many sign-in attempts. Try again in 15 minutes.';
    if (error.code === 'network_error' || error.code === 'request_timeout') return 'Could not reach the sign-in service. Check your connection and try again.';
    if (error.status >= 500) return 'The sign-in service is unavailable. Try again shortly.';
  }
  return error.message;
}

const passwordField = (name, current = false) => field(name, {
  type: 'password', autocomplete: current ? 'current-password' : 'new-password',
  minLength: current ? undefined : 12, maxLength: 256, glyph: 'key',
});

function login({ setup_required: setup }) {
  document.title = `${setup ? 'Set up' : 'Sign in'} · Schemii`;
  const username = field('Username', { autocomplete: 'username', maxLength: 64, glyph: 'account' });
  username.input.autocapitalize = 'none';
  username.input.spellcheck = false;
  const password = passwordField('Password', !setup);
  const fields = [];
  let display, token;
  if (setup) {
    token = field('Setup token', { type: 'password', maxLength: 512, glyph: 'administration' });
    display = field('Display name', { autocomplete: 'name', maxLength: 128, glyph: 'edit' });
    fields.push(token.node, display.node);
    const hint = el('small', { text: 'Use at least 12 characters.', attrs: { id: 'password-hint' } });
    password.input.setAttribute('aria-describedby', hint.id);
    fields.push(username.node, password.node, hint);
  } else fields.push(username.node, password.node);

  const form = formWithSubmit(setup ? 'Create administrator account' : 'Sign in', async () => {
    const body = { username: username.input.value.trim(), password: password.input.value };
    if (setup) {
      body.display_name = display.input.value.trim();
      body.setup_token = token.input.value;
    }
    const account = await requestJson(`${AUTH}/${setup ? 'setup' : 'login'}`, { method: 'POST', body });
    sessionChanged();
    location.replace(signInDestination(account));
  }, fields, { failure: setup ? undefined : signInErrorMessage, busy: setup ? 'Creating account…' : 'Signing in…' });

  main.replaceChildren(
    el('span', { className: 'ui-eyebrow', text: setup ? 'First-time setup' : 'Workspace sign-in' }),
    el('h1', { text: setup ? 'Create your administrator account' : 'Welcome back' }),
    el('p', { text: setup ? 'Use your installation’s setup token to create the first account and manage access.' : 'Sign in to your reports and database tools.' }),
    form,
  );
}

function navigation(account, apps) {
  const destination = (name, path, glyph) => {
    const item = link(name, path);
    item.prepend(icon(glyph));
    if (location.pathname === path) item.setAttribute('aria-current', 'page');
    return item;
  };
  const personal = destination('Account', '/account', 'account');
  personal.classList.add('account-home');
  const logout = button('Sign out', async () => {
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

function accountPage(account, apps) {
  const { user } = account;
  const current = passwordField('Current password', true);
  const password = passwordField('New password');
  const confirmation = passwordField('Confirm new password');
  const form = formWithSubmit('Change password', async () => {
    if (password.input.value !== confirmation.input.value) throw new Error('The new passwords do not match.');
    await requestJson(`${AUTH}/change-password`, { method: 'POST', body: { current_password: current.input.value, password: password.input.value } });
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

async function initialize() {
  main.replaceChildren(el('p', { text: 'Loading your account…', attrs: { role: 'status' } }));
  try {
    const status = await requestJson(`${AUTH}/status`);
    if (!status.authenticated) return signingIn ? login(status) : location.replace(loginUrl());
    const account = await requestJson(`${AUTH}/me`);
    if (signingIn) return location.replace(signInDestination(account));
    document.querySelector('.accounts-header .ui-brand').href = landingPath(account);
    const apps = [
      ['schemii', 'Schemii', '/', 'Schema design and SQL'],
      ['schemoo', 'Schemoo', '/schemoo', 'Semantic models'],
      ['schemer', 'Schemer', '/schemer', account.capabilities?.includes('schemer:author') ? 'View and edit dashboards' : 'View shared dashboards'],
    ].filter(([product]) => canAccessProduct(account, product));
    navigation(account, apps);
    const { installProductNavigation } = await import('./product-navigation.js');
    if (!mobileNav.hasChildNodes()) installProductNavigation(mobileNav, { account });
    if (location.pathname !== '/admin') return accountPage(account, apps);
    if (!account.is_admin) throw new Error('Administrator access is required.');
    main.firstChild.textContent = 'Loading administration…';
    const { loadAdministration } = await import('./admin-workspace.js');
    await loadAdministration(main);
  } catch (e) {
    main.replaceChildren(el('h1', { text: 'Account unavailable' }),
      el('p', { text: e.message, attrs: { role: 'alert' } }), button('Try again', initialize, false, 'refresh'));
  }
}

void initialize();
