import { createQueryPlanView, MAX_PLAN_NODES, parseQueryPlan } from "#common/query-plan.js";
import { downloadContent } from "#common/ui.js";
import { stopText } from "#common/query-control.js";
import { snapshotReadApi, SNAPSHOT_PAGE_SIZE } from "./api.js";
import { renderSnapshotPage, validSnapshotPage } from "./snapshot-results.js";

const expired = "Result expired. Run the query or reload the table to continue.";

function failure(error, busy) {
  if (error.code === "snapshot_cancelled") return "Read cancelled.";
  if (error.status === 410) return expired;
  if ([401, 403, 404].includes(error.status)) return "Access unavailable. Reload the diagram to check permissions.";
  if (error.status === 422) {
    if (busy === "export") return "CSV exceeds the export limit. Select fewer rows or columns.";
    if (error.code === "snapshot_limit") return "Read limit reached. Select fewer rows or columns.";
    return "Read rejected. Check the table, columns and limits. Only one supported SELECT is allowed.";
  }
  if (error.code === "snapshot_busy" || error.code === "metadata_capacity_exceeded") {
    return "Schemii is busy. Wait for an active operation to finish, then run the read again.";
  }
  if (error.status === 503) return "The source is temporarily unavailable. Try again later.";
  if (error.status === 504 || error.code === "request_timeout" || error.name === "TimeoutError") {
    return "Read timed out. Try a smaller selection.";
  }
  return "Could not complete the read. Check your connection and try again.";
}

function validLease(lease, readId) {
  return lease?.readId === readId && Number.isFinite(lease.expiresInSeconds)
    && lease.expiresInSeconds > 0 && lease.expiresInSeconds <= 120;
}

// The server starts each lifetime before its response reaches us. Count from
// dispatch, including the time spent waiting for the response. Wall time covers
// sleep on devices that pause performance.now(), and monotonic time covers a
// clock adjustment backwards.
const requestStart = () => ({ wall: Date.now(), monotonic: performance.now() });
const remaining = read => Math.min(read.expiresAt - Date.now(), read.deadline - performance.now());

