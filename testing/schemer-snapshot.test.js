import assert from 'node:assert/strict';
import test from 'node:test';
import { CacheBudget, ResultCache } from '../src/schemii/schemer/web/result-cache.js';
import { DashboardStreams } from '../src/schemii/schemer/web/dashboard-streams.js';
import { comparisonNote } from '../src/schemii/schemer/web/time-analysis.js';
import { dashboardSnapshot, snapshotTime, tileSnapshot } from '../src/schemii/schemer/web/snapshot-status.js';

const batch = '2026-10-08T11:15:30.012345+00:00', later = '2026-10-08T07:17:41-04:00';
const tile = { id: 'sales', kind: 'bar', dimensions: [{}], measures: [{}] };
const status = (cache, truncated) => tileSnapshot(tile, cache, (cache.previous || cache).snapshot(), truncated);
const rows = { type: 'rows', columns: [{ name: 'Region' }, { name: 'Orders' }], rows: [['East', 0]] };
function completed(budget) {
  const cache = new ResultCache({ budget });
  cache.accept({ type: 'start', snapshotAt: batch });
  cache.accept(rows);
  cache.accept({ type: 'complete' });
  return cache;
}

test('snapshot labels use server time, batch identity and actual result state', () => {
  assert.equal(snapshotTime(later), '2026-10-08 11:17:41 UTC');
  for (const value of [undefined, null, '', 'invalid', '2026-10-08T08:30:00']) assert.equal(snapshotTime(value), '');
  const a = completed(), b = completed();
  a.group = b.group = {};
  const summarize = () => dashboardSnapshot([status(a), status(b)]).join(' · ');
  assert.equal(summarize(), 'Dashboard snapshot · 2026-10-08 11:15:30 UTC · 2 complete');
  b.group = null;
  assert.match(summarize(), /Mixed snapshots/); // Equal wall times need not identify the same execution.
  b.snapshotAt = later;
  assert.match(summarize(), /Batch 2026-10-08 11:15:30 UTC · Latest 2026-10-08 11:17:41 UTC/);
  b.snapshotAt = null;
  assert.match(status(b).stamp, /time unavailable/);
  assert.match(summarize(), /Some times unavailable/);
  assert.equal(status(a, true).state, 'Truncated');
  a.limitReached = true;
  assert.equal(status(a).state, 'Truncated');
  b.fail(new Error('Lost connection'));
  assert.match(status(b).status, /Failed · partial/);
  assert.doesNotMatch(summarize(), /complete/);
});

test('time comparisons inspect the baseline, including zero, for each measure and running total block', () => {
  const report = { ...tile, measures: [{}, {}], timeAnalysis: { comparison: 'prior_year', runningTotal: true } };
  const missing = ['2026', 10, 15, null, null, null, 10, 0, 15, null, 15];
  assert.equal(comparisonNote(report, [missing]), '1 missing prior-year value · 1 zero baseline (% unavailable)');
  assert.equal(comparisonNote(report, [['2026', 10, 0, 10, 0, 0, 10, '0.00', 0, null, 0]]),
    '1 zero baseline (% unavailable)');
  assert.equal(comparisonNote(report, [['2026', 10, 15, '0E-8', null, null, 10, '1E-999', 15, null, 15]]),
    '1 zero baseline (% unavailable)');
  assert.equal(comparisonNote(tile, [missing]), '');
});

