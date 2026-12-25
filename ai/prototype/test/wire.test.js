import assert from 'node:assert/strict';
import { test } from 'node:test';
import { zstdDecompressSync } from 'node:zlib';
import { CredentialVault, TurnRunner } from '../runtime.js';
import { accessToken, ambientKey, sse, stalledFetch, textResponse } from './fixtures.js';

function turn(owner, extra = {}) {
  return {
    owner, credentialId: 'personal', providerId: 'openai', modelId: 'gpt-4o-mini',
    context: { systemPrompt: `Instructions for ${owner}`, messages: [{ role: 'user', content: `Private message from ${owner}`, timestamp: 0 }], tools: [] },
    ...extra,
  };
}

async function setup({ owners = ['alice'], ...limits } = {}) {
  const vault = new CredentialVault();
  for (const owner of owners) {
    await vault.put(owner, 'personal', 'openai', { type: 'api_key', key: `synthetic-key-${owner}` });
  }
  return new TurnRunner({ vault, ...limits });
}

// Exercise Pi and the SDK, recording requests only at the HTTP boundary.
function capture(t, reply) {
  const provider = { requests: [], reply };
  provider.fetch = t.mock.method(globalThis, 'fetch', async (input, init) => {
    const request = new Request(input, init);
    const bytes = Buffer.from(await request.arrayBuffer());
    const payload = request.headers.get('content-encoding') === 'zstd' ? zstdDecompressSync(bytes) : bytes;
    const details = { url: request.url, authorization: request.headers.get('authorization'), body: JSON.parse(payload.toString()) };
    provider.requests.push(details);
    return provider.reply(details);
  });
  return provider;
}

test('real provider keeps simultaneous owners credentials and context isolated', { timeout: 10000 }, async (t) => {
  const runner = await setup({ owners: ['alice', 'bob'] });
  const bothStarted = Promise.withResolvers();
  const { requests } = capture(t, async request => {
    if (requests.length === 2) bothStarted.resolve();
    await bothStarted.promise;
    return textResponse(request.authorization.endsWith('alice') ? 'Hello Alice' : 'Hello Bob');
  });
  const deltas = [];
  const results = await Promise.all([
    runner.run(turn('alice', { onText: (text) => deltas.push(text) })),
    runner.run(turn('bob')),
  ]);
  assert.deepEqual(results.map((result) => result.text), ['Hello Alice', 'Hello Bob']);
  assert.equal(deltas.join(''), 'Hello Alice');
  assert.equal(requests.length, 2);
  for (const owner of ['alice', 'bob']) {
    const request = requests.find((entry) => entry.authorization === `Bearer synthetic-key-${owner}`);
    assert.ok(request, `missing isolated authorization for ${owner}`);
    assert.equal(request.url, 'https://api.openai.com/v1/responses');
    assert.equal(request.body.model, 'gpt-4o-mini');
    assert.equal(request.body.stream, true);
    assert.deepEqual(request.body.input, [
      { role: 'system', content: `Instructions for ${owner}` },
      { role: 'user', content: [{ type: 'input_text', text: `Private message from ${owner}` }] },
    ]);
  }
});

async function continueTool(provider, runner, request, result, output, reply) {
  const [tool] = result.toolCalls;
  request.context.messages.push(result.assistantMessage, {
    role: 'toolResult', toolCallId: tool.id, toolName: tool.name,
    content: [{ type: 'text', text: JSON.stringify(output) }],
    isError: Boolean(output.error), timestamp: Date.now(),
  });
  provider.reply = () => textResponse(reply);
  const next = await runner.run(request);
  const { input, tools } = provider.requests.at(-1).body;
  return { text: next.text, tools, returned: input.find(item => item.type === 'function_call_output') };
}

