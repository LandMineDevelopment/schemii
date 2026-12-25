import assert from 'node:assert/strict';
import { test } from 'node:test';
import { EventEmitter } from 'node:events';
import { TurnService, supportedModels } from '../turns.js';
import { TurnError } from '../runtime.js';
import { accessToken, ambientKey, sidecar, stalledFetch, textResponse } from './fixtures.js';

const context = { messages: [{ role: 'user', content: 'Hello', timestamp: 0 }], tools: [] };
const input = (extra = {}) => ({ owner: 'alice', turnId: 'turn1', credentialId: 'personal',
  providerId: 'openai', modelId: 'gpt-4o-mini', generation: 1,
  credential: { type: 'api_key', key: 'fake-private-key' }, context, ...extra });
const zen = (key = 'owner-zen-key') => ({
  providerId: 'opencode', modelId: 'big-pickle', credential: { type: 'api_key', key },
});

async function runTurn(service, extra, events = []) {
  await service.run(input(extra), { emit: event => events.push(event) });
  return events.at(-1);
}

test('turn service streams real SDK text and forgets credentials after private terminal', async t => {
  const service = new TurnService({ providerIds: ['openai'] });
  t.mock.method(globalThis, 'fetch', async (url, options) => {
    const request = new Request(url, options);
    assert.equal(request.headers.get('authorization'), 'Bearer fake-private-key');
    return textResponse('Hello user');
  });
  const events = [];
  const terminal = await runTurn(service, {}, events);
  assert.equal(events[0].type, 'text');
  assert.equal(terminal.text, 'Hello user');
  assert.equal(terminal.credential.key, 'fake-private-key');
  assert.equal(terminal.generation, 1);
  assert.equal(await service.vault.read('alice', 'personal', 'openai'), undefined);
});

test('same identity rejects overlap; owner-scoped cancel aborts actual SDK HTTP', async t => {
  const service = new TurnService({ providerIds: ['openai'] });
  const { started } = stalledFetch(t, new Error('fake-private-failure'));
  const running = runTurn(service);
  await started;
  await assert.rejects(runTurn(service, { turnId: 'other' }), { code: 'busy',
    limit: { name: 'credential_overlap_guard', configured: 1, observed: 1 } });
  assert.throws(() => service.cancel({ owner: 'bob', turnId: 'turn1' }), { code: 'not_found' });
  service.cancel({ owner: 'alice', turnId: 'turn1' });
  const terminal = await running;
  assert.equal(terminal.code, 'cancelled');
  assert.doesNotMatch(terminal.message, /private/);
  assert.equal(terminal.credential.key, 'fake-private-key');
});

test('credential removal aborts only the matching identity and revoked generation', async () => {
  const entered = Promise.withResolvers();
  const runner = { async run({ signal }) {
    entered.resolve(signal);
    await new Promise(resolve => signal.addEventListener('abort', resolve, { once: true }));
    throw new Error('private');
  } };
  const service = new TurnService({ runner, providerIds: ['openai'] });
  const running = runTurn(service, { generation: 5 });
  const signal = await entered.promise;
  service.remove({ owner: 'bob', credentialId: 'personal', generation: 5 });
  service.remove({ owner: 'alice', credentialId: 'personal', generation: 2 });
  assert.equal(signal.aborted, false);
  service.remove({ owner: 'alice', credentialId: 'personal', generation: 5 });
  assert.equal(signal.aborted, true);
  const terminal = await running;
  assert.equal(terminal.code, 'cancelled');
  assert.equal(await service.vault.read('alice', 'personal', 'openai'), undefined);
  assert.throws(() => service.cancel({ owner: 'alice', turnId: 'turn1' }), { code: 'not_found' });
});

test('credential removal requires an explicit valid generation', () => {
  const service = new TurnService();
  for (const generation of [undefined, null, true, '1', 0, -1, 1.5, Number.MAX_SAFE_INTEGER + 1]) {
    assert.throws(() => service.remove({ owner: 'alice', credentialId: 'personal', generation }),
      { code: 'invalid_request' });
  }
});

