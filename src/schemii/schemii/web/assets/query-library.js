import { confirmAction } from "#common/confirmation.js";
import { ApiError } from "#common/http.js";
import { element, replace } from "#common/dom.js";
import { createLatestRequestController } from "./request-coordinator.js";
import { createIconButton } from "#common/ui.js";

function historyLabel(source) {
  const first = source.split(/\r?\n/).map(line => line.trim()).find(Boolean) || "SQL query";
  return first.replace(/^--\s*/, "").slice(0, 80);
}

function historyItem(historyRecord) {
  const source = historyRecord.sql || "";
  const ranAt = new Date(historyRecord.ranAt);
  return {
    source,
    label: historyLabel(source),
    detail: Number.isNaN(ranAt.valueOf()) ? "Previously run" : ranAt.toLocaleString(),
  };
}

export function createQueryLibrary({
  queryDrawer, queryDrawerToggle, queryDrawerClose, savedQueries, queryHistory, historyCount,
  saveQueryButton, saveDialog, saveForm, saveName,
}, { api, draft, drafts, workspace, available, getGeneration, locked, showToast, onError, signal }) {
  const { activeQuery, openStoredQuery, hydrateStarterQueries } = drafts;
  let workspaceId = null;
  const reads = createLatestRequestController();
  let savedQueryItems = [];
  let historyItems = [];
  let libraryLoading = false;
  let libraryError = null;
  let libraryBusy = false;
  let saveReview = null;
  const libraryFilter = queryDrawer?.querySelector("#sql-library-filter");
  libraryFilter?.addEventListener("input", renderQueryDrawer, { signal });

  function syncWorkspace(nextId) {
    reads.cancel();
    toggleQueryDrawer(false);
    workspaceId = nextId;
    historyItems = [];
    savedQueryItems = [];
    libraryLoading = false;
    libraryError = null;
    if (nextId) void refreshLibrary();
  }

  async function refreshLibrary() {
    const id = workspace()?.id;
    if (!id || !available()) return;
    const generation = getGeneration(), read = reads.begin();
    const current = () => read.isCurrent() && workspace()?.id === id && getGeneration() === generation;
    libraryLoading = true;
    libraryError = null;
    renderQueryDrawer();
    try {
      const [saved, history] = await Promise.all([
        api.listConsoleSavedQueries(id, { signal: read.signal }),
        api.listConsoleHistory(id, { limit: 10, signal: read.signal }),
      ]);
      if (!current()) return;
      savedQueryItems = saved;
      historyItems = history.map(historyItem);
      hydrateStarterQueries(savedQueryItems);
    } catch (error) {
      if (!current()) return;
      libraryError = error;
      onError(error);
    } finally {
      read.finish();
      if (current()) {
        libraryLoading = false;
        renderQueryDrawer();
      }
    }
  }

  function renderQueryDrawer() {
    if (!savedQueries || !queryHistory || queryDrawer?.hidden) return;
    const savedFragment = document.createDocumentFragment();
    if (libraryLoading && !savedQueryItems.length) savedFragment.append(element("p", { text: "Loading saved queries…" }));
    else if (libraryError && !savedQueryItems.length) savedFragment.append(element("p", { text: "Saved queries are temporarily unavailable." }));
    else if (!savedQueryItems.length) savedFragment.append(element("p", { text: "No saved queries yet." }));
    const term = libraryFilter.value.trim().toLocaleLowerCase();
    const matches = value => value.toLocaleLowerCase().includes(term);
    const saved = savedQueryItems.filter(item => matches(item.name) || matches(item.sql));
    const history = historyItems.filter(item => matches(item.source));
    if (savedQueryItems.length && !saved.length) savedFragment.append(element("p", { text: "No matching saved queries." }));
    for (const item of saved) {
      const row = element("div", { className: "sql-query-library-row" });
      const open = element("button", { type: "button" }, [element("strong", { text: item.name }), element("span", { text: historyLabel(item.sql) })]);
      open.addEventListener("click", () => openStoredQuery(item));
      const removeButton = createIconButton({
        icon: "delete",
        label: `Delete saved query ${item.name}`,
        tooltip: "Delete saved query",
        placement: "left",
        className: "compact danger sql-library-action",
      });
      removeButton.disabled = libraryLoading;
      removeButton.addEventListener("click", () => void removeSavedQuery(item));
      row.append(open, removeButton);
      savedFragment.append(row);
    }
    replace(savedQueries, savedFragment);

    const historyFragment = document.createDocumentFragment();
    if (libraryLoading && !historyItems.length) historyFragment.append(element("p", { text: "Loading recent history…" }));
    else if (libraryError && !historyItems.length) historyFragment.append(element("p", { text: "Recent history is temporarily unavailable." }));
    else if (!historyItems.length) historyFragment.append(element("p", { text: "Run a query to build server history." }));
    if (historyItems.length && !history.length) historyFragment.append(element("p", { text: "No matching history." }));
    for (const item of history) {
      const button = element("button", { type: "button", className: "sql-history-item" }, [
        element("strong", { text: item.label }),
        element("span", { text: item.detail }),
      ]);
      button.addEventListener("click", () => openStoredQuery({ name: item.label, sql: item.source }));
      historyFragment.append(button);
    }
    replace(queryHistory, historyFragment);
    if (historyCount) historyCount.textContent = `${history.length} ${history.length === 1 ? "entry" : "entries"}`;
  }

  async function removeSavedQuery(item) {
    if (!workspaceId || libraryBusy || libraryLoading) return;
    const reviewedWorkspace = workspaceId, reviewedGeneration = getGeneration();
    const current = () => workspace()?.id === reviewedWorkspace && getGeneration() === reviewedGeneration;
    let stale = false;
    libraryBusy = true;
    try {
      const deleted = await confirmAction({
        signal,
        title: "Delete saved query?",
        message: `Delete “${item.name}” from Saved queries?`,
        details: "This cannot be undone. Open tabs and recent history will stay unchanged.",
        confirmLabel: "Delete query",
        onConfirm: async () => {
          if (!current() || !savedQueryItems.some(saved => saved.id === item.id && saved.revision === item.revision)) {
            throw new Error("The workspace or saved query changed. Review it again before deleting.");
          }
          try {
            await api.deleteConsoleSavedQuery(reviewedWorkspace, item.id, item.revision);
          } catch (error) {
            stale = error instanceof ApiError && [404, 409].includes(error.status);
            throw error;
          }
          if (!current()) return;
          // Remove the trigger while the modal still owns focus and hover.
          savedQueryItems = savedQueryItems.filter(saved => saved.id !== item.id);
          renderQueryDrawer();
        },
      });
      if (!current()) return;
      if (deleted) showToast(`Deleted saved query ${item.name}.`);
      if (deleted || stale) queryDrawerClose.focus();
      if (stale) await refreshLibrary();
    } finally {
      libraryBusy = false;
    }
  }

  function toggleQueryDrawer(force = null) {
    if (!queryDrawer) return;
    const open = force === null ? queryDrawer.hidden : Boolean(force);
    queryDrawer.hidden = !open;
    queryDrawerToggle?.setAttribute("aria-expanded", String(open));
    if (open) {
      libraryFilter.value = "";
      void refreshLibrary();
      queryDrawerClose.focus();
    }
  }

  function currentSaveReview(review) {
    return review && review === saveReview && saveDialog.open
      && review.workspaceId === workspace()?.id && review.generation === getGeneration()
      && review.query === activeQuery() && review.sql === draft.value;
  }

  function dismissSaveReview() {
    saveReview = null;
    if (saveDialog?.open) saveDialog.close();
  }

  const saveNameError = saveForm?.querySelector("#sql-save-name-error");
  function clearNameError() {
    saveName.removeAttribute("aria-invalid");
    saveNameError.textContent = "";
  }
  saveName?.addEventListener("input", clearNameError, { signal });

  function openSaveDialog() {
    const query = activeQuery();
    if (!saveDialog || !available() || !query || !draft.value.trim() || locked()) return;
    const review = { workspaceId, generation: getGeneration(), query, sql: draft.value, saving: false };
    saveReview = review;
    clearNameError();
    saveName.value = query.name;
    saveDialog.showModal();
    requestAnimationFrame(() => {
      if (!currentSaveReview(review)) return;
      saveName.focus();
      saveName.select();
    });
  }

  async function saveCurrentQuery(event) {
    event?.preventDefault();
    const review = saveReview;
    if (!currentSaveReview(review)) return dismissSaveReview();
    const name = saveName?.value.trim();
    if (libraryBusy || review.saving) return;
    if (!name) {
      saveName.setAttribute("aria-invalid", "true");
      saveNameError.textContent = "Enter a name for this query.";
      saveName.focus();
      return;
    }
    review.saving = true;
    try {
      const saved = await api.createConsoleSavedQuery(review.workspaceId, {
        name: name.slice(0, 80),
        sql: review.sql.trim(),
      });
      if (!currentSaveReview(review)) return;
      savedQueryItems = [saved, ...savedQueryItems.filter(item => item.id !== saved.id)];
      dismissSaveReview();
      toggleQueryDrawer(true);
      showToast("Query saved in Schemii metadata.");
    } catch (error) {
      if (currentSaveReview(review)) onError(error);
    } finally {
      review.saving = false;
    }
  }

  queryDrawerToggle?.addEventListener("click", () => toggleQueryDrawer(), { signal });
  function dismissDrawer() {
    toggleQueryDrawer(false);
    queryDrawerToggle.focus();
  }
  queryDrawerClose?.addEventListener("click", dismissDrawer, { signal });
  queryDrawer?.addEventListener("keydown", event => {
    if (event.key === "Escape") { event.preventDefault(); dismissDrawer(); }
  }, { signal });
  saveQueryButton?.addEventListener("click", openSaveDialog, { signal });
  saveDialog?.addEventListener("close", () => { if (!saveDialog.open) saveReview = null; }, { signal });
  saveForm?.addEventListener("submit", event => void saveCurrentQuery(event), { signal });

  signal.addEventListener("abort", () => {
    reads.cancel();
    dismissSaveReview();
    toggleQueryDrawer(false);
    savedQueries?.replaceChildren();
    queryHistory?.replaceChildren();
  }, { once: true });

  return {
    syncWorkspace,
    close: () => toggleQueryDrawer(false),
    refreshIfOpen() { if (queryDrawer && !queryDrawer.hidden) void refreshLibrary(); },
    get reviewing() { return Boolean(saveDialog?.open); },
    update(hasText) {
      if (saveReview && !currentSaveReview(saveReview)) dismissSaveReview();
      const disabled = locked() || !available();
      if (queryDrawerToggle) queryDrawerToggle.disabled = disabled;
      if (saveQueryButton) saveQueryButton.disabled = disabled || !hasText;
    },
    invalidateSave() { if (saveReview) dismissSaveReview(); },
  };
}