test('previous rows stay separate from the active request through wait, start and recovery', () => {
  const budget = new CacheBudget({ rows: 1 });
  const previous = completed(budget);
  const attempt = new ResultCache({ budget });
  attempt.loading = true;
  assert.equal(status(attempt).state, 'Waiting');
  attempt.replace(previous);
  attempt.accept({ type: 'start', snapshotAt: later });
  assert.equal(status(attempt).state, 'Refreshing');
  assert.match(status(attempt).stamp, /Previous tile · 2026-10-08 11:15:30 UTC/);
  assert.deepEqual(attempt.snapshot().rows, []);
  attempt.fail(Object.assign(new Error('Busy'), { busy: true }));
  assert.match(status(attempt).status, /Waiting for capacity · stale preview/);
  const next = new ResultCache({ budget });
  next.replace(attempt);
  assert.equal(attempt.disposed, true);
  assert.equal(next.previous, previous);
  next.accept({ type: 'start', snapshotAt: later });
  next.accept(rows);
  assert.equal(budget.rows, 1);
  assert.equal(previous.disposed, true);
  assert.equal(budget.previews.size, 0);
  next.accept({ type: 'complete' });
  assert.match(status(next).stamp, /Individual · 2026-10-08 11:17:41 UTC/);
  const empty = new ResultCache({ budget });
  empty.replace(next);
  empty.accept({ type: 'complete', snapshotAt: later });
  assert.equal(status(empty).status, 'Complete · 0 groups');
  assert.equal(budget.bytes, 0);
});

test('a pending sibling preview yields space to new rows and clears on denial', () => {
  const budget = new CacheBudget({ rows: 1 });
  const waiting = new ResultCache({ budget });
  waiting.replace(completed(budget));
  const first = completed(budget);
  assert.deepEqual(first.rows, rows.rows);
  assert.equal(waiting.previous, null);
  const retry = new ResultCache({ budget });
  retry.replace(first);
  retry.accept({ type: 'start', snapshotAt: later });
  retry.accept({ type: 'error', code: 'report_access_revoked' });
  assert.equal(status(retry).stamp, '');
  assert.equal(retry.previous, null);
  assert.equal(first.rows.length, 0);
  assert.equal(budget.rows, 0);
  assert.equal(budget.previews.size, 0);
});

test('stopping reports confirmation separately and never stamps a failed start as a result', async () => {
  for (const [stop, label] of [['confirmed', 'Stopped'], ['unconfirmed', 'Stop unconfirmed']]) {
    const cache = new ResultCache({});
    cache.loading = true;
    cache.accept({ type: 'start', snapshotAt: later });
    const done = cache.close(Promise.resolve(stop));
    assert.equal(status(cache).state, 'Stopping');
    await done;
    assert.equal(status(cache).state, label);
    assert.equal(status(cache).stamp, '');
    cache.accept(rows);
    assert.deepEqual(cache.rows, []);
  }
});

test('a revision conflict after the first rows invalidates both rows and timestamp', () => {
  const cache = completed();
  cache.accept({ type: 'error', code: 'model_revision_conflict', message: 'Reload the report.' });
  assert.equal(status(cache).state, 'Stale');
  assert.equal(status(cache).stamp, '');
  assert.equal(cache.budget.rows, 0);
  assert.deepEqual(cache.snapshot().rows, []);
});

test('a refresh reuses previews only for an identical authorized scope and drops them on clear', () => {
  const view = {
    dashboard: { id: 'orders', ownerId: 'author', modelId: 'm', modelRevision: 1, revision: 2, tiles: [tile] },
    model: { id: 'm', revision: 1, definition: { scopes: [] }, bindingKey: 'a'.repeat(64) },
    permissions: { edit: false, drill: true, export: false }, body: { selections: {} },
  };
  const streams = new DashboardStreams({ changed() {}, running() {} });
  for (const change of [
    next => { next.model.bindingKey = 'b'.repeat(64); },
    next => { next.permissions.drill = false; },
    next => { next.body.selections = { region: 'East' }; },
    next => { next.dashboard.revision++; },
    next => { next.dashboard.tiles[0].dimensions = []; },
  ]) {
    streams.view = view;
    streams.main.set(tile.id, completed(streams.budget));
    streams.stop(true);
    streams.refresh('refreshing');
    streams.revalidate(structuredClone(view));
    assert.equal(streams.main.size, 1);
    const next = structuredClone(view);
    change(next);
    streams.revalidate(next);
    assert.equal(streams.main.size, 0);
    assert.equal(streams.budget.bytes, 0);
  }
});