for (const operation of ['turn', 'refresh']) {
  test(`removal before or during credential loading prevents stale ${operation} dispatch only`, async () => {
    let dispatches = 0;
    const service = new TurnService({
      runner: { async run() { dispatches++; return { text: 'answer' }; } },
      discover: async () => { dispatches++; return []; },
    });
    const request = (generation, owner = 'alice') => operation === 'refresh'
      ? service.refreshModels(input({ generation, owner }))
      : runTurn(service, { generation, owner });
    // Both paths register the identity synchronously, then await the vault write.
    const stale = request(2);
    const revoked = { owner: 'alice', credentialId: 'personal', generation: 2 };
    service.remove(revoked);
    const result = await stale;
    assert.equal(dispatches, 0);
    assert.equal(result.code, 'cancelled');
    assert.equal(await service.vault.read('alice', 'personal', 'openai'), undefined);
    // A small removal can overtake an older request still uploading its body.
    service.remove({ ...revoked, generation: 3 });
    service.remove(revoked);
    assert.equal((await request(3)).code, 'cancelled');
    assert.equal(dispatches, 0);
    assert.equal((await request(3, 'bob')).type, 'result');
    const fresh = request(4);
    service.remove(revoked);
    assert.equal((await fresh).type, 'result');
    assert.equal(dispatches, 2);
  });
}

test('runtime capacity descriptor reaches the private terminal without query context', async () => {
  const limit = { name: 'maximum_concurrent_turns_per_user', configured: 2, observed: 2 };
  const service = new TurnService({ providerIds: ['openai'], runner: {
    async run() { throw new TurnError('busy', limit); },
  } });
  const terminal = await runTurn(service);
  assert.equal(terminal.code, 'busy');
  assert.deepEqual(terminal.limit, limit);
  assert.equal(JSON.stringify(terminal.limit).includes('Hello'), false);
});

test('actual Codex OAuth refresh survives inference error in private terminal only', async t => {
  const modelId = supportedModels().models.find(model => model.providerId === 'openai-codex').id;
  t.mock.method(globalThis, 'fetch', async (url, init) => {
    if (String(url) === 'https://auth.openai.com/oauth/token') {
      return Response.json({ access_token: accessToken('alice'), refresh_token: 'rotated-secret', expires_in: 3600 });
    }
    return new Response('private-provider-diagnostic', { status: 400 });
  });
  const terminal = await runTurn(new TurnService(), {
    providerId: 'openai-codex', modelId,
    credential: { type: 'oauth', access: 'expired', refresh: 'old-secret', expires: 0 },
  });
  assert.equal(terminal.type, 'error');
  assert.equal(terminal.credential.refresh, 'rotated-secret');
  assert.doesNotMatch(terminal.message, /private|secret/);
});

test('model discovery exposes only supported model metadata without auth', () => {
  const result = supportedModels();
  for (const id of ['openai-codex', 'openai', 'opencode']) {
    assert.ok(result.models.some(model => model.providerId === id), id);
  }
  assert.ok(result.models.every(model => Object.keys(model).sort().join(',') === 'contextWindow,id,maxOutputTokens,name,providerId,reasoningLevels'));
});

test('default production service supports OpenAI API keys', async t => {
  t.mock.method(globalThis, 'fetch', async () => textResponse('API-key answer'));
  const terminal = await runTurn(new TurnService());
  assert.equal(terminal.type, 'result');
  assert.equal(terminal.text, 'API-key answer');
});

function zenResponse(delta, finishReason) {
  const chunks = [
    { id: 'chat', choices: [{ index: 0, delta, finish_reason: null }] },
    { id: 'chat', choices: [{ index: 0, delta: {}, finish_reason: finishReason }] },
  ];
  const data = chunks.map(chunk => `data: ${JSON.stringify(chunk)}\n\n`).join('');
  return new Response(data + 'data: [DONE]\n\n', { headers: { 'content-type': 'text/event-stream' } });
}

test('Zen actual SDK accepts ordinary JSON Schema defs and oneOf without TypeBox symbols', async t => {
  const parameters = { type: 'object', properties: { action: { oneOf: [
    { $ref: '#/$defs/Create' }, { $ref: '#/$defs/Remove' },
  ] } }, required: ['action'], additionalProperties: false,
  $defs: { Create: { type: 'object', properties: { name: { type: 'string' } }, required: ['name'] },
    Remove: { type: 'object', properties: { id: { type: 'integer' } }, required: ['id'] } } };
  let outgoing;
  t.mock.method(globalThis, 'fetch', async (url, init) => {
    outgoing = await new Request(url, init).json();
    return zenResponse({ tool_calls: [{
      index: 0, id: 'call1', type: 'function',
      function: { name: 'propose', arguments: '{"action":{"name":"test"}}' },
    }] }, 'tool_calls');
  });
  const tools = [{ name: 'propose', description: 'Propose a change', parameters }];
  const terminal = await runTurn(new TurnService(), { ...zen(), context: { ...context, tools } });
  assert.deepEqual(outgoing.tools[0].function.parameters, parameters);
  assert.equal(terminal.type, 'result');
  assert.deepEqual(terminal.toolCalls, [{ id: 'call1', name: 'propose', arguments: { action: { name: 'test' } } }]);
});