// A reservation, its run, and every delivery share one cancellation boundary.
// Retire on replacement even if a response wins the race with abort().
export function createSnapshotReader(api, { workspace, render, invalidate, canExplain, download = downloadContent }) {
  let active = null, revision = 0;
  let busy = null;
  let page = null;
  let notice = "";

  function refresh() {
    // An input event or a resumed view can run before an overdue timer.
    if (active && !current(active)) return;
    render({ busy, notice, page, expiresAt: active?.expiresAt });
  }

  function update(phase, message = "") {
    busy = phase;
    notice = message;
    refresh();
  }

  function retire(read) {
    if (read.readId) {
      // Best effort when offline or navigating away. The server also expires
      // abandoned reservations and results without a client heartbeat.
      void api.retire(read.workspace.id, read.readId).catch(() => {});
    }
  }

  async function stop() {
    const read = active;
    if (!read || !busy) return;
    const outcome = api.stop?.(read.controller.signal);
    clear(stopText("requested"));
    const expected = revision;
    const state = await outcome;
    if (revision === expected && !active && workspace() === read.workspace) update(null, stopText(state));
  }

  function clear(notice = "") {
    revision++;
    const read = active;
    active = page = null;
    if (read) {
      clearTimeout(read.timer);
      read.controller.abort();
      retire(read);
    }
    update(null, notice);
  }

  function current(read) {
    if (active !== read) return false;
    if (workspace() !== read.workspace || (read.planSql && !canExplain())) clear();
    else if (read.expiresAt !== undefined && remaining(read) <= 0) clear(expired);
    return active === read;
  }

  function acceptLease(read, lease, start) {
    if (!current(read)) return false;
    if (!validLease(lease, read.readId)) throw new Error("Invalid read lease");
    clearTimeout(read.timer);
    const duration = lease.expiresInSeconds * 1000;
    read.expiresAt = start.wall + duration;
    read.deadline = start.monotonic + duration;
    const delay = remaining(read);
    if (delay <= 0) {
      clear(expired);
      return false;
    }
    read.timer = setTimeout(() => {
      if (read === active) clear(expired);
    }, delay);
    return true;
  }

  async function deliver(read, offset) {
    const result = await api.page(read.workspace.id, read.readId, offset, read.controller.signal);
    if (!current(read)) return;
    if (!validSnapshotPage(result, offset, page)) throw new Error("Invalid result page");
    page = result;
    update(null);
  }

  async function deliverPlan(read) {
    // Read the original lease to completion, without publishing partial pages.
    const rows = [];
    let result;
    do {
      const next = await api.page(read.workspace.id, read.readId, rows.length, read.controller.signal);
      if (!current(read)) return;
      if (!validSnapshotPage(next, rows.length, result)) throw new Error("Invalid plan page");
      for (const row of next.rows) rows.push(row.map(cell => {
        if (cell.storageClass === "blob") return cell;
        if (cell.storageClass === "integer" && Number.isSafeInteger(Number(cell.value))) return Number(cell.value);
        return cell.value;
      }));
      result = next;
    } while (result.hasMore && rows.length < MAX_PLAN_NODES);
    const plan = parseQueryPlan({ columns: result.columns, rows, version: result.version,
      truncated: result.hasMore || result.possiblyIncomplete }, read.workspace.backend);
    page = { plan, sql: read.planSql, analyze: false, capturedAt: new Date().toISOString() };
    update(null);
  }

  async function request(read, phase, operation) {
    update(phase);
    if (active !== read) return;
    try {
      await operation();
    } catch (error) {
      if (!current(read)) return;
      clear(failure(error, phase));
      if ([401, 403, 404].includes(error.status)) invalidate("verify");
      else if (error.status === 409 && error.code !== "snapshot_cancelled") invalidate("changed");
      else if (["snapshot_unavailable", "sqlite_unavailable"].includes(error.code)) invalidate("unavailable");
    }
  }

  function run(body) {
    const saved = workspace();
    if (!saved || busy) return;
    const planSql = body.operation === "explain" ? body.sql : null;
    if (body.operation === "explain" && (!planSql || !canExplain())) return;
    if (active) clear();
    const read = { workspace: saved, controller: new AbortController(), planSql };
    const { signal } = read.controller;
    active = read;
    return request(read, body.operation, async () => {
      const reservationStart = requestStart();
      const lease = await api.reserve(saved.id, body.operation, saved.fingerprint, signal);
      if (typeof lease?.readId !== "string" || !/^[a-zA-Z0-9_-]+$/.test(lease.readId)) throw new Error("Invalid read ID");
      read.readId = lease.readId;
      if (read !== active) return retire(read);
      if (!acceptLease(read, lease, reservationStart)) return;
      const runStart = requestStart();
      const result = await api.run(saved.id, read.readId, body, signal);
      if (!acceptLease(read, result, runStart)) return;
      if (planSql) await deliverPlan(read);
      else await deliver(read, 0);
    });
  }

  function turn(direction) {
    const read = active;
    if (busy || !page || !current(read)) return;
    const available = direction === 1 ? page.hasMore : direction === -1 && page.offset > 0;
    if (!available) return;
    return request(read, "page", () => deliver(read, page.offset + direction * SNAPSHOT_PAGE_SIZE));
  }

  function exportCsv() {
    const read = active;
    if (busy || !page || page.plan || !current(read)) return;
    return request(read, "export", async () => {
      const csv = await api.csv(read.workspace.id, read.readId, read.controller.signal);
      if (!current(read)) return;
      download(csv, "snapshot-results.csv");
      update(null, "CSV download started.");
    });
  }

  return { run, turn, exportCsv, stop, clear, refresh,
    canDownload: record => record === page && active && current(active) };
}

const progress = {
  browse: "Loading rows…", query: "Running SELECT…", explain: "Estimating plan…", page: "Loading page…", export: "Preparing CSV…",
};

export function queryProblem(sql) {
  if (sql.length > 8192 || new Blob([sql]).size > 8192) return "SQL exceeds the 8 KiB limit.";
  if (!sql.trim()) return "";
  // A typing aid only. The provider owns parsing and read authorization. Ignore
  // separators inside comments, quoted identifiers and string literals.
  const tokens = sql.replace(/(--[^\n]*|\/\*[\s\S]*?\*\/)|'[^']*'|"[^"]*"|`[^`]*`|\[[^\]]*\]/g,
    (_, comment) => comment ? " " : "x");
  if (!/^\s*select\b/i.test(sql) || sql.includes("\0") || /;\s*\S/.test(tokens)) {
    return "Enter one SELECT statement.";
  }
  return "";
}

function resultSummary(page, expiresAt, browse) {
  const expires = new Date(expiresAt).toLocaleTimeString();
  if (page.plan) return `Estimated plan · Expires at ${expires}`;
  const range = page.totalRows > 1 ? `${page.offset + 1}–${page.offset + page.rows.length} of ${page.totalRows} rows`
    : page.totalRows ? "1 row" : "No rows";
  const order = browse ? (page.stableKey ? "Key order" : "No stable key · order may change on reload") : "";
  const partial = page.possiblyIncomplete ? "Results may be incomplete. CSV includes retained rows only." : "";
  return [range, order, `Expires at ${expires}`, partial].filter(Boolean).join(" · ");
}

