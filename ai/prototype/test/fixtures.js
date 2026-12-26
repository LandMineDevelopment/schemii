import assert from 'node:assert/strict';
import { EventEmitter } from 'node:events';
import { Readable } from 'node:stream';
import { createHandler } from '../server.js';

export function assertFields(actual, expected, label) {
  for (const [key, value] of Object.entries(expected)) assert.equal(actual[key], value, label ?? key);
}

export function sidecar(services) {
  const secret = 'test-secret';
  const handler = createHandler({ secret, ...services });
  return async (url, body, { token = secret, output = new EventEmitter() } = {}) => {
    const payload = typeof body === 'string' ? body : JSON.stringify(body);
    const request = Readable.from([Buffer.from(payload ?? '')]);
    request.method = body === undefined ? 'GET' : 'POST';
    request.url = url;
    request.headers = { authorization: `Bearer ${token}`, 'content-type': 'application/json' };
    let response;
    output.writeHead = (status, headers) => Object.assign(output, { status, headers });
    output.end = data => { response = data; };
    await handler(request, output);
    const { status, headers } = output;
    if (url === '/turns' && status === 200 && headers['Content-Type'] === 'application/x-ndjson'
      && response === undefined) return { status };
    return { status, data: JSON.parse(response) };
  };
}

export function accessToken(owner, header = 'header') {
  const claims = { 'https://api.openai.com/auth': { chatgpt_account_id: owner } };
  return `${header}.${Buffer.from(JSON.stringify(claims)).toString('base64url')}.signature`;
}

export const codexCredential = (access, refresh, expires = Date.now() + 3600000) =>
  ({ type: 'oauth', access, refresh, expires });

export const rotatedToken = (owner, refresh_token = `rotated-${owner}`) =>
  Response.json({ access_token: accessToken(owner), refresh_token, expires_in: 3600 });

export function ambientKey(t, name, value) {
  const previous = process.env[name];
  process.env[name] = value;
  t.after(() => {
    if (previous === undefined) delete process.env[name];
    else process.env[name] = previous;
  });
}

// Inject run directly or mock only fetch to exercise the SDK's own cancellation.
export function stalled({ mockFetch, error = new DOMException('Cancelled', 'AbortError') }) {
  const started = Promise.withResolvers();
  const run = (input, init) => new Promise((_, reject) => {
    const signal = init?.signal ?? input.signal;
    const abort = () => reject(error);
    if (signal.aborted) abort();
    else signal.addEventListener('abort', abort, { once: true });
    started.resolve(signal);
  });
  return { run, started: started.promise, fetch: mockFetch?.method(globalThis, 'fetch', run) };
}

export async function assertRevocation(service, pending, signal, generation) {
  for (const [cutoff, aborted] of [[2, false], [generation, true]]) {
    service.remove({ owner: 'alice', credentialId: 'personal', generation: cutoff });
    assert.equal(signal.aborted, aborted);
  }
  assert.equal((await pending).code, 'cancelled');
  assert.equal(await service.vault.read('alice', 'personal', 'openai'), undefined);
}

export function sse(events) {
  return new Response(events.map(event => `event: ${event.type}\ndata: ${JSON.stringify(event)}\n\n`).join(''), {
    headers: { 'content-type': 'text/event-stream' },
  });
}

export function textResponse(text, { id = 'msg_test', output_index = 0, prefix } = {}) {
  const item = { id, type: 'message', role: 'assistant', content: [] };
  const content = [{ type: 'output_text', text, annotations: [] }];
  return sse([
    ...(prefix ?? [{ type: 'response.created', response: { id: 'resp_test' } }]),
    { type: 'response.output_item.added', output_index, item },
    { type: 'response.output_text.delta', output_index, content_index: 0, delta: text },
    { type: 'response.output_item.done', output_index, item: { ...item, content } },
    { type: 'response.completed', response: { id: 'resp_test', status: 'completed' } },
  ]);
}