test('real provider transforms tool declarations and decodes streamed function arguments', async (t) => {
  const runner = await setup();
  const provider = capture(t, () => {
    const item = { type: 'function_call', id: 'fc_lookup', call_id: 'call_lookup', name: 'lookup', arguments: '' };
    return sse([
      { type: 'response.output_item.added', output_index: 0, item },
      { type: 'response.function_call_arguments.delta', output_index: 0, delta: '{"city":' },
      { type: 'response.function_call_arguments.delta', output_index: 0, delta: '"Boston"}' },
      { type: 'response.function_call_arguments.done', output_index: 0, arguments: '{"city":"Boston"}' },
      { type: 'response.output_item.done', output_index: 0, item: { ...item, arguments: '{"city":"Boston"}' } },
      { type: 'response.completed', response: { id: 'resp_tool', status: 'completed' } },
    ]);
  });
  const parameters = { type: 'object', properties: { city: { type: 'string' } }, required: ['city'], additionalProperties: false };
  const request = turn('alice');
  request.context.tools = [{ name: 'lookup', description: 'Look up a city', parameters }];
  const result = await runner.run(request);
  assert.equal(result.text, '');
  assert.deepEqual(result.toolCalls, [{ id: 'call_lookup|fc_lookup', name: 'lookup', arguments: { city: 'Boston' } }]);
  const { tools } = provider.requests.at(-1).body;
  assert.equal(tools.length, 1);
  assert.equal(tools[0].type, 'function');
  assert.equal(tools[0].name, 'lookup');
  assert.deepEqual(tools[0].parameters, parameters);
  assert.equal(result.assistantMessage.role, 'assistant');
  assert.equal(result.assistantMessage.content.find(part => part.type === 'toolCall').id,
    result.toolCalls[0].id);
  const { text, returned } = await continueTool(provider, runner, request, result,
    { results: [{ city: 'Boston', population: 100 }] }, 'Boston has 100 residents in this result.');
  assert.match(text, /100 residents/);
  assert.equal(returned.call_id, 'call_lookup');
  assert.match(returned.output, /population/);
});

test('saved assistant text without provider usage can continue through the real Codex SDK', async (t) => {
  const vault = new CredentialVault();
  await vault.put('alice', 'personal', 'openai-codex', {
    type: 'oauth', access: accessToken('alice'), refresh: 'synthetic-refresh', expires: Date.now() + 3600000,
  });
  const runner = new TurnRunner({ vault });
  const provider = capture(t, () => textResponse('Checked the saved model.'));
  const request = turn('alice', { providerId: 'openai-codex', modelId: 'gpt-5.3-codex-spark' });
  request.context.messages.push({ role: 'assistant', content: [{ type: 'text', text: 'I can help.' }], timestamp: 1 },
    { role: 'user', content: 'Check the saved model.', timestamp: 2 });
  const before = structuredClone(request.context);
  const result = await runner.run(request);
  assert.equal(result.text, 'Checked the saved model.');
  assert.ok(provider.requests.at(-1).body.input.some(message => message.role === 'assistant'
    && message.content[0].text === 'I can help.'));
  assert.deepEqual(request.context, before);
  const warnings = [];
  t.mock.method(console, 'warn', value => warnings.push(JSON.parse(value)));
  for (const [httpStatus, code, error, details] of [
    [429, 'rate_limited', { code: 'usage_limit_reached', message: 'private diagnostic', plan_type: 'private-plan' }, {}],
    [400, 'provider_request_rejected', {
      message: 'Unsupported value: text.verbosity low. Private prompt and credential must not be retained.',
    }, { category: 'verbosity' }],
  ]) {
    warnings.length = 0;
    provider.reply = () => Response.json({ error }, { status: httpStatus });
    await assert.rejects(runner.run(request), { code });
    assert.deepEqual(warnings, [{ event: 'ai_provider_failure', provider: 'openai-codex', httpStatus, ...details }]);
  }
});

for (const [name, limits, recovery] of [
  ['cancellation reaches the real provider HTTP request', {}, 'Recovered'],
  ['capacity rejects excess work and recovers its slot after cancellation',
    { maxConcurrent: 1, maxPerOwner: 1 }, 'Slot available'],
]) {
  test(name, { timeout: 10000 }, async t => {
    const runner = await setup(limits);
    const controller = new AbortController();
    const { fetch, started } = stalledFetch(t);
    const pending = runner.run(turn('alice', { signal: controller.signal }));
    const rejected = assert.rejects(pending, { code: 'cancelled' });
    const signal = await started;
    if (limits.maxConcurrent) {
      await assert.rejects(runner.run(turn('alice')), { code: 'busy',
        limit: { name: 'maximum_concurrent_turns', configured: 1, observed: 1 } });
    }
    assert.equal(fetch.mock.callCount(), 1);
    controller.abort();
    await rejected;
    assert.equal(signal.aborted, true);
    fetch.mock.mockImplementation(async () => textResponse(recovery));
    assert.equal((await runner.run(turn('alice'))).text, recovery);
    assert.equal(fetch.mock.callCount(), 2);
  });
}

