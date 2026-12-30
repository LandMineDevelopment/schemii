import { QueryControl, stopText } from '#common/query-control.js';
import { ownerAction } from '#common/http.js';

// HTTP errors arrive before admission. An error frame belongs to a stream that
// has already started, even when it precedes the first row.
export function lostAccess(error) {
  return [401, 403, 404, 410].includes(error?.status) || [
    'report_access_revoked', 'report_access_ambiguous', 'report_source_forbidden',
    'report_source_mismatch', 'report_action_forbidden', 'report_filter_forbidden',
    'report_parameter_forbidden', 'report_connection_changed', 'model_source_changed',
    'session_expired', 'authentication_required', 'permission_denied',
  ].includes(error?.code);
}

// A revision conflict on a read can mean a new row or field restriction.
// A rejected editor write has its own conflict recovery.
export function staleReport(error) {
  return ['dashboard_revision_conflict', 'model_revision_conflict'].includes(error?.code);
}

export function retryDelay(value) {
  if (/^\d+$/.test(value)) return Number(value) * 1000;
  const date = Date.parse(value);
  return Number.isFinite(date) ? Math.max(0, date - Date.now()) : 1000;
}

async function streamFailure(response) {
  const document = await response.json().catch(() => null);
  const problem = document?.error || document?.detail || document;
  const busy = response.status === 503 && problem?.code === 'report_capacity_exceeded';
  const message = problem?.code === 'owner_unavailable'
    ? 'The database owner is unavailable. Refresh the report to reconnect.'
    : typeof problem === 'string' ? problem : problem?.message;
  return Object.assign(new Error(message || `Report request failed (HTTP ${response.status}).`), {
    status: response.status, code: problem?.code, retryable: !!problem?.retryable,
    busy, retryAfterMs: busy ? retryDelay(response.headers.get('Retry-After')) : 0,
  });
}

/** Parse NDJSON incrementally, including split UTF-8 characters and partial lines. */
export async function readResultStream(url, body, onFrame, signal, control, fetcher = fetch) {
  const detach = control.listen(signal);
  try {
    const id = await control.reserve(url, 'POST');
    return await readStream(url, body, onFrame, signal, fetcher, id);
  } finally { detach(); }
}

async function readStream(url, body, onFrame, signal, fetcher, id) {
  const action = await ownerAction(url, 'POST', body, signal, fetcher);
  signal?.throwIfAborted();
  const response = await fetcher(action || url, { method: 'POST', credentials: 'same-origin', headers: { 'Query-Control': id, 'Content-Type': 'application/json', Accept: 'application/x-ndjson' }, body: JSON.stringify(body), signal });
  if (!response.ok) throw await streamFailure(response);
  if (!response.body) throw new Error('Streaming responses are unavailable in this browser.');
  const reader = response.body.getReader(), decoder = new TextDecoder(); let buffer = '', ended = false;
  const consume = line => { if (signal?.aborted || !line.trim()) return; const frame = JSON.parse(line); if (ended) throw new Error('Unexpected data after stream completion.'); onFrame(frame); if (frame.type === 'end') ended = true; };
  try {
    while (true) {
      const { value, done } = await reader.read(); buffer += decoder.decode(value, { stream: !done });
      let newline; while ((newline = buffer.indexOf('\n')) >= 0) { consume(buffer.slice(0, newline)); buffer = buffer.slice(newline + 1); }
      if (buffer.length > 20 * 1024 * 1024) throw new Error('A result batch exceeded the browser safety limit.');
      if (done) break;
    }
    if (buffer.trim()) consume(buffer);
    if (!ended) throw new Error('The result stream ended unexpectedly.');
  } finally { await reader.cancel().catch(() => {}); reader.releaseLock(); }
}

