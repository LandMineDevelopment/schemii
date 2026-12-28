const el = id => document.getElementById(id);
const fromAdmin = location.hash === '#admin';
if (fromAdmin) {
  el('back').href = '/admin#ai';
  el('back').textContent = '← Back to AI Connections';
}

let loginId = null;
let timer;
let version = 0;
async function api(path, method = 'GET') {
  const response = await fetch(`/api/v1/ai/prototype/${path}`, {
    method, cache: 'no-store', signal: AbortSignal.timeout(12_000),
  });
  const body = await response.json();
  if (!response.ok) throw new Error(body.error?.message || body.message || 'Request failed. Please try again.');
  return body;
}
function closePrompt() {
  clearTimeout(timer);
  loginId = null;
  el('device').hidden = true;
  el('cancel').hidden = true;
}
function status(message, state = 'busy') {
  el('status').textContent = message;
  el('status').classList.toggle('error', state === 'unknown');
  el('retry').hidden = state !== 'unknown';
  el('connect').hidden = state !== 'connected' && state !== 'disconnected';
  el('connect').textContent = state === 'connected' ? 'Reconnect Codex' : 'Connect Codex';
  el('disconnect').hidden = state !== 'connected';
}
function error(epoch, e) {
  if (epoch !== version) return;
  closePrompt();
  status(`Couldn’t confirm your Codex connection. ${e.message}`, 'unknown');
}
async function refresh(epoch) {
  if (epoch !== version) return;
  status('Checking connection…');
  const { credentials } = await api('credentials');
  if (epoch !== version) return;
  // Other personal providers, including an OpenAI API key, use the same list.
  const connected = credentials.some(item => item.provider_id === 'openai-codex'
    && item.credential_id === 'codex-prototype' && item.connected);
  if (connected) {
    status('Personal Codex connected.' + (fromAdmin ? ' Return to AI Connections to share your sign-in.' : ''), 'connected');
  } else status('No personal Codex account connected.', 'disconnected');
}
async function poll(epoch) {
  try {
    const state = await api(`logins/${encodeURIComponent(loginId)}`);
    if (epoch !== version) return;
    if (state.status === 'succeeded') { closePrompt(); await refresh(epoch); return; }
    if (state.status !== 'pending') throw new Error(state.message || 'Sign-in expired. Start again.');
    if (state.verificationUrl && state.userCode) {
      el('code').textContent = state.userCode;
      el('authorize').href = state.verificationUrl;
      el('device').hidden = false;
      status('Waiting for you to authorize at OpenAI…');
    }
    timer = setTimeout(() => poll(epoch), 2000);
  } catch (e) { error(epoch, e); }
}
el('connect').onclick = async () => {
  const epoch = ++version;
  closePrompt();
  status('Preparing a secure device sign-in…');
  try {
    const result = await api('login', 'POST');
    if (epoch !== version) return;
    loginId = result.id;
    el('cancel').hidden = false;
    poll(epoch);
  } catch (e) { error(epoch, e); }
};
el('cancel').onclick = async () => {
  const epoch = ++version;
  const id = loginId;
  closePrompt();
  status('Cancelling sign-in…');
  try {
    if (id) await api(`logins/${encodeURIComponent(id)}`, 'DELETE');
    await refresh(epoch);
  } catch (e) { error(epoch, e); }
};
el('disconnect').onclick = async () => {
  if (!confirm('Disconnect personal Codex for this Schemii account? Your assistants will lose this connection.')) return;
  const epoch = ++version;
  closePrompt();
  status('Disconnecting Codex…');
  try { await api('credentials', 'DELETE'); await refresh(epoch); } catch (e) { error(epoch, e); }
};
async function checkConnection(event) {
  const epoch = ++version;
  try { await refresh(epoch); } catch (e) { error(epoch, e); }
  if (event && epoch === version && document.activeElement === document.body) {
    (el('retry').hidden ? el('connect') : el('retry')).focus();
  }
}
el('retry').onclick = checkConnection;
void checkConnection();
