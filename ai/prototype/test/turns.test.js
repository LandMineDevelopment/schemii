import assert from 'node:assert/strict';
import { test } from 'node:test';
import { EventEmitter } from 'node:events';
import { setImmediate as tick } from 'node:timers/promises';
import { TurnService, supportedModels } from '../turns.js';
import { TurnError } from '../runtime.js';
import { ambientKey, assertFields, assertRevocation, codexCredential,
  rotatedToken, sidecar, stalled, textResponse } from './fixtures.js';

const identity = { owner: 'alice', credentialId: 'personal' };
const context = { messages: [{ role: 'user', content: 'Hello', timestamp: 0 }], tools: [] };
const input = (extra = {}) => ({ ...identity, turnId: 'turn1',
  providerId: 'openai', modelId: 'gpt-4o-mini', generation: 1,
  credential: { type: 'api_key', key: 'fake-private-key' }, context, ...extra });
const zen = (key = 'owner-zen-key') => ({ providerId: 'opencode', modelId: 'big-pickle',
  credential: { type: 'api_key', key } });
const openai = runner => new TurnService({ runner, providerIds: ['openai'] });

async function runTurn(service = new TurnService(), extra, events = []) {
  await service.run(input(extra), { emit: event => events.push(event) });
  return events.at(-1);
}

