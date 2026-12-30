import assert from 'node:assert/strict';
import test from 'node:test';
import { DashboardStreams } from '../src/schemii/schemer/web/dashboard-streams.js';
import { DashboardResultGroup, ResultCache } from '../src/schemii/schemer/web/result-cache.js';
import { dashboardWork } from '../src/schemii/schemer/web/read-status.js';
import { tileSnapshot } from '../src/schemii/schemer/web/snapshot-status.js';

const tile = { id: 'orders', kind: 'detail' };
const snapshot = cache => tileSnapshot(tile, cache, (cache?.previous || cache)?.snapshot());
const rows = { type: 'rows', columns: [{ name: 'id' }], rows: [[42]] };

test('only pending Stop suppresses retry when the final poll still says requested', async () => {
  const previous = new ResultCache({});
  previous.accept(rows);
  previous.accept({ type: 'complete' });
  const cache = new ResultCache({});
  cache.replace(previous);
  cache.loading = true;
  let finish;
  cache.control.stop = () => new Promise(resolve => { finish = resolve; });
  const stopping = cache.close();
  assert.equal(cache.failure.stopState, 'requested');
  finish('requested');
  await stopping;
  assert.equal(cache.failure.stopState, 'unconfirmed');
  assert.equal(cache.retainedPreview, previous);
  assert.match(snapshot(cache).status, /Stop unconfirmed · stale preview/);
  cache.dispose();
});

test('a batch counts once, separates planning from execution and retires tiles independently', async () => {
  const group = new DashboardResultGroup({ start() {} });
  const caches = ['a', 'b', 'c'].map(id => {
    const cache = new ResultCache({});
    cache.group = group;
    cache.loading = true;
    group.tile(id, frame => cache.accept(frame));
    return cache;
  });
  const [a, b, c] = caches;
  const work = () => dashboardWork(caches.map(snapshot));
  assert.equal(work(), '1 request waiting · 3 tiles left');
  group.accept({ type: 'start', tiles: [{ tileId: 'a' }, { tileId: 'b' }], tileErrors: [{ tileId: 'c', message: 'Invalid' }] });
  assert.equal(work(), '1 request waiting · 2 tiles left');
  assert.equal(snapshot(a).state, 'Waiting');
  group.accept({ type: 'execution', executionId: 'private' });
  assert.equal(work(), '1 source read active · 2 tiles left');
  assert.equal(snapshot(c).state, 'Failed');
  group.accept({ ...rows, tileId: 'a' });
  group.accept({ type: 'complete', tileId: 'a' });
  assert.equal(work(), '1 source read active · 1 tile left');
  const single = new ResultCache({});
  single.replace(a);
  single.loading = true;
  caches[0] = single;
  assert.equal(work(), '1 source read active · 1 request waiting · 2 tiles left');
  single.accept({ type: 'execution' });
  assert.equal(work(), '2 source reads active · 2 tiles left');
  group.accept({ ...rows, tileId: 'b' });
  await b.close(Promise.resolve('confirmed'));
  assert.deepEqual(b.rows, [[42]]);
  assert.match(snapshot(b).status, /Stopped · partial/);
  assert.equal(work(), '1 source read active · 1 tile left');
  single.accept({ type: 'complete' });
  assert.equal(work(), 'Refresh queries 3 tiles · Expand uses cached rows');
  for (const cache of caches) cache.dispose();
});

test('duplicate pending tile refresh joins one verification, a later refresh checks access again', async () => {
  const view = { dashboard: { tiles: [tile] }, model: {}, catalog: {}, permissions: { edit: true }, body: {}, url: '/report' };
  const checks = [], denied = [];
  const streams = new DashboardStreams({
    verify: () => new Promise((resolve, reject) => checks.push(reject)),
    denied: error => denied.push(error.code), changed() {}, running() {},
  });
  streams.view = view;
  const preview = new ResultCache({ budget: streams.budget });
  preview.accept(rows);
  preview.accept({ type: 'complete' });
  streams.main.set(tile.id, preview);
  const first = streams.run(view, tile), second = streams.run({ ...view }, tile);
  assert.equal(checks.length, 1);
  const request = streams.main.get(tile.id);
  assert.equal(request.previous, preview);
  assert.equal(dashboardWork([snapshot(request)]), '1 request waiting · 1 tile left');
  checks[0](new Error('Network unavailable'));
  await Promise.all([first, second]);
  assert.equal(snapshot(request).stale, true);
  assert.doesNotMatch(dashboardWork([snapshot(request)]), /Expand/);
  const retry = streams.run(view, tile);
  assert.equal(checks.length, 2);
  checks[1](Object.assign(new Error('Changed'), { code: 'dashboard_revision_conflict' }));
  await retry;
  assert.deepEqual(denied, ['report_source_mismatch']);
  assert.equal(streams.budget.rows, 0);
  assert.equal(preview.disposed, true);
  streams.stop();
});
