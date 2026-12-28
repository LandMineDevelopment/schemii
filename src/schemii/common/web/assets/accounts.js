import { loginUrl } from './login-return.js';
import { ApiError, requestJson } from './http.js';
import { element as el } from './dom.js';
import { button, field, formWithSubmit, passwordField } from './accounts-controls.js';
import { currentAccount, signInDestination, sessionChanged } from './accounts-session.js';

const main = document.getElementById('accounts-main');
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

function login({ setup_required: setup }) {
  document.title = `${setup ? 'Set up' : 'Sign in'} · Schemii`;
  const username = field('Username', { autocomplete: 'username', maxLength: 64, glyph: 'account' });
  username.input.autocapitalize = 'none';
  username.input.spellcheck = false;
  const password = passwordField('Password', !setup);
  const fields = [username.node, password.node];
  let display, token;
  if (setup) {
    token = field('Setup token', { type: 'password', maxLength: 512, glyph: 'administration' });
    display = field('Display name', { autocomplete: 'name', maxLength: 128, glyph: 'edit' });
    fields.unshift(token.node, display.node);
    const hint = el('small', { text: 'Use at least 12 characters.', attrs: { id: 'password-hint' } });
    password.input.setAttribute('aria-describedby', hint.id);
    fields.push(hint);
  }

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

async function initialize() {
  main.replaceChildren(el('p', { text: 'Loading your account…', attrs: { role: 'status' } }));
  try {
    if (signingIn) {
      const status = await requestJson(`${AUTH}/status`);
      if (!status.authenticated) return login(status);
    }
    const account = await currentAccount();
    if (signingIn) return location.replace(signInDestination(account));
    const { showAccount } = await import('./accounts-settings.js');
    if (location.pathname !== '/admin') return showAccount(account, main);
    if (!account.is_admin) throw new Error('Administrator access is required.');
    main.firstChild.textContent = 'Loading administration…';
    const { loadAdministration } = await import('./admin-workspace.js');
    await loadAdministration(main, account, (updated, beforeSignOut) => showAccount(updated, main, beforeSignOut));
  } catch (e) {
    if (e.status === 401 && !signingIn) return location.replace(loginUrl());
    main.replaceChildren(el('h1', { text: 'Account unavailable' }),
      el('p', { text: e.message, attrs: { role: 'alert' } }), button('Try again', initialize, false, 'refresh'));
  }
}

void initialize();
