import assert from 'node:assert/strict';
import { test } from 'node:test';
import { createModels } from '@earendil-works/pi-ai';
import { openaiCodexProvider } from '@earendil-works/pi-ai/providers/openai-codex';
import { CredentialVault, TurnRunner } from '../runtime.js';
import { accessToken, codexCredential, rotatedToken } from './fixtures.js';

const providerId = 'openai-codex';
const noAmbient = { env: async () => undefined, fileExists: async () => false };
const expired = owner => codexCredential('expired', `refresh-${owner}`, 0);
function auth(vault, owner = 'alice', credentialId = 'personal') {
  const models = createModels({ credentials: vault.scope(owner, credentialId), authContext: noAmbient });
  models.setProvider(openaiCodexProvider());
  return models.getAuth(providerId);
}

for (const [name, requests, scope] of [
  ['real Pi OAuth refresh: concurrent collections share only their owner/credential lock',
    ['alice', 'bob', 'alice', 'bob', 'alice', 'alice'], owner => [owner, 'personal']],
  ['two identities belonging to the same user do not share credentials',
    ['work', 'personal'], id => ['alice', id]],
]) {
  test(name, async t => {
    const vault = new CredentialVault();
    const identities = [...new Set(requests)];
    for (const id of identities) await vault.put(...scope(id), providerId, expired(id));
    const calls = [];
    t.mock.method(globalThis, 'fetch', async (url, options) => {
      assert.equal(String(url), 'https://auth.openai.com/oauth/token');
      const form = new URLSearchParams(options.body);
      assert.equal(form.get('grant_type'), 'refresh_token');
      const id = form.get('refresh_token').replace('refresh-', '');
      calls.push(id);
      await new Promise(resolve => setImmediate(resolve));
      return rotatedToken(id);
    });
    const results = await Promise.all(requests.map(id => auth(vault, ...scope(id))));
    assert.deepEqual(calls.sort(), identities.sort());
    results.forEach((result, i) => assert.equal(result.auth.apiKey, accessToken(requests[i])));
    for (const id of identities) assert.equal((await vault.scope(...scope(id)).read(providerId)).refresh, `rotated-${id}`);
  });
}

async function duringRefresh(t, identity, change) {
  const vault = new CredentialVault();
  await vault.put('alice', 'personal', providerId, expired(identity));
  const pending = Promise.withResolvers();
  t.mock.method(globalThis, 'fetch', async () => {
    pending.resolve(change(vault));
    return rotatedToken(identity);
  });
  await Promise.all([auth(vault), pending.promise]);
  return vault;
}

test('logout during refresh is serialized and cannot resurrect the credential', async (t) => {
  const vault = await duringRefresh(t, 'alice', store => store.remove('alice', 'personal', providerId));
  assert.equal(await vault.scope('alice', 'personal').read(providerId), undefined);
  assert.equal(await auth(vault), undefined);
});

test('new credentials saved during refresh replace the old refresh result', async (t) => {
  const replacement = codexCredential(accessToken('new'), 'refresh-new');
  const vault = await duringRefresh(t, 'old', store => store.put('alice', 'personal', providerId, replacement));
  assert.equal((await auth(vault)).auth.apiKey, accessToken('new'));
});

test('malformed real OAuth token response is sanitized at the prototype boundary', async (t) => {
  const vault = new CredentialVault();
  await vault.put('alice', 'personal', providerId, expired('alice'));
  t.mock.method(globalThis, 'fetch', async () => Response.json({
    access_token: 'SECRET-ACCESS', refresh_token: 'SECRET-REFRESH', // missing expires_in
  }));
  const modelId = openaiCodexProvider().getModels()[0].id;
  await assert.rejects(new TurnRunner({ vault }).run({ owner: 'alice', credentialId: 'personal', providerId, modelId,
    context: { messages: [{ role: 'user', content: 'hello', timestamp: 0 }] },
  }), error => {
    assert.equal(error.code, 'provider_failed');
    assert.equal(error.cause, undefined);
    assert.doesNotMatch(`${error.stack} ${JSON.stringify(error)}`, /SECRET|refresh-alice/);
    return true;
  });
  assert.equal((await vault.scope('alice', 'personal').read(providerId)).refresh, 'refresh-alice');
});
