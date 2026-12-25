import { EventEmitter } from 'node:events';
import { Readable } from 'node:stream';
import { createHandler } from '../server.js';

export function sidecar(services) {
  const secret = 'test-secret';
  const handler = createHandler({ secret, ...services });
  return async (url, body, { token = secret, output = new EventEmitter() } = {}) => {
    const payload = typeof body === 'string' ? body : JSON.stringify(body);
    const request = Readable.from([Buffer.from(payload ?? '')]);
    request.method = body === undefined ? 'GET' : 'POST';
    request.url = url;
    request.headers = { authorization: `Bearer ${token}`, 'content-type': 'application/json' };
    const result = {};
    const onHead = output.writeHead?.bind(output);
    let streaming = false;
    let response;
    output.writeHead = (status, headers) => {
      result.status = status;
      streaming = url === '/turns' && status === 200 && headers['Content-Type'] === 'application/x-ndjson';
      onHead?.(status, headers);
    };
    output.end = data => { response = data; };
    await handler(request, output);
    if (!streaming || response !== undefined) result.data = JSON.parse(response);
    return result;
  };
}

export function accessToken(owner, header = 'header') {
  const claims = { 'https://api.openai.com/auth': { chatgpt_account_id: owner } };
  return `${header}.${Buffer.from(JSON.stringify(claims)).toString('base64url')}.signature`;
}

export function ambientKey(t, name, value) {
  const previous = process.env[name];
  process.env[name] = value;
  t.after(() => {
    if (previous === undefined) delete process.env[name];
    else process.env[name] = previous;
  });
}

// Leave the real SDK in charge of transport cancellation.
export function stalledFetch(t, error = new DOMException('Cancelled', 'AbortError')) {
  const started = Promise.withResolvers();
  const fetch = t.mock.method(globalThis, 'fetch', (input, init) => new Promise((_, reject) => {
    const signal = init?.signal ?? input.signal;
    const abort = () => reject(error);
    if (signal.aborted) abort();
    else signal.addEventListener('abort', abort, { once: true });
    started.resolve(signal);
  }));
  return { fetch, started: started.promise };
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
