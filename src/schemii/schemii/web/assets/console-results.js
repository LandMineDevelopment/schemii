import { createQueryPlanView } from "#common/query-plan.js";
import { element, replace } from "#common/dom.js";
import { createWindowedDataGrid } from "#common/data-grid.js";
import { createIconButton } from "#common/ui.js";
import { cursorUnavailable } from "./console-paging.js";

export function statePanel(mark, title, message, { error = false } = {}) {
  return element("div", { className: `sql-results-state${error ? " error" : ""}` }, [
    mark ? element("span", { text: mark }) : null, element("strong", { text: title }), element("p", { text: message }),
  ]);
}

function resultUnavailable(error) {
  return cursorUnavailable(error) || [404, 410].includes(error.status) || error.code === "console_execution_not_found";
}

function progressText({ page, summary, loadingMore }) {
  if (loadingMore) return "Loading more rows…";
  const count = page.rows.length;
  if (page.nextCursor) return summary.rowCount == null ? `${count} rows loaded · scroll for more` : `${count} of ${summary.rowCount} rows loaded · scroll for more`;
  if (page.truncated) return page.rawPreview
    ? `${count} rows displayed · use COPY TO STDOUT to download the full result`
    : `${count} rows loaded · result reached the server retention limit`;
  if (count === 1) return "1 row loaded";
  return summary.rowCount == null ? `${count} rows loaded · end of result` : `${count} of ${summary.rowCount} rows loaded`;
}