for (const [name, key, startEmpty] of [
  ['missing stored credentials never fall back to ambient OpenAI credentials', 'synthetic-ambient-key-must-not-be-used', true],
  ['personal credentials missing a key cannot borrow an ambient key', 'synthetic-shared-key', false],
]) {
  test(name, async t => {
    const vault = new CredentialVault();
    const saveKeyless = () => vault.put('alice', 'personal', 'openai', { type: 'api_key' });
    if (!startEmpty) await saveKeyless();
    ambientKey(t, 'OPENAI_API_KEY', key);
    const fetch = t.mock.method(globalThis, 'fetch', async () => { throw new Error('Unexpected outbound request'); });
    const runner = new TurnRunner({ vault });
    if (startEmpty) {
      await assert.rejects(runner.run(turn('alice')), { code: 'credentials_required' });
      await saveKeyless();
    }
    await assert.rejects(runner.run(turn('alice')), { code: 'provider_failed' });
    assert.equal(fetch.mock.callCount(), 0);
  });
}

test('permission revision changes during a real provider request reject the response', async (t) => {
  const runner = await setup();
  let authorized = true;
  const checks = [];
  t.mock.method(globalThis, 'fetch', async () => {
    authorized = false;
    return textResponse('Response for stale permissions');
  });
  await assert.rejects(runner.run(turn('alice', {
    isAuthorized: async () => { checks.push(authorized); return authorized; },
  })), { code: 'permission_changed' });
  assert.deepEqual(checks, [true, false]);
});

test('unadvertised provider calls stay inert and receive the server denial on continuation', async (t) => {
  const runner = await setup();
  const provider = capture(t, () => sse([
    { type: 'response.output_item.done', output_index: 0, item: {
      type: 'function_call', id: 'fc_unauthorized', call_id: 'call_unauthorized',
      name: 'delete_everything', arguments: '{}',
    } },
    { type: 'response.completed', response: { id: 'resp_denied', status: 'completed' } },
  ]));
  const request = turn('alice');
  const result = await runner.run(request);
  assert.deepEqual(result.toolCalls, [{ id: 'call_unauthorized|fc_unauthorized',
    name: 'delete_everything', arguments: {} }]);
  // Only inference ran: there is no executable tool callback in this runtime.
  assert.equal(provider.fetch.mock.callCount(), 1);
  assert.deepEqual(request.context.tools, []);
  const { text, tools, returned } = await continueTool(provider, runner, request, result, {
    error: 'tool_not_available', message: 'This tool is unavailable. Use only the advertised Schemii tools.',
  }, 'That tool is unavailable. No change was made.');
  assert.match(text, /No change was made/);
  assert.equal(returned.call_id, 'call_unauthorized');
  assert.match(returned.output, /tool_not_available/);
  assert.ok(!tools?.length);
});

test('malicious provider error text cannot expose credentials to the caller', async (t) => {
  const runner = await setup();
  const secret = 'synthetic-key-alice';
  t.mock.method(globalThis, 'fetch', async () => sse([
    { type: 'response.failed', response: { status: 'failed', error: { code: 'invalid_api_key', message: `Rejected secret ${secret}` } } },
  ]));
  await assert.rejects(runner.run(turn('alice')), (error) => {
    assert.equal(error.code, 'provider_failed');
    assert.equal(`${error.stack}\n${JSON.stringify(error)}`.includes(secret), false);
    assert.equal(error.cause, undefined);
    return true;
  });
});

test('timeout aborts transport and returns a useful safe error', async (t) => {
  const runner = await setup({ timeoutMs: 40 });
  const { fetch, started } = stalledFetch(t);
  await assert.rejects(runner.run(turn('alice')), { code: 'timeout' });
  assert.ok(fetch.mock.callCount() > 0, 'timeout must abort an active request');
  assert.equal((await started).aborted, true);
});

test('context and streamed output limits fail explicitly', async (t) => {
  const vault = new CredentialVault();
  await vault.put('alice', 'personal', 'openai', { type: 'api_key', key: 'synthetic-key' });
  const fetch = t.mock.method(globalThis, 'fetch', async () => textResponse('x'.repeat(2048)));
  await assert.rejects(new TurnRunner({ vault, contextBytes: 10 }).run(turn('alice')), { code: 'context_too_large' });
  assert.equal(fetch.mock.callCount(), 0);
  await assert.rejects(new TurnRunner({ vault, responseBytes: 1024 }).run(turn('alice')), { code: 'response_too_large' });
});

