import { queryJson, receiptState, stopText } from "./query-control.js";
import { requestJson } from "./http.js";

// One outstanding status read per execution. Check short runs promptly, then
// back off. Keep a slow background check so finished previews still release
// their snapshots, and wake a pending check when the document returns.
export function scheduleExecutionPoll(attempt, callback) {
  const doc = globalThis.document;
  let timer;
  function cancel() {
    clearTimeout(timer);
    doc?.removeEventListener?.("visibilitychange", visibility);
  }
  function check() {
    cancel();
    return callback();
  }
  function visibility() {
    clearTimeout(timer);
    timer = setTimeout(check, doc.hidden ? 2000 : 0);
  }
  timer = setTimeout(check, doc?.hidden ? 2000 : Math.min(50 * 2 ** attempt, 700));
  doc?.addEventListener?.("visibilitychange", visibility);
  return cancel;
}

function waitForPoll(attempt, signal) {
  signal.throwIfAborted();
  return new Promise((resolve, reject) => {
    const cancel = scheduleExecutionPoll(attempt, () => {
      signal.removeEventListener("abort", abort);
      resolve();
    });
    function abort() {
      cancel();
      reject(signal.reason);
    }
    signal.addEventListener("abort", abort, { once: true });
  });
}

/** Read a bounded, transient preview and release its retained database snapshot. */
export async function readExecution(response, { maximumRows = 100, timeoutMs = 900000, signal, onActivity } = {}) {
  let execution = response.execution;
  const base = response.executionUrl || `/api/v1/common/query-executions/${execution.id}`;
  const started = Date.now(), controller = new AbortController();
  let timedOut = false, cancellation, cancellationFailed = false, monitoring = false, activity = null, finished = false;
  const cancel = () => {
    controller.abort();
    cancellation ||= requestJson(base, { method: "DELETE" }).catch(() => { cancellationFailed = true; });
  };
  signal?.addEventListener("abort", cancel, { once: true });
  const timeout = setTimeout(() => { timedOut = true; cancel(); }, timeoutMs);
  const notify = () => {
    if (finished || controller.signal.aborted || globalThis.document?.hidden) return;
    const phase = execution.status === "succeeded" ? "fetching" : execution.status;
    onActivity({ phase, ...activity, elapsedMs: Date.now() - started });
  };
  const monitor = async () => {
    if (monitoring || controller.signal.aborted || globalThis.document?.hidden) return;
    monitoring = true;
    try { activity = await requestJson(`${base}/activity`, { signal: controller.signal }); }
    catch { activity = { ...activity, monitorUnavailable: true }; }
    finally { monitoring = false; notify(); }
  };
  // Parameter/value reads have no activity UI. For previews, sample only
  // operations that last long enough for live diagnostics to be useful.
  const ticker = onActivity && setInterval(notify, 100);
  const poller = onActivity && setInterval(monitor, 1000);
  let result, output;
  try {
    if (signal?.aborted) cancel();
    controller.signal.throwIfAborted();
    let attempt = 0;
    while (["reserved", "running"].includes(execution.status)) {
      await waitForPoll(attempt++, controller.signal);
      execution = await requestJson(base, { timeoutMs, signal: controller.signal });
    }
    if (execution.status !== "succeeded") throw new Error(execution.errorMessage || `Query ${execution.status}`);
    result = execution.results[0];
    if (!result) throw new Error("No result was returned.");
    const url = `${base}/results/${result.id}`;
    let page = await queryJson(url, { timeoutMs, signal: controller.signal });
    const { columns, version } = page;
    const rows = page.rows.slice(0, maximumRows);
    let truncated = page.truncated || page.rows.length > maximumRows;
    while (page.nextCursor && page.rows.length && rows.length < maximumRows) {
      page = await queryJson(`${url}?cursor=${encodeURIComponent(page.nextCursor)}`, { timeoutMs, signal: controller.signal });
      if (version !== page.version || columns.length !== page.columns.length
          || columns.some((column, i) => column.name !== page.columns[i].name)) {
        truncated = true;
        break;
      }
      truncated ||= page.truncated || rows.length + page.rows.length > maximumRows;
      rows.push(...page.rows.slice(0, maximumRows - rows.length));
    }
    controller.signal.throwIfAborted();
    output = { columns, rows, version, plan: response.plan, elapsedMs: Date.now() - started,
      truncated: Boolean(truncated || page.nextCursor || (result.rowCount != null && result.rowCount > rows.length)) };
    return output;
  } catch (error) {
    cancel();
    const receipt = await cancellation;
    if (cancellationFailed) throw new Error("The query request stopped, but server cancellation could not be confirmed. Check live queries before running it again.");
    if (timedOut) throw new Error(`Preview exceeded ${(timeoutMs / 60000).toFixed(1)} minutes; cancellation requested. Narrow the query.`);
    if (signal?.aborted) {
      const message = error.stopped ? error.message : stopText(receiptState(receipt));
      throw Object.assign(new Error(message), { stopped: true });
    }
    throw error;
  } finally {
    finished = true;
    clearTimeout(timeout); clearInterval(ticker); clearInterval(poller);
    signal?.removeEventListener("abort", cancel);
    controller.abort();
    const cancelled = await cancellation;
    // A successful receipt can still own a lazy cursor; closing the result
    // releases the connection even when only the first preview page was read.
    // Cancellation can race receipt publication. Release either set once.
    const retained = [...(execution.results || []), ...(cancelled?.results || [])];
    for (const id of new Set(retained.map(item => item.id))) {
      try { await requestJson(`${base}/results/${id}`, { method: "DELETE" }); }
      catch { if (output) output.cleanupWarning = "Preview loaded, but releasing its database snapshot could not be confirmed."; }
    }
  }
}
