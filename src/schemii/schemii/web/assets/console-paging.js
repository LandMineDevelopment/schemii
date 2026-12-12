import { appendDataGridPage, installAutoPageLoader } from "#common/data-grid.js";
import { parseQueryPlan } from "#common/query-plan.js";

/** A cursor advances once. Keep the page and recovery error with the originating tab. */
export function createConsolePaging({ api, results, view, activeTab, available, isCurrent, request, onError, display, displayTabInfo }) {
  function hasNext() {
    const tab = activeTab();
    return Boolean(results.clientHeight > 0 && tab?.page?.nextCursor && !tab.pagingError && !tab.loadingMore && available());
  }

  async function first(tab) {
    if (tab.loadingFirst) return;
    tab.loadingFirst = true;
    if (tab.pageError) {
      tab.pageError = null;
      display(tab);
    }
    try {
      const page = tab.rawSessionId
        ? { columns: tab.summary.columns, rows: tab.summary.rows, truncated: tab.summary.truncated, nextCursor: null, rawPreview: true }
        : await request(tab, () => api.getConsoleResultPage(tab.workspaceId, tab.executionId, tab.summary.id));
      if (!isCurrent(tab)) return;
      tab.page = page;
      if (tab.explainRequest) {
        tab.plan = { ...tab.explainRequest, sessionContext: Boolean(tab.rawSessionId), plan: parseQueryPlan(page.rows[0]?.[0]), executionId: tab.executionId, capturedAt: new Date().toISOString() };
        tab.label = tab.explainRequest.analyze ? "Analyzed plan" : "Estimated plan";
        tab.meta = tab.explainRequest.analyze ? "Measured execution plan" : "Estimated execution plan";
      }
    } catch (error) {
      if (!isCurrent(tab)) return;
      tab.pageError = error;
      if (activeTab() === tab) onError(error);
    } finally {
      tab.loadingFirst = false;
    }
    if (isCurrent(tab)) display(tab);
  }

  async function more(tab) {
    const page = tab.page;
    if (!page?.nextCursor || !available() || tab.loadingMore) return;
    tab.pagingError = null;
    tab.loadingMore = true;
    view.updateProgress(tab);
    try {
      const next = await request(tab, () => api.getConsoleResultPage(tab.workspaceId, tab.executionId, tab.summary.id, { cursor: page.nextCursor }));
      if (!isCurrent(tab)) return;
      const visible = activeTab() === tab;
      const viewport = visible ? results.querySelector(".sql-result-viewport") : null;
      const merged = appendDataGridPage(viewport, page, next);
      tab.page = merged.page;
      if (visible && !merged.appended) display(tab);
    } catch (error) {
      if (!isCurrent(tab)) return;
      tab.pagingError = error;
      if (activeTab() === tab) onError(error);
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
  if (globalThis.ResizeObserver) new ResizeObserver(loader.check).observe(results);
  async function retry(tab, next) {
    if (!available() || tab !== activeTab()) return;
    if (!next) return first(tab);
    await more(tab);
    if (isCurrent(tab) && tab === activeTab() && hasNext()) loader.check();
  }
  return { first, check: loader.check, retry };
}
