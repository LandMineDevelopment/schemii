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
  const action = { owner: 'actor', operation: 'refresh' };
  const slots = Array.from({ length: 4 }, () => member.claim(action, login));
  assert.equal(member.offer(login).available.work, 0);
  assert.equal(member.claim({ ...action, operation: 'turn' }, login), undefined);
  const [first, second, ...others] = slots;
  assert.equal(member.stop({ ...action, ...first }).status, 'joined');
  assert.equal(member.start('/models/refresh', { owner: action.owner, operationId: first.id }), undefined);
  const input = { owner: action.owner, operationId: second.id };
  assert.equal(member.start('/turns', input), undefined);
  const claimed = member.start('/models/refresh', input);
  assert.equal(member.start('/models/refresh', input), undefined);
  assert.equal(member.stop({ ...action, ...second, owner: 'wrong' }), undefined);
  assert.equal(claimed.controller.signal.aborted, false);
  assert.equal(member.stop({ ...action, ...second }).status, 'requested');
  assert.equal(claimed.controller.signal.aborted, true);
  claimed.release();
  assert.equal(member.stop({ ...action, ...second }).status, 'joined');
  others.forEach(slot => member.stop({ ...action, ...slot }));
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
    assert.equal(offers[0].protocol, 2);
    assert.ok(offers[0].models.some(([provider]) => provider === 'openai'));
    assert.equal((await send('/runtime', undefined, null, 'invalid')).status, 401);
    const login = { owner: 'one', credentialId: 'first', generation: 1 };
    for (const identity of [null, new PiMember(member.routeId).identity, others[0].member.identity,
      '1/' + member.routeId + '/' + member.bootId]) {
      assert.equal((await send('/logins', login, identity)).status, 409);
    }
    const claim = async (operation, owner) => (await send('/claims', { operation, owner })).data.id;
    const loginTicket = await claim('login', login.owner);
    const { id } = (await send('/logins', { ...login, operationId: loginTicket })).data;
    assert.ok(id);
    assert.equal(id, loginTicket);
    const turn = { owner: 'two', turnId: randomUUID() };
    const ticket = await claim('turn', turn.owner);
    const pending = send('/turns', { ...turn, operationId: ticket, credentialId: 'second', generation: 1, providerId: 'openai',
      modelId: 'gpt-4o-mini', context: { messages: [] }, credential: { type: 'api_key', key: 'scripted' } });
    await runner.started;
    assert.deepEqual((await offer()).available, { work: 0, login: 0 });
    assert.equal((await send('/claims', { operation: 'refresh', owner: turn.owner })).status, 429);
    member.drain();
    assert.equal((await offer()).draining, true);
    const stop = () => send('/claims/stop', { operation: 'turn', owner: turn.owner, id: ticket });
    assert.equal((await stop()).data.status, 'requested');
    assert.equal((await pending).data.code, 'cancelled');
    assert.equal((await stop()).data.status, 'joined');
    assert.equal((await send('/turns', { ...turn, operationId: ticket })).status, 409);
    assert.equal((await send('/models')).status, 429);
    const stopLogin = async () => (await send('/claims/stop', { operation: 'login', owner: login.owner, id })).data.status;
    assert.equal(await stopLogin(), 'requested');
    assert.equal(await stopLogin(), 'requested');
    assert.equal((await offer()).available.login, 0);
    assert.equal((await offer()).quiescent, false);
    oauth.reject(new Error('scripted cancellation'));
    assert.equal(await stopLogin(), 'joined');
    assert.equal((await offer()).quiescent, true);
    assert.equal((await send('/claims', { operation: 'login', owner: login.owner })).status, 429);
    for (const peer of others) assert.equal((await peer.offer()).draining, false);
  });