test('Zen uses the supplied instance key through the actual SDK without ambient keys', async t => {
  ambientKey(t, 'OPENCODE_API_KEY', 'ambient-private-key');
  t.mock.method(globalThis, 'fetch', async (url, init) => {
    const request = new Request(url, init);
    assert.equal(request.url, 'https://opencode.ai/zen/v1/chat/completions');
    assert.equal(request.headers.get('authorization'), 'Bearer instance-zen-key');
    return zenResponse({ role: 'assistant', content: 'Zen answer' }, 'stop');
  });
  const terminal = await runTurn(new TurnService(), zen('instance-zen-key'));
  assert.equal(terminal.type, 'result');
  assert.equal(terminal.text, 'Zen answer');
});

test('turn request limits validate and context overflow is a safe terminal', async () => {
  const service = new TurnService({ providerIds: ['openai'] });
  await assert.rejects(runTurn(service, { limits: { responseBytes: 999999999 } }), { code: 'invalid_request' });
  const terminal = await runTurn(service, { limits: { contextBytes: 1 } });
  assert.equal(terminal.code, 'context_too_large');
});

test('broken provider stream produces a safe terminal and releases credential identity', async t => {
  const service = new TurnService();
  t.mock.method(globalThis, 'fetch', async () => new Response(new ReadableStream({
    start(controller) { controller.error(new Error('private-token-in-provider-stream-error')); },
  }), { headers: { 'content-type': 'text/event-stream' } }));
  for (const turnId of ['first', 'second']) {
    const terminal = await runTurn(service, { turnId });
    assert.equal(terminal.type, 'error');
    assert.equal(terminal.code, 'provider_failed');
    assert.doesNotMatch(terminal.message, /private-token/);
  }
});

test('provider HTTP limits and account failures have useful fixed messages without raw diagnostics', async t => {
  const error = { message: 'PRIVATE-ACCOUNT-TOKEN', type: 'provider-secret-diagnostic' };
  let status;
  t.mock.method(globalThis, 'fetch', async () => Response.json({ error }, { status }));
  for (const [httpStatus, code] of [[429, 'rate_limited'], [401, 'credentials_required'],
    [402, 'billing_required'], [403, 'provider_access_denied']]) {
    status = httpStatus;
    for (const extra of [{}, zen()]) {
      const label = `${extra.providerId ?? 'openai'} HTTP ${status}`;
      const terminal = await runTurn(new TurnService(), extra);
      assert.equal(terminal.type, 'error', label);
      assert.equal(terminal.code, code, label);
      assert.doesNotMatch(terminal.message, /PRIVATE|secret-diagnostic/, label);
    }
  }
});

test('private HTTP turns use authenticated NDJSON and return no credential in text events', async () => {
  const chunks = [];
  const output = new EventEmitter();
  output.writeHead = (status, headers) => {
    assert.equal(status, 200);
    assert.equal(headers['Content-Type'], 'application/x-ndjson');
  };
  output.write = chunk => { chunks.push(chunk); return chunks.length !== 2; };
  const turns = { async run(_input, { emit }) {
    await emit({ type: 'text', text: 'Readable' });
    await emit({ type: 'text', text: ' answer' });
    await new Promise(resolve => setImmediate(resolve));
    assert.equal(chunks.length, 2);
    const terminal = emit({ type: 'result', text: 'Readable answer', toolCalls: [], credential: { key: 'private' } });
    await Promise.resolve();
    assert.equal(chunks.length, 2);
    output.emit('drain');
    await terminal;
  } };
  await sidecar({ turns })('/turns', input(), { output });
  assert.equal(chunks.length, 3);
  assert.doesNotMatch(chunks.slice(0, 2).join(''), /private/);
  assert.equal(JSON.parse(chunks[2]).type, 'result');
});

test('one-character NDJSON bursts preserve first text, byte budget and terminal order', async () => {
  const turns = { async run(_input, { emit }) {
    await emit({ type: 'text', text: '📊' });
    assert.deepEqual(texts, ['📊']);
    for (let i = 0; i < 50000; i++) await emit({ type: 'text', text: 'x' });
    await emit({ type: 'result', text: '📊' + 'x'.repeat(50000), toolCalls: [] });
  } };
  const output = new EventEmitter();
  let last;
  const texts = [];
  output.write = chunk => {
    last = JSON.parse(chunk);
    if (last.type === 'text') texts.push(last.text);
    return true;
  };
  await sidecar({ turns })('/turns', input({ limits: { responseBytes: 65536 } }), { output });
  assert.equal(texts.join(''), '📊' + 'x'.repeat(50000));
  assert.ok(texts.length < 50000);
  assert.equal(last.type, 'result');
});
