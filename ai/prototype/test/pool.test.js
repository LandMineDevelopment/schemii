import test from 'node:test';
import assert from 'node:assert/strict';
import { randomUUID } from 'node:crypto';
import { createServer, request } from 'node:http';
import { once } from 'node:events';
import { mkdtemp, rm } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { PiMember } from '../member.js';

test('Pi membership is explicit, finite, and fenced at each boot', () => {
  assert.equal(PiMember.fromEnv({}), undefined);
  const env = { SCHEMII_PI_ROUTE_ID: randomUUID() };
  for (const capacity of ['0', '-1', '1.5', '1001', '']) {
    assert.throws(() => PiMember.fromEnv({ ...env, SCHEMII_PI_CAPACITY: capacity }));
  }
  for (const id of ['', 'host', 'AAAAAAAA-AAAA-AAAA-AAAA-AAAAAAAAAAAA', '00000000-0000-0000-0000-000000000000']) {
    assert.throws(() => new PiMember(id));
  }
  assert.throws(() => PiMember.fromEnv({ SCHEMII_PI_CAPACITY: '3' }));
  const member = PiMember.fromEnv(env);
  assert.notEqual(PiMember.fromEnv(env).identity, member.identity);
  const login = { limit: 1, active: 0 };
  const released = Array.from({ length: 4 }, () => member.admit('/models/refresh', login));
  assert.equal(member.offer(login).available.work, 0);
  assert.equal(member.admit('/turns', login), undefined);
  released.forEach(done => done());
  assert.equal(member.offer(login).available.work, 4);
});

// Runs over disposable Unix sockets inside the launcher's network-isolated test project.
async function listener(t, socketPath, services) {
  const { createHandler } = await import('../server.js');
  const member = new PiMember(randomUUID(), 1);
  const secret = randomUUID();
  const server = createServer(createHandler({ secret, member, ...services }));
  t.after(() => {
    server.closeAllConnections();
    server.close();
  });
  server.listen(socketPath);
  await once(server, 'listening');
  const send = async (path, body, binding = member.identity, token = secret) => {
    const headers = { authorization: 'Bearer ' + token, 'content-type': 'application/json' };
    if (binding) headers['x-schemii-pi'] = binding;
    const req = request({ socketPath, path, agent: false, headers, method: body ? 'POST' : 'GET' });
    const response = once(req, 'response');
    req.end(JSON.stringify(body));
    const [res] = await response;
    let data = '';
    for await (const chunk of res) data += chunk;
    return { status: res.statusCode, data: JSON.parse(data) };
  };
  const offer = async () => (await send('/runtime', undefined, null)).data;
  return { member, send, offer };
}

test('one private caller can probe three members and complete bound controls during drain',
  { timeout: 10000 }, async t => {
    const { createLoginService } = await import('../login.js');
    const { TurnService } = await import('../turns.js');
    const { stalled } = await import('./fixtures.js');
    const directory = await mkdtemp(join(tmpdir(), 'pi-'));
    const oauth = Promise.withResolvers();
    const service = createLoginService({ maxTotal: 1, oauth: { login: () => oauth.promise } });
    t.after(() => { service.close(); return rm(directory, { recursive: true, force: true }); });
    const runner = stalled({});
    const target = await listener(t, join(directory, 'a'), { service, turns: new TurnService({ runner }) });
    const others = [await listener(t, join(directory, 'b')), await listener(t, join(directory, 'c'))];
    const { member, send, offer } = target;
    const offers = await Promise.all([target, ...others].map(item => item.offer()));
    assert.equal(new Set(offers.map(item => item.bootId)).size, 3);
    assert.equal(offers[0].routeId, member.routeId);
    assert.equal(offers[0].protocol, 1);
    assert.ok(offers[0].models.some(([provider]) => provider === 'openai'));
    assert.equal((await send('/runtime', undefined, null, 'invalid')).status, 401);
    const login = { owner: 'one', credentialId: 'first', generation: 1 };
    for (const identity of [null, new PiMember(member.routeId).identity, others[0].member.identity,
      '2/' + member.routeId + '/' + member.bootId]) {
      assert.equal((await send('/logins', login, identity)).status, 409);
    }
    const { id } = (await send('/logins', login)).data;
    assert.ok(id);
    const turn = { owner: 'two', turnId: randomUUID() };
    const pending = send('/turns', { ...turn, credentialId: 'second', generation: 1, providerId: 'openai',
      modelId: 'gpt-4o-mini', context: { messages: [] }, credential: { type: 'api_key', key: 'scripted' } });
    await runner.started;
    assert.deepEqual((await offer()).available, { work: 0, login: 0 });
    assert.equal((await send('/models/refresh', {})).status, 429);
    member.drain();
    assert.equal((await offer()).draining, true);
    assert.equal((await send('/turns/cancel', turn)).status, 200);
    assert.equal((await pending).data.code, 'cancelled');
    assert.equal((await send('/turns', {})).status, 429);
    assert.equal((await send('/models')).status, 429);
    assert.equal((await send('/logins/cancel', { owner: login.owner, id })).status, 200);
    assert.equal((await offer()).quiescent, false);
    oauth.reject(new Error('scripted cancellation'));
    assert.equal((await offer()).quiescent, true);
    assert.equal((await send('/logins', login)).status, 429);
    for (const peer of others) assert.equal((await peer.offer()).draining, false);
  });
