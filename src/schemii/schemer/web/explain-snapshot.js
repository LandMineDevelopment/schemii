import { element } from '#common/dom.js';
import { isKpiMeasure, resultMeasureCount } from './dashboard-state.js';

const maxBytes = 64 * 1024;
const encoder = new TextEncoder();
const bytes = value => encoder.encode(JSON.stringify(value)).length;
const scalar = value => value === null || typeof value === 'string' || typeof value === 'boolean' || Number.isFinite(value);
const positive = value => Number.isSafeInteger(value) && value > 0;
const timestamp = /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})$/;
const reasons = new Set(['row_limit', 'byte_limit', 'dashboard_row_limit', 'dashboard_byte_limit', 'database_limit', 'browser_budget']);

function available({ dashboard, model, body }, tile, cache) {
  if (!cache?.complete || cache.refresh || cache.disposed || cache.loading || cache.error || cache.failure || cache.plan?.drill
    || !cache.rows.length || cache.tileId !== tile.id || cache.dashboardRevision !== dashboard.revision
    || body.expectedRevision !== dashboard.revision || model.id !== dashboard.modelId || model.revision !== dashboard.modelRevision
    || !positive(dashboard.revision) || !positive(model.revision) || !dashboard.id || !tile.id || !model.id
    || typeof cache.limitReached !== 'boolean' || (cache.reason != null && !reasons.has(cache.reason))
    || !timestamp.test(cache.snapshotAt) || !Number.isFinite(Date.parse(cache.snapshotAt))) return false;
  if (tile.kind === 'detail') return true;
  const measures = resultMeasureCount(tile, cache);
  if (!measures) return false;
  return tile.kind !== 'kpi' || (cache.plan?.scalar === true && isKpiMeasure(tile, measures) && !cache.limitReached
    && cache.rows.length === 1 && cache.columns.length === 1
    && (!tile.comparison || Boolean(tile.measure) === Boolean(cache.plan.measure)));
}

// Copy one prefix, in cache order. Count the compact wire representation including
// provenance, commas and both flags. Never trim a cell or silently skip a row.
export function sampledSnapshot(dashboard, tileId, cache) {
  const { snapshotAt, reason, rows, limitReached = false } = cache;
  const columns = cache.columns.map(column => column.name);
  if (!columns.length || columns.length > 128 || columns.some(name => typeof name !== 'string' || !name.trim())) {
    throw new Error('Choose a result with 1–128 named columns.');
  }
  const snapshot = {
    dashboardId: dashboard.id, dashboardRevision: dashboard.revision, tileId,
    modelId: dashboard.modelId, modelRevision: dashboard.modelRevision,
    snapshotAt, limitReached, reason: reason || null, partial: true, truncated: true,
    cachedRows: rows.length, columns, rows: [],
  };
  let size = bytes(snapshot);
  for (const row of rows) {
    if (snapshot.rows.length === 100) break;
    if (!Array.isArray(row) || row.length !== columns.length || !row.every(scalar)) {
      throw new Error('This result contains values that cannot be shared. Choose another tile.');
    }
    if (row.some(cell => typeof cell === 'string' && cell.length > maxBytes)) break;
    size += bytes(row) + (snapshot.rows.length ? 1 : 0);
    const last = snapshot.rows.length + 1 === rows.length;
    // Each flag that switches from true to false needs one extra byte.
    if (size + (last ? (limitReached ? 1 : 2) : 0) > maxBytes) break;
    snapshot.rows.push([...row]);
  }
  if (!snapshot.rows.length) throw new Error('No complete row fits in the 64 KiB sharing limit. Choose another tile.');
  snapshot.truncated = snapshot.rows.length < rows.length;
  snapshot.partial = limitReached || snapshot.truncated;
  return snapshot;
}

function preview({ dashboard, model }, snapshot) {
  const { columns, rows, cachedRows, partial, truncated, limitReached, snapshotAt } = snapshot;
  const flags = [partial ? 'Partial' : 'Complete', limitReached && 'Preview limit', truncated && 'Sample truncated'];
  const count = `${rows.length} of ${cachedRows} cached ${cachedRows === 1 ? 'row' : 'rows'}`;
  const table = element('table', { attrs: { 'aria-label': 'Exact sample in cache order' } }, [
    element('thead', {}, [element('tr', {}, columns.map(text => element('th', { text, attrs: { scope: 'col' } })))]),
    element('tbody', {}, rows.map(row => element('tr', {}, row.map(value => element('td', { text: JSON.stringify(value) }))))),
  ]);
  return element('section', { className: 'explain-snapshot' }, [
    element('p', { text: `${dashboard.name} v${dashboard.revision} · ${model.name} v${model.revision}` }),
    element('strong', { className: partial ? 'partial' : '', text: [count, ...flags].filter(Boolean).join(' · ') }),
    element('time', { text: 'Snapshot · ' + snapshotAt, attrs: { datetime: snapshotAt } }),
    element('div', { attrs: { tabindex: 0, role: 'region', 'aria-label': 'Sample rows' } }, [table]),
    element('details', {}, [element('summary', { text: 'Exact snapshot and IDs' }),
      element('pre', { text: JSON.stringify(snapshot, null, 2), attrs: { tabindex: 0 } })]),
    element('p', { text: 'These browser rows are unverified evidence. No source query checks the values or totals.' }),
  ]);
}

export function explanationChoices(streams, authorized) {
  const view = streams.view;
  if (!view || !authorized(view)) return [];
  const { dashboard, model } = view;
  return dashboard.tiles.flatMap(tile => {
    const cache = streams.main.get(tile.id);
    if (!available(view, tile, cache)) return [];
    function prepare() {
      const snapshot = sampledSnapshot(dashboard, tile.id, cache);
      const { rows, columns, plan } = cache;
      function current() {
        return streams.view === view && authorized(view) && streams.main.get(tile.id) === cache
          && dashboard.tiles.includes(tile) && tile.id === snapshot.tileId && dashboard.id === snapshot.dashboardId
          && model.id === snapshot.modelId && model.revision === snapshot.modelRevision
          && dashboard.revision === snapshot.dashboardRevision && available(view, tile, cache)
          && cache.snapshotAt === snapshot.snapshotAt && cache.rows === rows && cache.columns === columns && cache.plan === plan
          && rows.length === snapshot.cachedRows && Boolean(cache.limitReached) === snapshot.limitReached
          && (cache.reason || null) === snapshot.reason && columns.length === snapshot.columns.length
          && columns.every((column, i) => column.name === snapshot.columns[i])
          && snapshot.rows.every((row, i) => rows[i]?.length === row.length && row.every((value, j) => value === rows[i][j]));
      }
      return { snapshot, current, preview: () => preview(view, snapshot) };
    }
    // Named tiles, including redacted viewer projections, can only be run by
    // the dashboard. The assistant's fresh-query tool accepts inline tiles.
    const inline = tile.kind === 'detail' || tile.measures?.length;
    return [{ label: tile.title, prepare, refreshPrompt: inline ? freshTilePrompt(tile.id) : null }];
  });
}

export function freshTilePrompt(tileId) {
  return `Rerun tile ${tileId || 'the saved tile'} on this dashboard and explain its current results. The data may have changed since the earlier run.`;
}
