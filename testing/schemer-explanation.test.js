import test from 'node:test';
import assert from 'node:assert/strict';
import { explanationChoices, sampledSnapshot } from '../src/schemii/schemer/web/explain-snapshot.js';

function report() {
  const tile = { id: 'regions', title: 'Regions', kind: 'detail' };
  const dashboard = { id: 'orders', revision: 5, modelId: 'sales', modelRevision: 2, tiles: [tile] };
  const cache = {
    tileId: tile.id, dashboardRevision: 5, complete: true, limitReached: false,
    snapshotAt: '2026-10-08T11:15:30.012345+00:00', columns: [{ name: 'Region' }], rows: [['West']],
  };
  const view = { dashboard, model: { id: 'sales', revision: 2 }, body: { expectedRevision: 5 } };
  const streams = { view, main: new Map([[tile.id, cache]]) };
  return { cache, streams, dashboard, tile };
}

test('one original, scalar, UTF-8 bounded prefix uses the exact flags at the byte boundary', () => {
  const { dashboard, tile, cache } = report();
  const sample = () => sampledSnapshot(dashboard, tile.id, cache);
  const size = () => Buffer.byteLength(JSON.stringify(sample()));
  cache.rows = Array.from({ length: 101 }, (_, i) => [i]);
  assert.deepEqual(sample().rows, cache.rows.slice(0, 100));
  assert.equal(sample().cachedRows, 101);
  assert.equal(sample().partial && sample().truncated, true);
  cache.rows = [['雪"\n'], ['']];
  cache.rows[1][0] = 'A'.repeat(65536 - size());
  assert.equal(size(), 65536);
  assert.equal(sample().partial || sample().truncated, false);
  cache.rows[1][0] += '!';
  assert.deepEqual(sample().rows, [['雪"\n']]);
  assert.equal(sample().partial && sample().truncated, true);
  cache.rows = [['雪'.repeat(30000)]];
  assert.throws(sample, /64 KiB/);
  for (const value of [{ query: 'private' }, undefined, [], NaN, Infinity]) {
    cache.rows = [[value]];
    assert.throws(sample, /cannot be shared/);
  }
  cache.rows = [Array(128).fill(null)];
  cache.columns = Array(128).fill({ name: 'Count' });
  assert.equal(sample().columns.length, 128);
  cache.columns.push({ name: 'Extra' });
  assert.throws(sample, /128/);
});

test('a preview limit differs from sample truncation and copies never follow cache mutations', () => {
  const { streams, cache } = report();
  Object.assign(cache, { limitReached: true, reason: 'browser_budget', plan: { sql: 'private' } });
  const sample = explanationChoices(streams, () => true)[0].prepare();
  assert.equal(sample.current(), true);
  cache.rows[0][0] = 'East';
  assert.equal(sample.current(), false);
  assert.deepEqual(sample.snapshot, {
    dashboardId: 'orders', dashboardRevision: 5, modelId: 'sales', modelRevision: 2, tileId: 'regions',
    snapshotAt: cache.snapshotAt, limitReached: true, reason: 'browser_budget', partial: true, truncated: false,
    cachedRows: 1, columns: ['Region'], rows: [['West']],
  });
});

test('access, revision, selected tile and displayed snapshot are checked at every handoff', () => {
  for (const change of [
    ({ streams }) => { streams.view = { ...streams.view }; },
    ({ streams }) => { streams.view.model.revision++; },
    ({ streams, cache, tile }) => streams.main.set(tile.id, { ...cache }),
    ({ dashboard }) => { dashboard.revision++; },
    ({ dashboard, tile }) => { dashboard.tiles = [{ ...tile }]; },
    ({ tile }) => { tile.id = 'other'; },
    ({ cache }) => { cache.rows.push(['South']); },
    ({ cache }) => { cache.columns[0].name = 'Renamed'; },
    ({ cache }) => { cache.snapshotAt = '2026-10-08T11:15:31Z'; },
    ({ cache }) => { cache.refresh = 'failed'; },
    ({ cache }) => { cache.disposed = true; },
  ]) {
    const source = report();
    let authorized = true;
    const sample = explanationChoices(source.streams, () => authorized)[0].prepare();
    authorized = false;
    assert.equal(sample.current(), false);
    authorized = true;
    change(source);
    assert.equal(sample.current(), false);
  }
  for (const patch of [
    { loading: true }, { refresh: 'canceled' }, { complete: false }, { dashboardRevision: 4 }, { reason: 'unexpected' },
    { plan: { drill: true } }, { error: 'Interrupted' }, { rows: [] }, { tileId: 'elsewhere' },
    { snapshotAt: '2026-10-08T11:15:30' }, { snapshotAt: null },
  ]) {
    const { streams, cache } = report();
    Object.assign(cache, patch);
    assert.deepEqual(explanationChoices(streams, () => true), []);
  }
});
