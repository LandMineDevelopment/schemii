import test from 'node:test';
import assert from 'node:assert/strict';
import { createLoginService } from '../login.js';
import { sidecar } from './fixtures.js';

const tick = () => new Promise(resolve => setImmediate(resolve));
const credential = { type: 'oauth', access: 'fake-access', refresh: 'fake-refresh', expires: 9999999999999 };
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
  return { service, gates };
}

test('device logins isolate owners and retain successful credentials for retry until acknowledgement', async t => {
  const { service, gates } = fixture(t);
  const a = service.start(args('a'));
  const b = service.start(args('b'));
  await tick();
  assert.equal(service.status({ owner: 'a', id: a.id }).userCode, 'FAKE-CODE');
  assert.throws(() => service.status({ owner: 'b', id: a.id }), { code: 'not_found' });
  assert.throws(() => service.cancel({ owner: 'b', id: a.id }), { code: 'not_found' });
  gates[0].resolve(credential);
  await tick();
  const completed = service.status({ owner: 'a', id: a.id });
  assert.equal(completed.status, 'succeeded');
  assert.deepEqual(completed.credential, credential);
  completed.credential.access = 'mutated';
  assert.deepEqual(service.status({ owner: 'a', id: a.id }).credential, credential);
  assert.equal(service.status({ owner: 'b', id: b.id }).status, 'pending');
  service.cancel({ owner: 'a', id: a.id });
  assert.throws(() => service.status({ owner: 'a', id: a.id }), { code: 'not_found' });
});

test('expiry and cancellation abort polling and discard late successes', async t => {
  let time = 0;
  const { service, gates } = fixture(t, { now: () => time, ttlMs: 100 });
  const a = service.start(args('a'));
  await tick();
  time = 100;
  assert.throws(() => service.status({ owner: 'a', id: a.id }), { code: 'not_found' });
  assert.equal(gates[0].signal.aborted, true);
  const b = service.start(args('b'));
  await tick();
  service.cancel({ owner: 'b', id: b.id });
  assert.equal(gates[1].signal.aborted, true);
  gates.forEach(gate => gate.resolve(credential));
  await tick();
  assert.throws(() => service.status({ owner: 'b', id: b.id }), { code: 'not_found' });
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
  const { service, gates } = fixture(t);
  assert.throws(() => service.start({ ...args('a'), baseUrl: 'https://attacker.invalid' }), { code: 'invalid_request' });
  const a = service.start(args('a'));
  await tick();
  gates[0].reject(new Error('raw fake-secret diagnostic'));
  await tick();
  const state = service.status({ owner: 'a', id: a.id });
  assert.equal(state.error, 'provider_failed');
  assert.equal(JSON.stringify(state).includes('fake-secret'), false);
});

test('unexpected prompts and verification URLs fail closed', async t => {
  for (const login of [
    async i => i.prompt({ type: 'manual_code' }),
    async i => i.notify({ type: 'device_code', verificationUri: 'https://attacker.invalid', userCode: 'FAKE' }),
  ]) {
    const { service } = fixture(t, { oauth: { login } });
    const state = service.start(args('a'));
    await tick();
    assert.equal(service.status({ owner: 'a', id: state.id }).status, 'failed');
  }
});

test('private HTTP handler authenticates, limits payloads, and sanitizes errors without binding a port', async t => {
  const { service } = fixture(t);
  const request = sidecar({ service });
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
