import test from 'node:test';
import assert from 'node:assert/strict';
import { QueryControl, controlledDownload, receiptState, stopText } from '#common/query-control.js';
import { DashboardStreams } from '../src/schemii/schemer/web/dashboard-streams.js';

const id = 'ctl_' + 'a'.repeat(32);
for (const state of ['completed','confirmed','active']) test('lost Stop reply then ' + state, async () => {
  const methods = [];
  const control = new QueryControl(async (_, options) => {
    methods.push(options.method);
    if (options.method === 'POST') {
      assert.equal(options.body.path, '/preview');
      return { id };
    }
    if (options.method === 'DELETE') throw new Error('reply lost');
    return { state };
  });
  await control.reserve('/preview?cursor=private', 'GET');
  const stop = control.stop();
  assert.equal(control.stop(), stop);
  assert.equal(await stop, state === 'active' ? 'unconfirmed' : state);
  assert.deepEqual(methods, ['POST', 'DELETE', 'GET']);
  await assert.rejects(control.reserve('/next', 'GET'));
  assert.equal(receiptState({ status: 'running' }), 'requested');
  assert.equal(new Set(['confirmed','requested','unconfirmed','completed'].map(stopText)).size, 4);
});

test('one pending report, two consumers and Stop after the final detach', async t => {
  let started, stopped=0;
  const sent = new Promise(resolve => { started = resolve; });
  const streams = new DashboardStreams({ changed() {}, running() {} });
  t.mock.method(globalThis, 'fetch', async (url, options) => {
    if (url.endsWith('/query-controls')) return Response.json({ id });
    if (url.endsWith(id)) {
      assert.equal(options.method, 'DELETE');
      stopped++;
      return Response.json({ state: 'confirmed' });
    }
    assert.equal(options.headers['Query-Control'], id);
    return new Promise((_,reject) => {
      options.signal.addEventListener('abort', () => reject(options.signal.reason));
      started();
    });
  });
  const pending = streams.all({ url: '/report', body: {}, dashboard: { tiles: [{ id: 'a' }, { id: 'b' }] }, permissions: {} });
  await sent;
  const group = streams.group;
  streams.remove('a');
  assert.equal(group.controller.signal.aborted, false);
  streams.remove('b');
  await pending;
  assert.equal(await group.control.stopping, 'confirmed');
  assert.equal(stopped, 1);
});

test('form control stays out of the URL and targets just this transfer', async t => {
  const previous = globalThis.document;
  t.after(() => { globalThis.document = previous; });
  const control = new QueryControl(async (_, {method}) => method === 'POST' ? { id } : { state: 'confirmed' });
  let form;
  globalThis.document = {
    createElement: () => ({}),
    body: { append() {} },
  };
  globalThis.document.createElement = tag => tag !== 'form' ? {} : (form = {
    fields: {}, append(input) { this.fields[input.name] = input.value; },
    submit() { void control.stop(); }, remove() {},
  });
  const state = await controlledDownload('/report/export', { control, current: () => true, body: { selection: 1 } });
  assert.equal(state, 'confirmed');
  assert.equal(form.hidden, true);
  assert.equal(form.action, '/report/export');
  assert.deepEqual(form.fields, { control: id, payload: '{"selection":1}' });
});
