import { resultCount } from './scroll-results.js';
import { comparisonNote } from './time-analysis.js';
import { resultMeasureCount } from './dashboard-state.js';
import { staleReport } from './result-cache.js';

// The server reports when it started a snapshot, not when the underlying
// source last changed. Never substitute the browser clock or a completion time.
export function snapshotTime(value) {
  if (typeof value !== 'string' || !/(?:Z|[+-]\d\d:\d\d)$/.test(value)) return '';
  const date = new Date(value);
  if (!Number.isFinite(date.getTime())) return '';
  return date.toISOString().slice(0, 19).replace('T', ' ') + ' UTC';
}

export function refreshLabel(refresh) {
  return ({
    refreshing: 'Refreshing', failed: 'Refresh failed', canceled: 'Refresh canceled', waiting: 'Waiting for capacity',
  })[refresh] || '';
}

function resultState(cache, data, truncated) {
  if (!cache) return 'Not run';
  const refresh = refreshLabel(cache.refresh);
  if (refresh) return refresh;
  const request = cache.previous ? cache.snapshot() : data;
  if (request.failure?.busy) return 'Waiting for capacity';
  if (request.failure?.stopState) return ({
    requested: 'Stopping', confirmed: 'Stopped', completed: 'Finished before stop',
  })[request.failure.stopState] || 'Stop unconfirmed';
  if (staleReport(request.failure) || request.stale) return 'Stale';
  if (request.error) return cache.previous ? 'Refresh failed' : 'Failed';
  if (request.loading) return cache.previous ? 'Refreshing' : request.reading ? 'Running' : 'Waiting';
  if (truncated) return 'Truncated';
  return request.complete ? 'Complete' : 'Incomplete';
}

// The request and the displayed rows can belong to different snapshots.
export function tileSnapshot(tile, cache, data, chartTruncated = false) {
  const shown = cache?.previous || cache;
  const hasResult = data && (data.rows.length || data.complete);
  const previous = Boolean(hasResult && (cache.previous || cache.refresh));
  const truncated = chartTruncated || data?.limitReached;
  const state = resultState(cache, data, truncated);
  const stale = previous && state !== 'Refreshing';
  const partial = hasResult && (!data.complete || truncated);
  const lines = [state];
  if (stale) lines.push('stale preview');
  if (partial && state !== 'Truncated') lines.push(truncated ? 'truncated' : 'partial');
  if (hasResult && tile.kind !== 'kpi') lines.push(resultCount(tile, data));
  const time = hasResult && snapshotTime(data.snapshotAt);
  const origin = shown?.group ? 'batch' : 'tile';
  const label = previous ? 'Previous ' + origin : shown?.group ? 'Batch' : 'Individual';
  return {
    state, previous, stale, time, batch: !!shown?.group,
    source: hasResult ? shown.group || shown : null,
    request: cache?.loading ? cache.group || cache : null,
    reading: !!cache?.executing, checking: cache?.refresh === 'refreshing',
    tone: state === 'Not run' ? 'idle' : state === 'Complete' && time ? 'ready'
      : ['Waiting', 'Running', 'Refreshing'].includes(state) ? 'loading' : 'attention',
    status: lines.join(' · '),
    stamp: hasResult ? label + ' · ' + (time || 'Snapshot time unavailable') : '',
    comparison: hasResult && tile.timeAnalysis ? comparisonNote(tile, data.rows, resultMeasureCount(tile, data)) : '',
  };
}

export function dashboardSnapshot(tiles) {
  const counts = new Map(), sources = new Map();
  for (const tile of tiles) {
    counts.set(tile.state, (counts.get(tile.state) || 0) + 1);
    if (tile.source) sources.set(tile.source, tile);
  }
  const labels = [];
  if (sources.size === 1) {
    const { batch, time } = sources.values().next().value;
    labels.push(batch ? 'Dashboard snapshot' : 'Individual snapshot', time || 'Time unavailable');
  } else if (sources.size > 1) {
    labels.push('Mixed snapshots');
    const snapshots = [...sources.values()];
    const batches = snapshots.filter(item => item.batch);
    const times = snapshots.map(item => item.time).filter(Boolean).sort();
    const batch = batches.length === 1 && batches[0].time;
    if (batch) labels.push('Batch ' + batch);
    else if (times.length > 1 && times[0] !== times.at(-1)) labels.push('Earliest ' + times[0]);
    if (times.length && times.at(-1) !== batch) labels.push('Latest ' + times.at(-1));
    if (snapshots.some(item => !item.time)) labels.push('Some times unavailable');
  }
  const previous = tiles.filter(tile => tile.previous);
  if (previous.length && previous.length === tiles.length && counts.size === 1) {
    labels.push(previous[0].state, previous[0].stale ? 'Showing stale results' : 'Showing previous results');
  } else {
    for (const [state, count] of counts) labels.push(count + ' ' + state.toLowerCase());
    if (previous.length) labels.push(previous.length + (previous.every(tile => tile.stale) ? ' stale' : ' showing previous results'));
  }
  return labels;
}
