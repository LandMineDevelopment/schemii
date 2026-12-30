// node testing/schemer-explanation.mjs [private evidence directory]
import assert from 'node:assert/strict';
import { writeFile } from 'node:fs/promises';
import { expect } from '@playwright/test';
import { offlineReport } from './schemer-fixture.mjs';

const api = '/api/v1/schemer/dashboards', ai = '/api/v1/schemer/ai';
const tiles = ['regions', 'channels'].map((id, index) => ({
  id, title: index ? 'Orders by channel' : 'Orders by region', kind: 'bar',
  dimensions: [{ table: 'o', column: id }], measures: index ? [] : [{ table: 'o', column: 'id', aggregate: 'count' }],
}));
const dashboard = { id: 'orders', name: 'Order activity', ownerId: 'author', modelId: 'm', modelRevision: 1,
  revision: 5, selections: {}, tiles };
const model = { id: 'm', revision: 1, name: 'Sales', connectionId: 'test', database: 'shop',
  namespace: 'public', definition: { scopes: [], nodes: [{ id: 'o', table: 'orders', label: 'Orders' }] } };
const permissions = { edit: false, drill: false, export: false };
const snapshotAt = '2026-10-08T11:15:30.012345+00:00';
const rows = [['Direct', 42], ['Retail', 35], ['Online', 12]];
const chat = { id: 'chat_one', dashboardId: dashboard.id, dashboardRevision: null, revision: 1,
  providerId: 'opencode', aiModelId: 'example', modes: { execute_tile: 'ask' },
  status: 'idle', messages: [], activity: [], availableActions: ['execute_tile'] };
const reads = [], sent = [], cancellations = [], unexpected = [];
let chatReads = 0, created = false, response = 'success', release, stopResult;
async function handle(route, path) {
  const request = route.request();
  const ok = json => route.fulfill({ json });
  if (path === '/api/v1/auth/me') return ok({ user: { username: 'test' }, capabilities: ['schemer:access'] });
  if (path.startsWith(api)) reads.push(path);
  if (path === api) return ok({ dashboards: [{ ...dashboard, tileCount: tiles.length }] });
  if (path.endsWith('/context')) return ok({ dashboard, model, catalog: {}, permissions });
  if (path.endsWith('/executions/stream')) {
    const frames = [{ type: 'start', snapshotAt, tiles: tiles.map(tile => ({ tileId: tile.id,
      plan: tile.id === 'channels' ? { outputLabels: ['Channel', 'Orders'] } : {} })) }];
    for (const { id: tileId } of tiles) {
      const channel = tileId === 'channels';
      frames.push({ type: 'rows', tileId, columns: [{ name: channel ? 'Channel' : 'Region' }, { name: 'Orders' }],
        rows: channel ? rows : [['West', 31], ['North', 18]] });
      frames.push({ type: 'complete', tileId, limitReached: channel, reason: channel ? 'row_limit' : null });
    }
    frames.push({ type: 'end' });
    return route.fulfill({ body: frames.map(frame => JSON.stringify(frame)).join('\n'), contentType: 'application/x-ndjson' });
  }
  if (path === '/api/v1/ai/status') return ok({ enabled: true, healthy: true, providers: [{
    id: chat.providerId, name: 'Example provider', available: true, privacy: 'Only share non-confidential data.',
    models: [{ id: 'example', name: 'Example model', status: 'active' }],
  }] });
  if (path === ai + '/settings') return ok({ providerId: chat.providerId, aiModelId: chat.aiModelId, modes: chat.modes,
    actions: [{ id: 'execute_tile', label: 'Analyze tile rows', group: 'Queries' }] });
  if (path === ai + '/chats') {
    if (request.method() === 'GET') return ok({ chats: created ? [chat] : [] });
    assert.equal(created, false);
    created = true;
    return ok({ ...chat, availableActions: undefined });
  }
  if (path === ai + '/chats/chat_one') { chatReads++; return ok(chat); }
  if (path === ai + '/chats/chat_one/cancel') {
    const body = request.postDataJSON();
    cancellations.push(body);
    assert.equal(body.expectedRevision, chat.revision);
    if (stopResult === 'lost') {
      chat.status = 'working';
      chat.revision++;
      return route.abort();
    }
    chat.revision += stopResult === 'early' ? 1 : 2;
    return ok({
      requestId: stopResult === 'mismatch' ? 'unrelated' : body.requestId,
      revision: stopResult === 'stale' ? body.expectedRevision : chat.revision,
      ...(stopResult === 'unconfirmed' && { error: 'Untrusted backend text' }),
    });
  }
  if (path === ai + '/chats/chat_one/explain') {
    const body = request.postDataJSON();
    sent.push(body);
    if (response === 'hold') {
      await new Promise(resolve => { release = resolve; });
      return ok({ answer: 'Late answer', revision: chat.revision + 1, requestId: body.requestId });
    }
    if (response === 'denied') return route.fulfill({ status: 403, json: { error: { code: 'report_access_revoked' } } });
    if (response === 'failed') {
      chat.dashboardRevision = 1;
      return route.fulfill({ status: 409, json: { error: { code: 'revision_conflict' } } });
    }
    if (chat.modes.execute_tile === 'ask' && !body.approval) return ok({ approval: 'opaque' });
    chat.revision += 2;
    return ok({ answer: 'Direct leads the sample.', revision: chat.revision, requestId: body.requestId });
  }
  unexpected.push(path);
  return route.abort();
}

