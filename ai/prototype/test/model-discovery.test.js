import assert from 'node:assert/strict';
import { test } from 'node:test';
import { discoverModels } from '../model-discovery.js';
import { CredentialVault } from '../runtime.js';
import { TurnService } from '../turns.js';
import { accessToken, assertFields, assertRevocation, codexCredential, rotatedToken, sidecar, stalled } from './fixtures.js';

const input = (owner = 'alice') => ({ owner, credentialId: 'personal', providerId: 'openai',
  generation: 3, credential: { type: 'api_key', key: `synthetic-${owner}` } });
const codex = expires => ({ ...input(), providerId: 'openai-codex',
  credential: codexCredential(accessToken('alice'), 'synthetic-refresh', expires) });

test('Codex refresh uses account auth and intersects visible models with SDK support', async t => {
  const service = new TurnService();
  t.mock.method(globalThis, 'fetch', async (url, options) => {
    assert.equal(url, 'https://chatgpt.com/backend-api/codex/models?client_version=0.156.1');
    assertFields(options, { method: 'GET', redirect: 'error' });
    assertFields(options.headers, { Authorization: `Bearer ${accessToken('alice')}`, 'ChatGPT-Account-Id': 'alice' });
    return Response.json({ models: [
      { slug: 'gpt-5.5', visibility: 'list', display_name: 'untrusted provider text' },
      { slug: 'gpt-5.4-mini', visibility: 'hide' },
      { slug: 'unknown-model', visibility: 'list' },
    ] });
  });
  const result = await service.refreshModels(codex());
  assert.equal(result.type, 'result');
  assert.deepEqual(result.models.map(model => model.id), ['gpt-5.5']);
  assert.equal(result.models[0].name, 'GPT-5.5');
  assert.equal(result.generation, 3);
  assert.equal(result.credential.refresh, 'synthetic-refresh');
  assert.equal(await service.vault.read('alice', 'personal', 'openai-codex'), undefined);
});

test('OpenAI model discovery isolates simultaneous owners and never runs inference', async t => {
  const service = new TurnService();
  const requests = [];
  t.mock.method(globalThis, 'fetch', async (url, { method, headers }) => {
    assert.equal(url, 'https://api.openai.com/v1/models');
    assert.equal(method, 'GET');
    requests.push(headers.Authorization);
    const id = headers.Authorization.endsWith('alice') ? 'gpt-4o-mini' : 'gpt-4o';
    return Response.json({ data: [{ id }, { id: 'not-in-sdk' }] });
  });
  const [alice, bob] = await Promise.all(['alice', 'bob'].map(owner => service.refreshModels(input(owner))));
  assert.deepEqual(alice.models.map(model => model.id), ['gpt-4o-mini']);
  assert.deepEqual(bob.models.map(model => model.id), ['gpt-4o']);
  assert.deepEqual(requests.sort(), ['Bearer synthetic-alice', 'Bearer synthetic-bob']);
});

test('discovery returns rotated OAuth even when provider catalog subsequently fails', async t => {
  const service = new TurnService();
  t.mock.method(globalThis, 'fetch', async (url, options) => {
    if (url !== 'https://auth.openai.com/oauth/token')
      return Response.json({ error: 'SECRET UPSTREAM BODY' }, { status: 429 });
    assert.equal(new URLSearchParams(options.body).get('refresh_token'), 'synthetic-refresh');
    return rotatedToken('alice', 'rotated');
  });
  const result = await service.refreshModels(codex(0));
  assertFields(result, { type: 'error', code: 'rate_limited' });
  assert.equal(result.credential.refresh, 'rotated');
  assert.doesNotMatch(JSON.stringify(result), /SECRET UPSTREAM BODY/);
  assert.equal(await service.vault.read('alice', 'personal', 'openai-codex'), undefined);
});

test('discovery and turns share credential overlap guard; disconnect cancels discovery', async t => {
  const service = new TurnService();
  const { started } = stalled({ mockFetch: t.mock, error: new Error('private cancellation') });
  const pending = service.refreshModels(input());
  const signal = await started;
  const replacement = { ...codex(0), generation: 4 };
  const refused = { type: 'error', code: 'busy', generation: 4, credential: replacement.credential };
  assertFields(await service.refreshModels(replacement), refused);
  const context = { messages: [{ role: 'user', content: 'hello' }] };
  const turn = { ...replacement, turnId: 'turn', modelId: 'fixture', context };
  const events = [];
  await service.run(turn, { emit: event => events.push(event) });
  assert.equal(events.length, 1);
  assertFields(events[0], refused);
  await assertRevocation(service, pending, signal, 3);
});

test('discovery failures are bounded and sanitized without falling back to static availability', async t => {
  const service = new TurnService();
  const fetch = t.mock.method(globalThis, 'fetch', async () => new Response('x'.repeat(4 * 1024 * 1024 + 1)));
  for (const payload of [{}, { data: [{ id: 12 }] }, { data: null }]) {
    fetch.mock.mockImplementationOnce(async () => Response.json(payload));
    assertFields(await service.refreshModels(input()), { code: 'provider_failed', models: undefined });
  }
  assert.equal((await service.refreshModels(input())).code, 'response_too_large');
  const vault = new CredentialVault();
  await vault.put('alice', 'personal', 'openai', input().credential);
  const timer = setTimeout(() => {}, 1000);
  t.after(() => clearTimeout(timer));
  const { run: fetcher } = stalled({ error: new Error('SECRET') });
  await assert.rejects(discoverModels({ ...input(), vault, timeoutMs: 10, fetcher }),
    error => error.code === 'timeout' && !String(error).includes('SECRET'));
});

test('private refresh route authenticates before reading credentials and returns fenced result', async t => {
  const refreshModels = t.mock.fn(async ({ generation }) => ({ type: 'result', generation, models: [] }));
  const request = sidecar({ turns: { refreshModels } });
  assert.equal((await request('/models/refresh', input(), { token: 'wrong' })).status, 401);
  assert.equal(refreshModels.mock.callCount(), 0);
  const { status, data } = await request('/models/refresh', input());
  assert.equal(status, 200);
  assert.equal(data.generation, 3);
  assert.equal(refreshModels.mock.callCount(), 1);
});