/** The grid is replaced only when its visible result or first page changes. */
export function createResultView({ results, onPaneRequest, retry, exportResult, onCompare, managedAvailable }) {
  let visible = null;
  // Only the current and most recently visited grids. Never retain a card
  // after its result is released, even if the query itself stays open.
  const cards = new Map();
  let restore;
  function draw() {
    const grid = cards.get(visible)?.grid;
    if (!grid || !results.clientHeight) return;
    grid.draw(restore?.top ?? results.scrollTop, results.clientHeight);
    // The browser clamps scroll offsets to the rendered extent. Build the
    // saved window first, even if this tab was evicted or the pane was hidden.
    if (restore) {
      results.scrollTop = restore.top;
      results.scrollLeft = restore.left;
      restore = null;
    }
  }
  let observer;
  if (results) {
    results.addEventListener("scroll", draw, { passive: true });
    observer = new ResizeObserver(draw);
    observer.observe(results);
  }

  function show(content, tab = null) {
    if (visible && results.clientHeight) visible.scroll = { top: results.scrollTop, left: results.scrollLeft };
    visible = tab;
    replace(results, content);
    const scroll = tab?.scroll ?? { top: 0, left: 0 };
    if (cards.get(tab)?.grid) {
      restore = scroll;
      draw();
    } else {
      results.scrollTop = scroll.top;
      results.scrollLeft = scroll.left;
    }
  }

  function recovery(container, error, tab, more) {
    const expired = resultUnavailable(error);
    if (expired && !onPaneRequest) return;
    const button = element("button", { type: "button", className: "ui-button compact",
      text: expired ? "Open editor" : more ? "Retry page" : "Retry result page" });
    button.addEventListener("click", () => {
      if (expired) onPaneRequest("editor");
      else if (visible === tab && error === (more ? tab.pagingError : tab.pageError)) {
        if (document.activeElement === button) results.focus({ preventScroll: true });
        retry(tab, more);
      }
    });
    container.append(button);
  }

  function canDownload(tab) {
    return Boolean(tab?.page && !tab.resultSet.cancellation && (tab.rawSessionId ||
      (tab.executionId && tab.summary.id && !tab.loadingMore && managedAvailable())));
  }

  function updateDownload() {
    const card = cards.get(visible);
    if (card?.download) card.download.disabled = !canDownload(visible);
  }

  function updateProgress(tab) {
    if (visible !== tab) return;
    const cached = cards.get(tab);
    if (!cached) return;
    const { progress } = cached;
    updateDownload();
    if (tab.resultSet.cancellation) {
      const count = tab.page.rows.length;
      const reason = tab.resultSet.cancellation.code === "console_result_released" ? "Stop released the remaining rows" : "Cancelled";
      progress.textContent = `${count} row${count === 1 ? "" : "s"} loaded · ${reason}. Run again to export.`;
    } else if (tab.pagingError) {
      const message = resultUnavailable(tab.pagingError)
        ? "Page expired or unavailable. Run the query again." : "Could not load more rows.";
      replace(progress, element("small", { text: `${tab.page.rows.length} rows loaded. ${message} ` }));
      recovery(progress, tab.pagingError, tab, true);
    } else progress.textContent = progressText(tab);
  }

  function render(tab, comparison) {
    if (tab.kind === "error") {
      show(statePanel(tab.mark, tab.title, tab.message, { error: !tab.cancelled }), tab);
      return;
    }
    if (tab.plan) {
      const comparing = visible === tab && results.contains(document.activeElement) && document.activeElement.dataset.uiIcon === "pin";
      const plan = createQueryPlanView(tab.plan, { comparison, onCompare });
      show(plan, tab);
      if (comparing && comparison === tab.plan) plan.querySelector(".query-plan-toolbar [aria-pressed]")?.focus();
      return;
    }
    const cached = cards.get(tab);
    if (cached) {
      cards.delete(tab);
      cards.set(tab, cached);
      show(cached.card, tab);
      updateProgress(tab);
      return;
    }
    const { summary, page, pageError } = tab;
    const card = element("article", { className: "sql-result-card", attrs: { "aria-label": `Statement ${summary.statementIndex + 1} · ${summary.command}` } });
    if (tab.resultSet.cancellation && !page) {
      const released = tab.resultSet.cancellation.code === "console_result_released";
      card.append(statePanel(null, released ? "Stop released the results" : "Query cancelled",
        released ? "The query finished before you stopped it. Run it again to see the rows." : "Run again to load results."));
    } else if (pageError) {
      const message = resultUnavailable(pageError) ? "This result is unavailable. Run the query again." : pageError.message;
      const failure = statePanel("FETCH ERROR", "Could not fetch result page", message, { error: true });
      recovery(failure, pageError, tab, false);
      card.append(failure);
    } else if (!page) {
      card.append(statePanel("FETCHING", "Loading result", "Reading the first page from PostgreSQL."));
    } else {
      let grid;
      if (page.rows.length) {
        grid = createWindowedDataGrid({ columns: page.columns, rows: page.rows, className: "sql-result-viewport" });
        card.append(grid.viewport);
      } else if (page.columns.length) {
        card.append(statePanel(summary.command, "No rows returned", "The result contains no records."));
      } else {
        card.append(statePanel("COMPLETED", summary.command, "PostgreSQL returned no result set."));
      }
      // PostgreSQL can return a row for each match without projecting any columns.
      if (grid || page.columns.length) {
        const download = page.columns.length ? createIconButton({
          icon: "download",
          label: tab.rawSessionId ? "Export displayed rows as CSV" : "Export complete result as CSV",
          tooltip: tab.rawSessionId ? "Export displayed rows · use COPY for a full download" : "Export CSV", className: "compact",
        }) : null;
        download?.addEventListener("click", () => exportResult(tab));
        const progress = element("div", { attrs: { "data-result-progress": "", role: "status" } });
        const footer = element("footer", {}, [progress]);
        if (download) footer.append(download);
        card.append(footer);
        cards.set(tab, { card, grid, progress, download });
        if (cards.size > 2) cards.delete(cards.keys().next().value);
      }
    }
    show(card, tab);
    updateProgress(tab);
  }
  function destroy() {
    observer?.disconnect();
    results?.removeEventListener("scroll", draw);
    results?.replaceChildren();
    cards.clear();
    visible = null;
  }
  return { render, show, canDownload, updateDownload, updateProgress, draw, forget: tab => cards.delete(tab), destroy };
}
