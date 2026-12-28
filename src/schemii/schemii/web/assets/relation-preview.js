import { appendDataGridPage, installAutoPageLoader } from "#common/data-grid.js";
import { renderRelationRows, renderRowsStatus } from "./relation-browser.js";

// The inspector and full preview share behavior, never an in-flight request.
// A preview can start from the inspector's immutable, already loaded page.
export function createRelationPages({ signal, source, body, status, visible, onChange }) {
  const publish = onChange || render;
  let selection = null;
  let relation = null;
  let page = null;
  let error = null;
  let pending = null;

  function cancel() {
    pending?.abort();
    pending = null;
  }

  function reset(next, initialPage = null) {
    cancel();
    selection = next;
    relation = next?.ref ? next : null;
    page = initialPage;
    error = null;
  }

  function render(preserveGrid = false) {
    const loading = Boolean(pending);
    if (!preserveGrid) renderRelationRows(body, {
      page, loading: loading && !page, error: page ? null : error,
    });
    renderRowsStatus(status, page, { loading, error, onRetry: load });
  }

  async function load() {
    if (!selection || pending || (page && !page.nextCursor)) return;
    pending = new AbortController();
    const { signal } = pending;
    error = null;
    let keepGrid = Boolean(page);
    publish(keepGrid);
    try {
      const target = relation || await source.resolve(selection.name, selection.kind, signal);
      if (signal.aborted) return;
      if (!target) throw new Error(`${selection.name} is not present in the current PostgreSQL target.`);
      const next = await source.page(target, { cursor: page?.nextCursor, signal });
      if (signal.aborted) return;
      relation = target;
      if (page) {
        const grid = body.querySelector(".relation-preview-viewport");
        const merged = appendDataGridPage(grid, page, next);
        page = merged.page;
        keepGrid = merged.appended;
      } else page = next;
    } catch (failure) {
      if (!signal.aborted) error = failure;
    } finally {
      if (!signal.aborted) {
        pending = null;
        publish(keepGrid);
      }
    }
  }

  const paging = installAutoPageLoader({
    container: body,
    canLoad: () => Boolean(visible() && page?.nextCursor && !pending && !error),
    loadNext: load,
  });
  signal?.addEventListener("abort", () => {
    cancel();
    paging.destroy();
  }, { once: true });
  return {
    load, render, reset, cancel,
    refresh() { reset(selection); return load(); },
    get page() { return page; },
    get relation() { return relation; },
    get loading() { return Boolean(pending); },
    get empty() { return !pending && !page && !error; },
  };
}

export function createRelationPreview({ signal, elements, source, openDialog }) {
  const { relationPreviewDialog: dialog, relationPreviewBody: body, relationPreviewStatus: status } = elements;
  const rows = createRelationPages({ signal, source, body, status, visible: () => dialog.open });

  function clear() {
    rows.reset(null);
    body.replaceChildren();
    status.replaceChildren();
  }

  dialog.addEventListener("close", () => {
    if (!dialog.open) clear();
  }, { signal });
  return {
    open(relation, page) {
      if (elements.objectsDialog.open) elements.objectsDialog.close();
      elements.relationPreviewTitle.textContent = `${relation.name} rows`;
      elements.relationPreviewCopy.textContent = "Read-only, bounded live PostgreSQL data. Values can change between pages.";
      rows.reset(relation, page);
      if (page) rows.render();
      else void rows.load();
      openDialog(dialog);
    },
    close() {
      if (dialog.open) dialog.close();
      clear();
    },
  };
}