await offlineReport(handle, async page => {
  const button = name => page.getByRole('button', { name, exact: true });
  const dialog = page.getByRole('dialog', { name: 'Explain displayed result' });
  const open = () => button('Explain displayed result').click();
  async function capture(state, width) {
    await page.setViewportSize({ width, height: width === 390 ? 844 : 900 });
    await expect(dialog).toBeVisible();
    assert.ok(await dialog.evaluate(node => [node, ...node.querySelectorAll('.ai-explanation-body, footer, button')].every(
      item => item.scrollWidth <= item.clientWidth && item.getBoundingClientRect().bottom <= innerHeight)));
    if (process.argv[2]) await writeFile(`${process.argv[2]}/${state}-${width}.png`, await page.screenshot());
  }
  async function reopen() {
    await button('Close assistant').click();
    await button('Open dashboard assistant').click();
    await open();
  }
  await expect(page.locator('[data-tile-id=channels] .bar-number').first()).toHaveText('42');
  const original = [...reads];
  await button('Open dashboard assistant').click();
  for (const width of [1440, 390]) {
    await page.setViewportSize({ width, height: width === 390 ? 844 : 900 });
    await expect(button('Explain displayed result')).toBeEnabled();
    await expect(button('Explain displayed result')).toBeInViewport({ ratio: 1 });
    if (process.argv[2]) await writeFile(`${process.argv[2]}/assistant-${width}.png`, await page.screenshot({ animations: 'disabled' }));
  }
  await open();
  await dialog.getByRole('combobox').selectOption({ label: 'Orders by channel' });
  await expect(dialog.getByRole('button', { name: 'Refresh and ask' })).toHaveCount(0);
  await expect(dialog).toContainText('For current data, refresh the dashboard');
  await expect(dialog).toContainText('3 of 3 cached rows · Partial · Preview limit');
  await expect(dialog).toContainText(snapshotAt);
  await dialog.getByRole('textbox').fill('Which channel leads?');
  await button('Start conversation').click();
  await expect(button('Review sharing')).toBeEnabled();
  await capture('sample', 1440);
  await capture('sample', 390);
  page.once('dialog', prompt => prompt.dismiss());
  await button('Review sharing').click();
  assert.equal(sent.length, 0);
  page.once('dialog', prompt => prompt.accept());
  await button('Review sharing').click();
  await expect(button('Confirm and send')).toBeVisible();
  assert.equal(sent.length, 1);
  const { requestId } = sent[0];
  assert.match(requestId, /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/);
  assert.deepEqual(sent[0], {
    requestId, expectedRevision: 1, acknowledgeProviderDataPolicy: true, text: 'Which channel leads?',
    snapshot: { dashboardId: 'orders', dashboardRevision: 5, modelId: 'm', modelRevision: 1, tileId: 'channels',
      snapshotAt, limitReached: true, reason: 'row_limit', partial: true, truncated: false, cachedRows: 3,
      columns: ['Channel', 'Orders'], rows },
  });
  await capture('review', 390);
  await expect(dialog.getByRole('textbox')).not.toBeEditable();
  await expect(dialog.getByRole('combobox')).toBeDisabled();
  await dialog.locator('summary').click();
  assert.deepEqual(JSON.parse(await dialog.locator('pre').textContent()), sent[0].snapshot);
  await dialog.locator('summary').click();
  await button('Confirm and send').click();
  await expect(dialog).toContainText('Direct leads the sample.');
  assert.deepEqual(sent[1], { ...sent[0], approval: 'opaque' });
  await capture('answer', 390);
  await button('Done').click();
  await expect(page.locator('body')).not.toContainText('Direct leads the sample.');
  assert.equal(await page.evaluate(() => JSON.stringify([localStorage, sessionStorage]).includes('Direct leads the sample.')), false);
  await open();
  await dialog.getByRole('button', { name: 'Refresh and ask' }).click();
  await expect(page.locator('.model-ai-composer textarea')).toHaveValue(/Rerun tile regions/);
  await page.locator('.model-ai-composer textarea').fill('');
  assert.equal(sent.length, 2);
  chat.modes.execute_tile = 'disabled';
  await reopen();
  await expect(dialog).toContainText('Sharing is disabled');
  await button('Done').click();

  chat.modes.execute_tile = 'automatic';
  chat.providerId = 'openai';
  response = 'failed';
  await reopen();
  const beforeFailure = chatReads;
  await button('Send to provider').click();
  await expect(button('Done')).toBeVisible();
  assert.equal(chatReads, beforeFailure + 1);
  assert.equal(sent.length, 3);
  assert.equal(sent[2].expectedRevision, 3);
  assert.equal('acknowledgeProviderDataPolicy' in sent[2], false);
  await button('Done').click();

  response = 'hold';
  for (const [outcome, notice] of [
    ['unconfirmed', 'Provider shutdown is unconfirmed.'],
    ['early', 'Stopped. No automatic retry.'],
    ['confirmed', 'Stopped. No automatic retry.'],
    ['mismatch', 'Stop could not be confirmed.'],
    ['stale', 'Stop could not be confirmed.'],
    ['lost', 'Stop could not be confirmed.'],
  ]) {
    stopResult = outcome;
    const expectedRevision = chat.revision, index = sent.length;
    await open();
    await button('Send to provider').click();
    await expect.poll(() => sent.length).toBe(index + 1);
    const beforeStop = chatReads;
    await button('Stop').click();
    await expect(button('Done')).toBeVisible();
    assert.deepEqual(cancellations.at(-1), { expectedRevision, requestId: sent[index].requestId });
    assert.equal(chatReads, beforeStop + 1);
    release();
    assert.ok((await dialog.textContent()).includes(notice), notice);
    await expect(dialog).not.toContainText('Untrusted backend text');
    if (outcome === 'unconfirmed') await capture('stop', 390);
    await button('Done').click();
    await expect(page.locator('body')).not.toContainText('Late answer');
    if (outcome === 'lost') {
      await expect(button('Explain displayed result')).toBeDisabled();
      chat.status = 'idle';
      chat.revision++;
      chat.dashboardRevision++;
      await expect(button('Explain displayed result')).toBeEnabled({ timeout: 3000 });
      assert.equal(chatReads, beforeStop + 2);
      assert.equal(sent.length, index + 1);
    }
  }
  assert.equal(cancellations.length, 6);
  assert.deepEqual(reads, original);

  // Deliberately replace the cache under an active request. Even an identical
  // dashboard revision, tile ID, timestamp and row set have a new identity.
  await open();
  await button('Send to provider').click();
  await expect.poll(() => sent.length).toBe(10);
  const replacement = page.waitForResponse(response => response.url().endsWith('/executions/stream'));
  await page.locator('#refresh-dashboard').dispatchEvent('click');
  await replacement;
  await expect(page.locator('[data-tile-id=channels] .bar-number').first()).toHaveText('42');
  release();
  await expect(dialog).toContainText('The result or conversation changed');
  await expect(page.locator('body')).not.toContainText('Late answer');
  await button('Done').click();

  response = 'denied';
  await open();
  await button('Send to provider').click();
  await expect(dialog).toHaveCount(0);
  await expect(page.locator('#tile-grid')).toBeEmpty();
  assert.equal(sent.length, 11);
  assert.deepEqual(reads, [...original, api + '/orders/context', api + '/orders/executions/stream']);
  assert.deepEqual(unexpected, []);
  console.log('Displayed result, two-step consent, provider policy, disabled, automatic, Stop, chat-only recovery and denial passed at 390/1440.');
});