test('private reasoning replay uses the context budget, not the answer budget', async (t) => {
  const runner = await setup();
  const signature = 'encrypted-replay-'.repeat(200);
  const reasoning = { id: 'rs_test', type: 'reasoning', summary: [], encrypted_content: signature };
  t.mock.method(globalThis, 'fetch', async () => sse([
    { type: 'response.output_item.added', output_index: 0, item: reasoning },
    { type: 'response.reasoning_summary_text.delta', output_index: 0, delta: 'r'.repeat(1500) },
    { type: 'response.output_item.done', output_index: 0, item: reasoning },
    { type: 'response.output_item.added', output_index: 1,
      item: { id: 'msg_answer', type: 'message', role: 'assistant', content: [] } },
    { type: 'response.output_text.delta', output_index: 1, content_index: 0, delta: 'Done' },
    { type: 'response.output_item.done', output_index: 1,
      item: { id: 'msg_answer', type: 'message', role: 'assistant',
        content: [{ type: 'output_text', text: 'Done', annotations: [] }] } },
    { type: 'response.completed', response: { id: 'resp_test', status: 'completed' } },
  ]));
  const text = [];
  const reply = await runner.run(turn('alice', {
    limits: { responseBytes: 1024, contextBytes: 16384 }, onText: delta => text.push(delta),
  }));
  assert.equal(reply.text, 'Done');
  assert.deepEqual(text, ['Done']);
  assert.equal(JSON.parse(reply.assistantMessage.content[0].thinkingSignature).encrypted_content, signature);
  await assert.rejects(runner.run(turn('alice', {
    limits: { responseBytes: 1024, contextBytes: 2048 },
  })), error => {
    assert.equal(error.code, 'context_too_large');
    assert.equal(error.limit.source, 'native_response');
    assert.equal(error.limit.configured, 2048);
    assert.ok(error.limit.observed > 2048);
    assert.equal(JSON.stringify(error).includes(signature), false);
    return true;
  });
});

test('oversized tool arguments remain bounded and report numeric accounting', async (t) => {
  const runner = await setup();
  const args = JSON.stringify({ value: 'x'.repeat(2048) });
  const item = { type: 'function_call', id: 'fc_large', call_id: 'call_large', name: 'inspect', arguments: '' };
  t.mock.method(globalThis, 'fetch', async () => sse([
    { type: 'response.output_item.added', output_index: 0, item },
    { type: 'response.function_call_arguments.delta', output_index: 0, delta: args },
    { type: 'response.output_item.done', output_index: 0, item: { ...item, arguments: args } },
    { type: 'response.completed', response: { id: 'resp_tool', status: 'completed' } },
  ]));
  await assert.rejects(runner.run(turn('alice', { limits: { responseBytes: 1024 } })), error => {
    assert.equal(error.code, 'response_too_large');
    assert.deepEqual(error.limit, { name: 'response_bytes', source: 'response_stream',
      configured: 1024, observed: Buffer.byteLength(args) });
    return true;
  });
});

test('selected reasoning effort reaches actual provider wire without fallback', async t => {
  const runner = await setup();
  const { requests } = capture(t, () => textResponse('done'));
  for (const [reasoningEffort, expected] of [['high', 'high'], ['off', 'none']]) {
    await runner.run(turn('alice', { modelId: 'gpt-5.5', reasoningEffort }));
    assert.equal(requests.at(-1).body.reasoning.effort, expected);
  }
  await assert.rejects(runner.run(turn('alice', { reasoningEffort: 'high' })), error => error.code === 'reasoning_unsupported');
  assert.equal(requests.length, 2);
});

test('explicit off disables Codex and OpenCode through their native provider payloads', async t => {
  const vault = new CredentialVault();
  const token = accessToken('test-account', 'e30');
  await vault.put('alice', 'personal', 'openai-codex', { type: 'oauth', access: token, refresh: 'fake-refresh', expires: Date.now() + 3600000 });
  await vault.put('alice', 'personal', 'opencode', { type: 'api_key', key: 'synthetic-key' });
  const runner = new TurnRunner({ vault });
  const { requests } = capture(t, request => {
    if (request.url.includes('anthropic')) return new Response('failure', { status: 400 });
    return textResponse('done');
  });
  await runner.run(turn('alice', { providerId: 'openai-codex', modelId: 'gpt-5.5', reasoningEffort: 'off' }));
  assert.equal(requests[0].body.reasoning.effort, 'none');
  // A deliberately rejected response still lets us assert the actual request
  // before SDK parsing; no external provider is contacted.
  await runner.run(turn('alice', { providerId: 'opencode', modelId: 'claude-sonnet-4-5', reasoningEffort: 'off' })).catch(() => {});
  assert.equal(requests[1].body.thinking?.type, 'disabled');
});