/** Shared across main results and drills; accounts conservatively for parsed JS values. */
export class CacheBudget {
  previews = new Set();
  constructor({ bytes = 64 * 1024 * 1024, rows = 50000 } = {}) { this.limit = bytes; this.rowLimit = rows; this.bytes = 0; this.rows = 0; }
  take(row, remaining = this.limit) {
    if (remaining <= 0) return 0;
    const bytes = JSON.stringify(row).length * 2 + row.length * 32 + 64;
    if (bytes > remaining) return 0;
    // Previous previews stay charged, but must not crowd out the new batch.
    for (const cache of this.previews) {
      if (this.rows < this.rowLimit && this.bytes + bytes <= this.limit) break;
      cache.dropPreview();
      cache.notify();
    }
    if (this.rows >= this.rowLimit || this.bytes + bytes > this.limit) return 0;
    this.bytes += bytes; this.rows++;
    return bytes;
  }
  release(bytes, rows) { this.bytes = Math.max(0, this.bytes - bytes); this.rows = Math.max(0, this.rows - rows); }
}

// Retained results can be inspected locally only after the refresh settles.
export function canExpand(cache) {
  if (!cache?.refresh) return !!cache;
  const shown = cache.retainedPreview || cache;
  return shown.complete && !shown.hasMore && ['failed', 'canceled'].includes(cache.refresh);
}