export function bindSnapshotReads({ workspace, invalidate, canExport, canExplain }) {
  const get = id => document.getElementById(`snapshot-${id}`);
  const draft = get("sql");
  const grid = get("grid");
  const status = get("read-status");
  const cancel = get("cancel");
  const paging = get("paging");
  const reader = createSnapshotReader(snapshotReadApi, { workspace, invalidate, render, canExplain });
  let table = null;
  let changed = false;
  let state = {};
  let unavailable = "";

  function render(next) {
    const { busy, notice, page, expiresAt } = next;
    const focus = document.activeElement;
    const focusedResult = grid.contains(focus) || paging.contains(focus);
    const query = table === null;
    const problem = query ? queryProblem(draft.value) : "";
    get("run").hidden = !query || Boolean(busy);
    const live = Boolean(workspace());
    get("run").disabled = !live || !draft.value.trim() || Boolean(problem || busy);
    get("explain").hidden = !query || !canExplain() || Boolean(busy);
    get("explain").disabled = get("run").disabled || get("explain").hidden;
    get("retry").hidden = query || Boolean(busy);
    get("retry").disabled = !live;
    cancel.hidden = !busy;
    paging.hidden = !page || Boolean(page.plan);
    get("previous").disabled = Boolean(busy) || !page?.offset;
    get("next").disabled = Boolean(busy) || !page?.hasMore;
    get("export").hidden = !canExport();
    get("export").disabled = Boolean(busy) || !page;
    grid.setAttribute("aria-busy", String(Boolean(busy)));
    grid.hidden = !page;
    if (page !== state.page) {
      grid.className = page?.plan ? "query-plan-region" : "sqlite-grid";
      if (page?.plan) {
        grid.replaceChildren(createQueryPlanView(page, { canDownload: reader.canDownload }));
        grid.scrollTop = grid.scrollLeft = 0;
      } else renderSnapshotPage(grid, page);
    }
    const message = [
      !live ? unavailable : progress[busy] || notice, problem,
      page && changed && "Draft changed since the last run.",
      page && resultSummary(page, expiresAt, !query),
    ].filter(Boolean).join(" ") || "Run a query to see results here.";
    if (status.textContent !== message) status.textContent = message;
    status.dataset.warning = String(Boolean(problem || page?.possiblyIncomplete || !live || (!page && notice)));
    if (busy && !state.busy && focus !== draft) cancel.focus();
    if (!busy && live && (focus === cancel || (!page && focusedResult))) {
      (page ? grid : query ? draft : get("retry")).focus();
    }
    state = next;
  }

  function run(explain = false) {
    if (state.busy || !workspace() || (explain && (table !== null || !canExplain()))) return;
    if (table === null && (!draft.value.trim() || queryProblem(draft.value))) return;
    changed = false;
    reader.run(table === null ? { operation: explain ? "explain" : "query", sql: draft.value } : { operation: "browse", table });
  }

  draft.addEventListener("input", () => {
    changed = true;
    reader.refresh();
  });
  draft.addEventListener("keydown", event => {
    if (event.key !== "Enter" || !(event.metaKey || event.ctrlKey) || event.isComposing) return;
    event.preventDefault();
    if (!event.repeat) run();
  });
  get("run").addEventListener("click", () => run());
  get("explain").addEventListener("click", () => run(true));
  get("retry").addEventListener("click", () => run());
  cancel.addEventListener("click", () => reader.stop());
  get("previous").addEventListener("click", () => reader.turn(-1));
  get("next").addEventListener("click", () => reader.turn(1));
  get("export").addEventListener("click", () => { if (canExport()) reader.exportCsv(); });

  return {
    open(object, saved) {
      get("data").scrollTop = 0;
      table = object?.name ?? null;
      get("editor").hidden = Boolean(object);
      const quoted = name => `"${name.replaceAll('"', '""')}"`;
      get("data-title").textContent = object ? `${quoted(saved.namespace)}.${quoted(table)}` : `Query · ${saved.namespace}`;
      render({});
      if (object) {
        get("data-title").focus();
        run();
      } else draft.focus();
    },
    pause() {
      reader.clear("Results cleared. Run again to reload.");
    },
    resume(reason) {
      unavailable = reason;
      reader.refresh();
    },
    close(discardDraft = false) {
      if (discardDraft) draft.value = "";
      unavailable = "";
      table = null;
      get("data-title").textContent = "";
      reader.clear();
    },
    get hasDraft() { return draft.value.length > 0; },
  };
}
