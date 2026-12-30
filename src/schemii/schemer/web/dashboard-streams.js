import { CacheBudget, DashboardResultGroup, ResultCache, lostAccess, readResultStream, staleReport } from './result-cache.js';
import { sameQuery, sourceChanged, verifyReportContext } from './dashboard-refresh.js';
import { controlledDownload } from '#common/query-control.js';

const MAX_DRILLS = 16;
const tileUrl = (view, id) => `${view.url}/tiles/${encodeURIComponent(id)}`;

// One in-memory view. Never index results by URL alone or persist them across
// a new context, selection, session or permission boundary.
export class DashboardStreams {
  constructor({ changed, running, denied, busy, verify }) {
    Object.assign(this, { changed, running, denied, busy, verify });
    this.main = new Map();
    this.drills = new Map();
    this.active = new Set();
    this.budget = new CacheBudget();
  }
  refresh(state, error) {
    if (staleReport(error) || (error?.status >= 400 && error.status < 500)) {
      this.stop();
      return;
    }
    for (const [id, cache] of this.main) {
      cache.refresh = state;
      this.changed(id);
    }
  }
  // A new context may still describe exactly the same authorized view. Only
  // then can the grid keep its old previews until the replacement rows arrive.
  revalidate(view) {
    const old = this.view;
    if (!old) return;
    try { verifyReportContext(old, view); }
    catch (error) {
      this.stop();
      if (!lostAccess(error)) throw error;
      return;
    }
    if (old.url !== view.url || JSON.stringify(old.body) !== JSON.stringify(view.body)
      || JSON.stringify(old.dashboard.optionalFilters) !== JSON.stringify(view.dashboard.optionalFilters)
      || JSON.stringify(old.dashboard.tiles) !== JSON.stringify(view.dashboard.tiles)) {
      this.stop();
      return;
    }
    this.view = view;
  }
  sameView(view) {
    const old = this.view;
    return old?.dashboard === view.dashboard && old.permissions === view.permissions && old.url === view.url
      && old.model === view.model && old.catalog === view.catalog
      && JSON.stringify(old.body) === JSON.stringify(view.body);
  }
  stop(keep = false, keepDrills = keep) {
    const group = this.group, groupStop = group?.close();
    this.group = null;
    for (const [id, cache] of this.main) {
      if (keep) void cache.close(cache.group === group ? groupStop : null);
      else { cache.dispose(); this.changed(id); }
    }
    if (!keep) this.main.clear();
    for (const [key, cache] of this.drills) {
      if (keepDrills && cache.reusable && cache.complete) continue;
      if (keep) void cache.close();
      cache.dispose();
      this.drills.delete(key);
    }
    this.active.clear();
    this.running(false);
    if (!keep) this.view = null;
  }
  // Reconcile only on successful PUT, never on tentative editor changes.
  saved(previous, view) {
    const old = this.view;
    if (!old) return;
    const next = view.dashboard;
    if (old.dashboard !== previous || previous.id !== next.id || previous.modelId !== next.modelId
      || previous.modelRevision !== next.modelRevision || !view.permissions.edit
      || JSON.stringify(previous.optionalFilters) !== JSON.stringify(next.optionalFilters)
      || JSON.stringify(old.body.selections) !== JSON.stringify(view.body.selections)) {
      this.stop();
      return;
    }
    // Retire subscribers before aborting the shared transport. Completed
    // siblings own their results even while other queries are still running.
    const groupStop = this.group?.close();
    const tiles = new Map(next.tiles.map(tile => [tile.id, tile]));
    for (const tile of previous.tiles) {
      const cache = this.main.get(tile.id);
      if (!cache) continue;
      if (!tiles.has(tile.id) || !sameQuery(tile, tiles.get(tile.id))) {
        this.remove(tile.id);
      } else if (cache.loading) {
        cache.clearRows();
        void cache.close(cache.group === this.group ? groupStop : null);
      } else if (!cache.complete || cache.refresh || cache.error || cache.limitReached) {
        this.remove(tile.id);
      } else {
        void cache.close();
      }
    }
    this.group = null;
    for (const cache of this.drills.values()) cache.dispose();
    this.drills.clear();
    this.view = view;
  }
  remove(id, replacement) {
    const cache = this.main.get(id);
    this.main.delete(id);
    if (this.group?.listeners.delete(id) && !this.group.listeners.size) void this.group.close();
    if (cache && replacement) replacement.replace(cache);
    else cache?.dispose();
    this.active.delete(cache);
    for (const [key, drill] of this.drills) {
      if (drill.tileId === id) { drill.dispose(); this.drills.delete(key); }
    }
    this.running(this.active.size > 0);
  }
  async all(view) {
    this.stop(this.sameView(view), false);
    this.view = view;
    const group = new DashboardResultGroup({
      start: (emit, signal, control) => readResultStream(`${view.url}/executions/stream`, view.body, emit, signal, control),
    });
    this.group = group;
    try {
      await Promise.all(view.dashboard.tiles.map(tile => this.run(view, tile, group)));
    } finally {
      group.listeners.clear();
      if (this.group === group) this.group = null;
    }
  }
  async run(view, tile, group = null) {
    if (!group && !this.sameView(view)) {
      this.stop();
      this.view = view;
    }
    const existing = this.main.get(tile.id);
    // Coalesce only an identical in-flight individual request. A new batch
    // or a refresh after completion must still get its own authorized read.
    if (!group && existing?.loading && !existing.group) return existing.pending;
    const cache = this.create(tile, null, group, !!existing);
    this.remove(tile.id, cache);
    this.main.set(tile.id, cache);
    this.active.add(cache);
    this.running(true);
    try { await cache.loadMore(); }
    finally {
      if (this.active.delete(cache)) this.running(this.active.size > 0);
    }
  }
  create(tile, selection, group = null, replacing = false) {
    const view = this.view, id = tile.id;
    const cache = new ResultCache({
      pageSize: tile.limit, budget: this.budget,
      start: async (emit, signal, control) => {
        if (group) return group.tile(id, emit);
        if (selection && view.permissions.drill !== true) throw sourceChanged();
        if (selection || replacing) await this.verify(view, signal);
        signal.throwIfAborted();
        return readResultStream(`${tileUrl(view, id)}/executions/stream`, { ...view.body, selection }, frame => {
          if (frame.type === 'start') frame = { ...frame, plan: frame.tiles.find(item => item.tileId === id)?.plan };
          // Never display a calculation preview as the raw records of one of
          // its components, including when a response has lost its start frame.
          if (selection?.componentIndex !== undefined && (
            (frame.type === 'start' && (frame.plan?.drill !== true || frame.plan.measure || frame.plan.drillComponents))
            || (frame.type === 'rows' && (frame.tileId !== id || !cache.plan)))) {
            throw new Error('These rows do not match the selected component. Refresh the tile.');
          }
          emit(frame);
        }, signal, control);
      },
      onChange: () => {
        if (lostAccess(cache.failure)) { this.denied(cache.failure); return; }
        if (staleReport(cache.failure)) { this.denied(sourceChanged()); return; }
        if (cache.failure?.busy) this.busy(cache.failure, group ? null : id, selection);
        if (!selection) this.changed(id);
      },
    });
    cache.tileId = id;
    // A title-only save may keep the preview, but cannot relabel its provenance.
    cache.dashboardRevision = view.dashboard.revision;
    cache.group = group;
    if (view.permissions.export) cache.download = (control, signal, update) => {
      // A title-only save can keep this preview while changing the dashboard revision.
      const requested = this.view;
      const current = () => !cache.disposed && this.view === requested && requested?.permissions.export;
      if (current()) return controlledDownload(`${tileUrl(requested, id)}/export`, {
        body: { ...requested.body, selection }, control, signal, update, current,
      });
    };
    return cache;
  }
  drill(tile, selection, refresh = false) {
    const key = JSON.stringify([tile.id, selection]);
    let cache = this.drills.get(key);
    this.drills.delete(key);
    if (refresh || !cache?.reusable) { cache?.dispose(); cache = null; }
    if (!cache) {
      // Bound all entries, including empty responses and failures which never
      // consume the shared row budget.
      if (this.drills.size >= MAX_DRILLS) {
        const oldest = this.drills.keys().next().value;
        this.drills.get(oldest).dispose(); this.drills.delete(oldest);
      }
      cache = this.create(tile, selection);
      // A viewer's drill grant can change without a dashboard revision.
      cache.reusable = this.view.permissions.edit;
    }
    this.drills.set(key, cache);
    return cache;
  }
  hideDrill(cache) {
    if (!cache || (cache.reusable && !cache.loading)) return;
    for (const [key, entry] of this.drills) {
      if (cache === entry) { this.drills.delete(key); cache.dispose(); }
    }
  }
}
