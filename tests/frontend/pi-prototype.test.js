import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';
import { runInNewContext } from 'node:vm';

const source = readFileSync(new URL('../../src/schemii/common/web/assets/pi-prototype.js', import.meta.url), 'utf8');
const pending = { status: 'pending', verificationUrl: 'https://example.invalid/', userCode: 'TEST' };

async function signIn(...replies) {
  const nodes = {
    connect: { disabled: true }, device: { hidden: true }, cancel: { hidden: true },
    disconnect: { hidden: true }, status: {}, code: {}, authorize: {},
  };
  const requests = [];
  const responses = [{ credentials: [] }, { id: 'first' }, pending, ...replies];
  let timer;
  await runInNewContext(source, {
    document: { getElementById: id => nodes[id] },
    setTimeout: fn => (timer = fn),
    clearTimeout: () => { timer = null; },
    fetch: async (path, { method }) => {
      requests.push(`${method} ${path.replace('/api/v1/ai/prototype/', '')}`);
      const response = await responses.shift();
      return { ok: !(response instanceof Error), json: () => response instanceof Error ? { message: response.message } : response };
    },
  });
  async function connect() {
    await nodes.connect.onclick();
    await new Promise(resolve => setImmediate(resolve));
    assert.equal(nodes.device.hidden, false);
    assert.equal(nodes.cancel.hidden, false);
    assert.equal(nodes.connect.disabled, true);
  }
  await connect();
  return { nodes, requests, connect, poll: () => timer() };
}

for (const [name, replies, message] of [
  ['expiry', [{ status: 'expired' }], 'Sign-in expired. Start again.'],
  ['terminal failure', [{ status: 'failed', message: 'Access declined.' }], 'Access declined.'],
  ['refresh failure after successful sign-in', [{ status: 'succeeded' }, new Error('Service unavailable.')], 'Service unavailable.'],
]) {
  test(`prototype sign-in reports ${name} and permits another attempt`, async () => {
    const { nodes, connect, poll } = await signIn(...replies, { id: 'retry' }, pending);
    await poll();
    assert.equal(nodes.status.textContent, message);
    assert.equal(nodes.device.hidden, true);
    assert.equal(nodes.cancel.hidden, true);
    assert.equal(nodes.connect.disabled, false);
    await connect();
  });
}

test('prototype sign-in shows the refreshed account after success', async () => {
  const { nodes, poll } = await signIn({ status: 'succeeded' }, { credentials: [{}] });
  await poll();
  assert.match(nodes.status.textContent, /^Connected\./);
  assert.equal(nodes.device.hidden, true);
  assert.equal(nodes.cancel.hidden, true);
  assert.equal(nodes.disconnect.hidden, false);
  assert.equal(nodes.connect.disabled, false);
  assert.equal(nodes.connect.textContent, 'Reconnect Codex');
});

test('a late poll from a cancelled prototype sign-in cannot overwrite a newer attempt', async () => {
  let finish;
  const late = new Promise(resolve => { finish = resolve; });
  const { nodes, requests, connect, poll } = await signIn(
    late, { status: 'cancelled' }, { credentials: [] }, { id: 'second' }, { ...pending, userCode: 'NEW' },
  );
  const outstanding = poll();
  await nodes.cancel.onclick();
  assert.equal(nodes.connect.disabled, false);
  await connect();
  finish(new Error('Old sign-in expired.'));
  await outstanding;
  assert.deepEqual(requests.slice(-4), ['DELETE logins/first', 'GET credentials', 'POST login', 'GET logins/second']);
  assert.equal(nodes.code.textContent, 'NEW');
  assert.match(nodes.status.textContent, /Waiting/);
  assert.equal(nodes.device.hidden, false);
  assert.equal(nodes.cancel.hidden, false);
  assert.equal(nodes.connect.disabled, true);
});
