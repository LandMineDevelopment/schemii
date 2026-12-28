import test from 'node:test';
import assert from 'node:assert/strict';
import { setImmediate as tick } from 'node:timers/promises';
import { createLoginService } from '../login.js';
import { codexCredential, sidecar } from './fixtures.js';

const credential = codexCredential('fake-access', 'fake-refresh', 9999999999999);
const args = owner => ({ owner, credentialId: 'account', generation: 1 });
function fixture(t, options = {}) {
  const gates = [];
  const oauth = { async login(interaction) {
    const method = await interaction.prompt({ type: 'select', options: [{ id: 'browser' }, { id: 'device_code' }] });
    assert.equal(method, 'device_code');
    interaction.notify({ type: 'device_code', verificationUri: 'https://auth.openai.com/codex/device', userCode: 'FAKE-CODE', expiresInSeconds: 600 });
    return new Promise((resolve, reject) => gates.push({ resolve, reject, signal: interaction.signal }));
  } };
  const service = createLoginService({ oauth, ...options });
  t.after(() => service.close());
  async function start(owner) {
    const { id } = service.start(args(owner));
    await tick();
    return { owner, id };
  }
  return { service, gates, start };
}

test('device logins isolate owners and retain successful credentials for retry until acknowledgement', async t => {
  const { service, gates, start } = fixture(t);
  const [a, b] = await Promise.all(['a', 'b'].map(start));
  assert.equal(service.status(a).userCode, 'FAKE-CODE');
  assert.throws(() => service.status({ ...a, owner: 'b' }), { code: 'not_found' });
  assert.throws(() => service.cancel({ ...a, owner: 'b' }), { code: 'not_found' });
  gates[0].resolve(credential);
  await tick();
  const completed = service.status(a);
  assert.equal(completed.status, 'succeeded');
  assert.deepEqual(completed.credential, credential);
  completed.credential.access = 'mutated';
  assert.deepEqual(service.status(a).credential, credential);
  assert.equal(service.status(b).status, 'pending');
  service.cancel(a);
  assert.throws(() => service.status(a), { code: 'not_found' });
});

test('expiry and cancellation abort polling and discard late successes', async t => {
  let time = 0;
  const { service, gates, start } = fixture(t, { now: () => time, ttlMs: 100 });
  const a = await start('a');
  time = 100;
  assert.throws(() => service.status(a), { code: 'not_found' });
  assert.equal(gates[0].signal.aborted, true);
  assert.equal(service.stop(a).status, 'requested');
  const b = await start('b');
  service.cancel(b);
  assert.equal(gates[1].signal.aborted, true);
  gates.forEach(gate => gate.resolve(credential));
  await tick();
  assert.equal(service.stop(a).status, 'joined');
  assert.throws(() => service.status(b), { code: 'not_found' });
});

test('capacity is bounded per owner and globally; expired records free capacity', t => {
  let time = 0;
  const { service } = fixture(t, { now: () => time, ttlMs: 10, maxTotal: 2, maxPerOwner: 1 });
  service.start(args('a'));
  assert.throws(() => service.start(args('a')), { code: 'busy' });
  service.start(args('b'));
  assert.throws(() => service.start(args('c')), { code: 'busy' });
  time = 10;
  assert.equal(service.start(args('c')).status, 'pending');
});

test('provider failures are sanitized and arbitrary provider configuration is rejected', async t => {
  const { service, gates, start } = fixture(t);
  assert.throws(() => service.start({ ...args('a'), baseUrl: 'https://attacker.invalid' }), { code: 'invalid_request' });
  const a = await start('a');
  gates[0].reject(new Error('raw fake-secret diagnostic'));
  await tick();
  const state = service.status(a);
  assert.equal(state.error, 'provider_failed');
  assert.equal(JSON.stringify(state).includes('fake-secret'), false);
});

test('unexpected prompts and verification URLs fail closed', async t => {
  for (const login of [
    async i => i.prompt({ type: 'manual_code' }),
    async i => i.notify({ type: 'device_code', verificationUri: 'https://attacker.invalid', userCode: 'FAKE' }),
  ]) {
    const { service, start } = fixture(t, { oauth: { login } });
    assert.equal(service.status(await start('a')).status, 'failed');
  }
});

test('private HTTP handler authenticates, limits payloads, and sanitizes errors without binding a port', async t => {
  const request = sidecar({ service: fixture(t).service });
  assert.equal((await request('/health')).status, 200);
  assert.equal((await request('/health', undefined, { token: 'wrong' })).status, 401);
  for (const [body, status] of [['x'.repeat(16385), 413], ['{', 400]]) {
    assert.equal((await request('/logins', body)).status, status);
  }
  const started = await request('/logins', args('a'));
  assert.equal(started.status, 200);
  assert.equal((await request('/logins/status', { owner: 'b', id: started.data.id })).status, 404);
  const broken = sidecar({ service: { start() { throw new Error('fake-sensitive'); } } });
  assert.deepEqual(await broken('/logins', {}), { status: 500, data: { error: 'internal_error' } });
});
