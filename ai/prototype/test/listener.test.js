import assert from 'node:assert/strict';
import { once } from 'node:events';
import { createServer } from 'node:http';
import { test } from 'node:test';
import { createHandler } from '../server.js';

test('Pi refuses to start without a sidecar password', () => {
  for (const secret of [undefined, '', '   ']) {
    assert.throws(() => createHandler({ secret }), /sidecar password is required/);
  }
});

test('Pi health requires the bearer token used by the Compose probe', async (t) => {
  const server = createServer(createHandler({ secret: 'synthetic-listener-secret\n' }));
  t.after(() => new Promise((resolve) => server.close(resolve)));
  server.listen(0, '127.0.0.1');
  await once(server, 'listening');
  const url = `http://127.0.0.1:${server.address().port}/health`;
  for (const [headers, status, body] of [
    [{}, 401, { error: 'unauthorized' }],
    [{ Authorization: 'Bearer incorrect' }, 401, { error: 'unauthorized' }],
    [{ Authorization: 'Bearer synthetic-listener-secret' }, 200, { status: 'ok' }],
  ]) {
    const response = await fetch(url, { headers });
    assert.equal(response.status, status);
    assert.deepEqual(await response.json(), body);
  }
});