/** One eager stream; navigation only reads its bounded browser cache. */
export class ResultCache {
  constructor({ start, pageSize = 100, onChange = () => {}, budget = new CacheBudget() }) {
    Object.assign(this, { start, pageSize, onChange, budget, rows: [], columns: [], plan: null, started: false, closed: false, loading: false, hasMore: true, error: '', elapsedMs: 0, bytes: 0, limitReached: false });
    this.control = new QueryControl();
    this.controller = new AbortController(); this.listeners = new Set();
  }
  subscribe(callback) { this.listeners.add(callback); return () => this.listeners.delete(callback); }
  notify() { if (this.disposed) return; this.onChange(); for (const listener of this.listeners) listener(); }
  // A retained preview is inspectable but never supplies a replacement's
  // SQL, drill or cached export.
  get retainedPreview() { return this.error && this.previous; }
  replace(cache) {
    if (cache.previous) {
      this.previous = cache.previous;
      cache.previous = null;
      this.budget.previews.delete(cache);
    } else if (cache.complete && !cache.error) {
      void cache.close();
      this.previous = cache;
    }
    if (this.previous !== cache) cache.dispose();
    if (this.previous) this.budget.previews.add(this);
  }
  dropPreview() {
    if (!this.previous) return;
    this.previous.dispose();
    this.previous = null;
    this.budget.previews.delete(this);
  }
  accept(frame) {
    if (this.closed) return;
    if (frame.type === 'start') { this.started = true; this.plan = frame.plan || {}; this.snapshotAt = frame.snapshotAt; }
    // The start frame carries plans, before the server reserves an execution.
    if (frame.type === 'execution' || frame.type === 'rows') this.executing = true;
    if (frame.type === 'rows' && !this.limitReached) {
      if (frame.rows.length) this.dropPreview();
      if (!this.columns.length) this.columns = frame.columns.map((column, index) => ({ ...column, name: this.plan?.outputLabels?.[index] || column.name }));
      for (const row of frame.rows) {
        const bytes = this.rows.length < 10000 ? this.budget.take(row, 24 * 1024 * 1024 - this.bytes) : 0;
        if (!bytes) { this.limitReached = true; this.reason = 'browser_budget'; this.loading = false; this.hasMore = false; this.controller.abort(); break; }
        this.bytes += bytes; this.rows.push(row);
      }
    }
    if (frame.type === 'complete') {
      this.dropPreview();
      this.snapshotAt ??= frame.snapshotAt;
      this.limitReached ||= frame.limitReached;
      this.reason ||= frame.reason;
      // A complete pivot requires every occupied pair. Keep the cached
      // export, dashboard snapshot and matrix consistent on a short stream.
      if (this.plan?.pivot && !this.plan.drill && !this.limitReached
        && (frame.rowCount !== this.rows.length || this.rows[0]?.[16] > this.rows.length)) {
        this.limitReached = true;
        this.reason = 'incomplete_pivot';
      }
      this.hasMore = this.loading = false;
      if (this.plan?.scalar && !this.limitReached && frame.rowCount !== this.rows.length) {
        this.fail(new Error('The KPI did not receive all result rows.'));
      } else this.complete = true;
    }
    if (frame.type === 'error') {
      if (!this.started) this.dropPreview();
      this.fail(Object.assign(new Error(frame.message || 'The query failed.'), { code: frame.code }));
    }
    this.elapsedMs = Date.now() - this.startedAt; this.notify();
  }
  fail(error) {
    this.failure = error;
    this.loading = this.hasMore = this.complete = false;
    if (lostAccess(error) || staleReport(error) || ['invalid_pivot_result', 'pivot_too_large'].includes(error.code)) this.clearRows();
    else if (error.status >= 400 && error.status < 500) this.dropPreview();
    this.error = error.message + (this.rows.length ? ' Partial result.' : '');
  }
  clearRows() {
    this.dropPreview();
    this.budget.release(this.bytes, this.rows.length);
    this.bytes = this.rows.length = 0;
    this.columns = []; this.plan = null; this.snapshotAt = undefined;
  }
  loadMore() {
    if (this.pending) return this.pending;
    if (this.closed || !this.hasMore) return Promise.resolve(this.snapshot());
    this.loading = true; this.startedAt = Date.now(); this.notify();
    this.pending = this.run(); return this.pending;
  }
  async run() {
    try {
      await this.start(frame => this.accept(frame), this.controller.signal, this.control);
      if (!this.closed && !this.complete && !this.error && !this.limitReached) throw new Error('The result stream did not complete.');
    } catch (error) {
      const canceledAfterCompletion = this.complete && error.name === 'AbortError';
      if (!this.closed && !canceledAfterCompletion && (!this.limitReached || lostAccess(error))) {
        this.fail(error);
        this.notify();
      }
    } finally {
      this.loading = this.hasMore = false;
      this.elapsedMs = Date.now() - this.startedAt;
    }
    return this.snapshot();
  }
  async page(index) { await this.loadMore(); const offset = index * this.pageSize; return { ...this.snapshot(), rows: this.rows.slice(offset, offset + this.pageSize), pageOffset: offset }; }
  snapshot() {
    return {
      refresh: this.refresh, complete: !!this.complete, failure: this.failure, plan: this.plan, columns: this.columns, rows: this.rows,
      elapsedMs: this.elapsedMs, pageOffset: 0, hasMore: this.hasMore, loading: this.loading, reading: this.loading && !!this.executing,
      limitReached: this.limitReached, reason: this.reason, snapshotAt: this.snapshotAt,
      warnings: this.plan?.warnings || [], cachedRows: this.rows.length, error: this.error,
    };
  }
  async close(groupStop) {
    if (this.closed) return;
    this.closed = true;
    this.controller.abort();
    this.hasMore = false;
    if (this.loading && !this.disposed) {
      this.fail(Object.assign(new Error('Stopping…'), { stopState: 'requested' }));
      this.notify();
      const outcome = await (groupStop || this.control.stop());
      if (!this.disposed) {
        // Polling has ended. No more confirmations will arrive for this run.
        const state = outcome === 'requested' ? 'unconfirmed' : outcome;
        this.fail(Object.assign(new Error(stopText(state)), { stopState: state }));
        this.notify();
      }
    }
  }
  dispose() {
    if (this.disposed) return;
    this.disposed = true;
    void this.close();
    this.clearRows();
    this.error = ''; this.failure = null;
    this.listeners.clear();
  }
}

/** Fans one eager dashboard stream into independently browsable tile caches. */
export class DashboardResultGroup {
  constructor({ start }) { this.start = start; this.control = new QueryControl(); this.listeners = new Map(); this.controller = new AbortController(); }
  tile(tileId, callback) {
    this.listeners.set(tileId, callback);
    this.pending ||= Promise.resolve().then(() => {
      if (!this.controller.signal.aborted) return this.start(frame => this.accept(frame), this.controller.signal, this.control);
    });
    return this.pending;
  }
  accept(frame) {
    if (frame.type === 'start') {
      for (const tile of frame.tiles) this.listeners.get(tile.tileId)?.({ ...frame, plan: tile.plan });
      for (const error of frame.tileErrors || []) this.listeners.get(error.tileId)?.({ ...error, type: 'error' });
    } else if (frame.tileId) this.listeners.get(frame.tileId)?.(frame);
    else if (frame.type === 'error' || frame.type === 'execution') {
      for (const callback of this.listeners.values()) callback(frame);
    }
  }
  async close() {
    this.listeners.clear();
    this.controller.abort();
    return this.control.stop();
  }
}
