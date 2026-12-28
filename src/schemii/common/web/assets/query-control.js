import { ownerAction, requestJson } from './http.js';

const endpoint = '/api/v1/common/query-controls';
const pause = ms => new Promise(resolve => setTimeout(resolve, ms));
const states = new Set(['active', 'requested', 'confirmed', 'completed', 'unconfirmed']);
export const stopText = state => ({
  confirmed: 'Stop confirmed.',
  completed: 'Finished before Stop took effect.',
  requested: 'Stop requested. Waiting for confirmation.',
}[state] || 'Stop could not be confirmed. Check activity before running again.');

export function receiptState(receipt) {
  if (receipt?.status === 'cancelled') return 'confirmed';
  if (['succeeded', 'failed'].includes(receipt?.status)) return 'completed';
  return ['reserved', 'running'].includes(receipt?.status) ? 'requested' : 'unconfirmed';
}

// Each instance identifies one HTTP dispatch. A Stop never targets the next
// request, even when the same tab or native session is reused.
export class QueryControl {
  constructor(send = requestJson) { this.send = send; }
  async reserve(path, method) {
    if (this.booking) throw new Error('This request already has a control.');
    this.ensureActive();
    this.booking = this.send(endpoint, { method: 'POST', body: { path: path.split('?')[0], method } });
    const { id } = await this.booking;
    if (!/^ctl_[a-f0-9]{32}$/.test(id)) throw new Error('Could not prepare Stop for this request.');
    this.id = id;
    this.ensureActive();
    return id;
  }
  ensureActive() {
    if (this.stopping) throw new Error(stopText('requested'));
  }
  async state(method = 'GET') {
    if (!this.id) return 'unconfirmed';
    try {
      const { state } = await this.send(endpoint + '/' + this.id, { method, timeoutMs: 3500 });
      if (states.has(state)) return state;
    } catch { /* An interrupted reply cannot confirm a Stop. */ }
    return 'unconfirmed';
  }
  stop() { return this.stopping ||= this.requestStop(); }
  async requestStop() {
    // No server operation can have started while waiting for local validation.
    if (!this.booking) return 'confirmed';
    try { await this.booking; } catch { return 'unconfirmed'; }
    let state = await this.state('DELETE');
    if (state === 'unconfirmed') state = await this.state(); // recover a lost reply without resending
    for (let attempt = 0; state === 'requested' && attempt < 5; attempt++) {
      await pause(300);
      state = await this.state();
    }
    return state === 'active' ? 'unconfirmed' : state;
  }
  listen(signal) {
    const stop = () => { void this.stop(); };
    if (signal?.aborted) stop();
    else signal?.addEventListener('abort', stop, { once: true });
    return () => signal?.removeEventListener('abort', stop);
  }
}

export async function queryJson(path, { signal, ...options }) {
  const control = new QueryControl(), detach = control.listen(signal);
  try {
    // Consume a POST's reservation receipt even if Stop raced its response.
    return await requestJson(path, { ...options, control, signal: options.method === 'POST' ? null : signal });
  } catch (error) {
    if (error.code === 'request_timeout') void control.stop();
    if (control.stopping) throw Object.assign(new Error(stopText(await control.stopping)), { stopped: true });
    throw error;
  } finally { detach(); }
}

// File uploads retain their native streaming body and progress events.
export async function transferRequest(path, method, control, signal, body) {
  const id = await control.reserve(path, method);
  const action = await ownerAction(path, method, body, signal);
  signal?.throwIfAborted();
  control.ensureActive();
  return { url: action || path, method: action ? 'POST' : method, headers: { 'Query-Control': id } };
}

export async function controlledDownload(path, { body, signal, current, control, update }) {
  const method = body === undefined ? 'GET' : 'POST';
  const detach = control.listen(signal);
  try {
    const id = await control.reserve(path, method);
    const action = await ownerAction(path, method, body, signal);
    if (!current()) return control.stop();
    control.ensureActive();
    const form = document.createElement('form');
    form.hidden = true; form.method = 'POST'; form.action = action || path; form.target = '_blank'; form.rel = 'noopener';
    const add = (name, value) => {
      const field = document.createElement('input');
      field.type = 'hidden'; field.name = name; field.value = value; form.append(field);
    };
    add('control', id);
    if (body !== undefined) add('payload', JSON.stringify(body));
    document.body.append(form);
    try { form.submit(); } finally { form.remove(); }
    update?.('Preparing download…');
    while (!control.stopping && current()) {
      await pause(1000);
      const state = await control.state();
      if (state === 'requested') update?.(stopText(state));
      else if (state !== 'active') return state;
    }
    return control.stop();
  } catch (error) {
    if (control.stopping) return control.stopping;
    throw error;
  } finally { detach(); }
}
