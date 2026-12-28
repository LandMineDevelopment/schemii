import { installAutoPageLoader } from "#common/data-grid.js";
import { parseQueryPlan } from "#common/query-plan.js";

export function cursorUnavailable(error) {
  return error.code === "query_stopped" || error.code === "console_result_gone" || error.code === "console_result_replay_required";
}

export function pageErrorPhase(error) {
  if (error.code === "postgres_console_cancelled") return "cancelled";
  if (error.code === "console_result_released") return "released";
  return "failed";
}

/** A cursor advances once. Keep the page and recovery error with the originating tab. */
export function createConsolePaging({ api, results, view, activeTab, available, isCurrent, request, onError, display, displayTabInfo }) {
  function hasNext() {
    const tab = activeTab();
    return Boolean(!tab?.plan && tab?.page?.nextCursor && !tab.resultSet.cancellation && !tab.pagingError && !tab.loadingMore && available() && results.clientHeight > 0);
  }

  async function pageFailed(tab, error) {
    // A late Stop can release a completed read. Keep available pages and only
    // attribute a missing cursor to Stop after this execution's acknowledgement.
    if (cursorUnavailable(error) && await tab.info?.stopped) {
      error = { code: "console_result_released", message: "The query finished before Stop released its results." };
    }
    if (pageErrorPhase(error) !== "failed") {
      tab.resultSet.cancellation = error;
      const visible = activeTab();
      if (visible !== tab && visible?.resultSet === tab.resultSet) display(visible);
    } else if (isCurrent(tab) && activeTab() === tab) onError(error);
    return error;
  }

  async function first(tab) {
    if (tab.resultSet.cancellation || tab.loadingFirst || (tab.page && !tab.pageError) || !isCurrent(tab)) return;
    tab.loadingFirst = true;
    if (tab.pageError) {
      tab.pageError = null;
      display(tab);
    }
    try {
      const page = tab.rawSessionId
        ? { columns: tab.summary.columns, rows: tab.summary.rows, truncated: tab.summary.truncated, nextCursor: null, rawPreview: true }
        : await request(tab, (signal, control) => api.getConsoleResultPage(tab.workspaceId, tab.executionId, tab.summary.id, { signal, control }));
      if (!isCurrent(tab)) return;
      tab.page = page;
      if (tab.explainRequest) {
        tab.plan = {
          ...tab.explainRequest, sessionContext: Boolean(tab.rawSessionId), plan: parseQueryPlan(page, "postgresql"),
          executionId: tab.executionId, capturedAt: new Date().toISOString(),
        };
        tab.label = tab.explainRequest.analyze ? "Analyzed plan" : "Estimated plan";
        tab.meta = tab.explainRequest.analyze ? "Measured execution plan" : "Estimated execution plan";
      }
    } catch (error) {
      tab.pageError = await pageFailed(tab, error);
    } finally {
      tab.loadingFirst = false;
    }
    if (isCurrent(tab)) display(tab);
  }

  async function more(tab) {
    const page = tab.page;
    if (!page?.nextCursor || tab.resultSet.cancellation || !available() || tab.loadingMore) return;
    tab.pagingError = null;
    tab.loadingMore = true;
    view.updateProgress(tab);
    try {
      const next = await request(tab, (signal, control) => api.getConsoleResultPage(tab.workspaceId, tab.executionId, tab.summary.id, { cursor: page.nextCursor, signal, control }));
      if (!isCurrent(tab)) return;
      // Console pages belong to exactly one result. Unlike shared relation
      // previews we can grow this buffer without copying all prior rows.
      const wasEmpty = !page.rows.length;
      for (const row of next.rows) page.rows.push(row);
      tab.page = { ...next, columns: next.columns?.length ? next.columns : page.columns, rows: page.rows };
      if (wasEmpty && page.rows.length) {
        view.forget(tab); // Replace the original empty state with a grid.
        if (activeTab() === tab) display(tab);
      } else if (activeTab() === tab) view.draw();
    } catch (error) {
      tab.pagingError = await pageFailed(tab, error);
    } finally {
      tab.loadingMore = false;
      if (isCurrent(tab) && activeTab() === tab) {
        view.updateProgress(tab);
        displayTabInfo(tab);
      }
    }
  }

  const loader = installAutoPageLoader({ container: results, canLoad: hasNext, loadNext: () => more(activeTab()) });
  // Expanding a collapsed result can expose the end without a scroll event.
  const observer = globalThis.ResizeObserver && new ResizeObserver(loader.check);
  observer?.observe(results);
  async function retry(tab, next) {
    if (!available() || tab !== activeTab()) return;
    if (!next) return first(tab);
    await more(tab);
    if (isCurrent(tab) && tab === activeTab() && hasNext()) loader.check();
  }
  function destroy() {
    observer?.disconnect();
    loader.destroy();
  }
  return { first, check: loader.check, retry, destroy };
}
