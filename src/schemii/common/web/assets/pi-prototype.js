const el = id => document.getElementById(id);
let loginId = null;
let timer;
let version = 0;
async function api(path, method = 'GET') {
  const response = await fetch(`/api/v1/ai/prototype/${path}`, { method, cache: 'no-store' });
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
function error(epoch, e) {
  if (epoch !== version) return;
  closePrompt();
  el('status').textContent = e.message;
  el('connect').disabled = false;
}
async function refresh(epoch) {
  if (epoch !== version) return;
  const { credentials } = await api('credentials');
  if (epoch !== version) return;
  const connected = credentials.length > 0;
  el('status').textContent = connected ? 'Connected. Credentials are encrypted on this server.' : 'No prototype account connected. Connect again if your credentials expired after inactivity.';
  el('connect').textContent = connected ? 'Reconnect Codex' : 'Connect Codex';
  el('connect').disabled = false;
  el('disconnect').hidden = !connected;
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
      el('status').textContent = 'Waiting for you to authorize at OpenAI…';
    }
    timer = setTimeout(() => poll(epoch), 2000);
  } catch (e) { error(epoch, e); }
}
el('connect').onclick = async () => {
  const epoch = ++version;
  closePrompt();
  el('connect').disabled = true;
  el('status').textContent = 'Preparing a secure device sign-in…';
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
  try {
    if (id) await api(`logins/${encodeURIComponent(id)}`, 'DELETE');
    await refresh(epoch);
  } catch (e) { error(epoch, e); }
};
el('disconnect').onclick = async () => {
  if (!confirm('Remove this prototype account from Schemii? Existing OpenCode chat is unaffected.')) return;
  const epoch = ++version;
  closePrompt();
  try { await api('credentials', 'DELETE'); await refresh(epoch); } catch (e) { error(epoch, e); }
};
const initial = version;
refresh(initial).catch(e => error(initial, e));