test('turn service streams real SDK text and forgets credentials after private terminal', async t => {
  const service = openai();
  t.mock.method(globalThis, 'fetch', async (url, options) => {
    assert.equal(new Request(url, options).headers.get('authorization'), 'Bearer fake-private-key');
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
  const service = openai();
  const { started } = stalled({ mockFetch: t.mock, error: new Error('fake-private-failure') });
  const running = runTurn(service);
  await started;
  const refused = await runTurn(service, { turnId: 'other' });
  assert.equal(refused.code, 'busy');
  assert.deepEqual(refused.limit, { name: 'credential_overlap_guard', configured: 1, observed: 1 });
  assert.throws(() => service.cancel({ owner: 'bob', turnId: 'turn1' }), { code: 'not_found' });
  service.cancel({ owner: 'alice', turnId: 'turn1' });
  const terminal = await running;
  assert.equal(terminal.code, 'cancelled');
  assert.doesNotMatch(terminal.message, /private/);
  assert.equal(terminal.credential.key, 'fake-private-key');
});

test('credential removal aborts only the matching identity and revoked generation', async () => {
  const runner = stalled({ error: new Error('private') });
  const service = openai(runner);
  const running = runTurn(service, { generation: 5 });
  const signal = await runner.started;
  service.remove({ owner: 'bob', credentialId: 'personal', generation: 5 });
  await assertRevocation(service, running, signal, 5);
  assert.throws(() => service.cancel({ owner: 'alice', turnId: 'turn1' }), { code: 'not_found' });
});

test('credential removal requires an explicit valid generation', () => {
  const service = new TurnService();
  for (const generation of [undefined, null, true, '1', 0, -1, 1.5, Number.MAX_SAFE_INTEGER + 1]) {
    assert.throws(() => service.remove({ ...identity, generation }), { code: 'invalid_request' });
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
    const revoked = { ...identity, generation: 2 };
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
  const terminal = await runTurn(openai({ async run() { throw new TurnError('busy', limit); } }));
  assert.equal(terminal.code, 'busy');
  assert.deepEqual(terminal.limit, limit);
  assert.equal(JSON.stringify(terminal.limit).includes('Hello'), false);
});

test('actual Codex OAuth refresh survives inference error in private terminal only', async t => {
  const modelId = supportedModels().models.find(model => model.providerId === 'openai-codex').id;
  t.mock.method(globalThis, 'fetch', async url => String(url) === 'https://auth.openai.com/oauth/token'
    ? rotatedToken('alice', 'rotated-secret') : new Response('private-provider-diagnostic', { status: 400 }));
  const credential = codexCredential('expired', 'old-secret', 0);
  const terminal = await runTurn(new TurnService(), { providerId: 'openai-codex', modelId, credential });
  assert.equal(terminal.type, 'error');
  assert.equal(terminal.credential.refresh, 'rotated-secret');
  assert.doesNotMatch(terminal.message, /private|secret/);
});

test('model discovery exposes only supported model metadata without auth', () => {
  const { models } = supportedModels();
  for (const id of ['openai-codex', 'openai', 'opencode']) assert.ok(models.some(m => m.providerId === id), id);
  const keys = 'contextWindow,id,maxOutputTokens,name,providerId,reasoningLevels';
  assert.ok(models.every(model => Object.keys(model).sort().join(',') === keys));
});

test('default production service supports OpenAI API keys', async t => {
  t.mock.method(globalThis, 'fetch', async () => textResponse('API-key answer'));
  assertFields(await runTurn(), { type: 'result', text: 'API-key answer' });
});

function zenResponse(delta, finishReason) {
  const chunk = (delta, finish_reason) => ({ id: 'chat', choices: [{ index: 0, delta, finish_reason }] });
  const data = [chunk(delta, null), chunk({}, finishReason)].map(value => JSON.stringify(value));
  return new Response(`data: ${data.join('\n\ndata: ')}\n\ndata: [DONE]\n\n`, {
    headers: { 'content-type': 'text/event-stream' },
  });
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
  assertFields(await runTurn(new TurnService(), zen('instance-zen-key')), { type: 'result', text: 'Zen answer' });
});

test('turn request limits validate and context overflow is a safe terminal', async () => {
  const service = openai();
  await assert.rejects(runTurn(service, { limits: { responseBytes: 999999999 } }), { code: 'invalid_request' });
  assert.equal((await runTurn(service, { limits: { contextBytes: 1 } })).code, 'context_too_large');
});

test('broken provider stream produces a safe terminal and releases credential identity', async t => {
  const service = new TurnService();
  t.mock.method(globalThis, 'fetch', async () => new Response(new ReadableStream({
    start(controller) { controller.error(new Error('private-token-in-provider-stream-error')); },
  }), { headers: { 'content-type': 'text/event-stream' } }));
  for (const turnId of ['first', 'second']) {
    const terminal = await runTurn(service, { turnId });
    assertFields(terminal, { type: 'error', code: 'provider_failed' });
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
      assertFields(terminal, { type: 'error', code }, label);
      assert.doesNotMatch(terminal.message, /PRIVATE|secret-diagnostic/, label);
    }
  }
});

test('private HTTP turns use authenticated NDJSON and return no credential in text events', async () => {
  const chunks = [];
  const output = new EventEmitter();
  output.write = chunk => chunks.push(chunk) !== 2;
  const turns = { async run(_input, { emit }) {
    assert.equal(output.status, 200);
    assert.equal(output.headers['Content-Type'], 'application/x-ndjson');
    await emit({ type: 'text', text: 'Readable' });
    await emit({ type: 'text', text: ' answer' });
    await tick();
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
  const chunks = [];
  const turns = { async run(_input, { emit }) {
    await emit({ type: 'text', text: '📊' });
    assert.deepEqual(texts(), ['📊']);
    for (let i = 0; i < 50000; i++) await emit({ type: 'text', text: 'x' });
    await emit({ type: 'result', text: '📊' + 'x'.repeat(50000), toolCalls: [] });
  } };
  const output = new EventEmitter();
  output.write = chunk => chunks.push(JSON.parse(chunk)) > 0;
  const texts = () => chunks.filter(event => event.type === 'text').map(event => event.text);
  await sidecar({ turns })('/turns', input({ limits: { responseBytes: 65536 } }), { output });
  assert.equal(texts().join(''), '📊' + 'x'.repeat(50000));
  assert.ok(texts().length < 50000);
  assert.equal(chunks.at(-1).type, 'result');
});
