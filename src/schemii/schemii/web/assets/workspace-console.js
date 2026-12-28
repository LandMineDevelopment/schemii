import { createSqlConsole } from "./sql-console.js";
import { readWorkspaceNavigation } from "./workspace-navigation.js";
import { byId } from "./workspace-elements.js";

export function mountWorkspaceConsole({
  api, signal, getWorkspace, linkedSqlDraft, changeCues,
  askConfirmation, showToast, errorToast, refreshCatalog, connectionById,
}) {
  const draft = byId("sql-draft");
  const panes = byId("sql-panes");
  const showEditor = byId("show-sql-editor");
  const showResults = byId("show-sql-results");
  const results = byId("sql-results");
  const target = byId("sql-target");
  const connection = byId("sql-target-connection");
  const database = byId("sql-target-database");
  const namespace = byId("sql-target-namespace");
  let frame = null;

  const sqlConsole = createSqlConsole({
    api,
    draft,
    runButton: byId("run-sql-button"),
    runAllButton: byId("run-all-sql-button"),
    cancelButton: byId("cancel-sql-button"),
    writeModeToggleButton: byId("write-mode-tool"),
    editorStatus: byId("sql-editor-status"),
    results,
    resultsSummary: byId("sql-results-summary"),
    editorSummary: byId("sql-editor-summary"),
    modeRoot: byId("sql-workspace"),
    transactionBar: byId("sql-transaction-bar"),
    transactionStatus: byId("sql-transaction-status"),
    commitButton: byId("commit-sql-button"),
    rollbackButton: byId("rollback-sql-button"),
    confirm: askConfirmation,
    getWorkspace,
    showToast,
    onError: errorToast,
    onCommit: refreshCatalog,
    onRunStart: () => setSqlPane("results"),
    onPaneRequest: setSqlPane,
    queryTabs: byId("sql-query-tabs"),
    resultTabs: byId("sql-result-tabs"),
    queryDrawer: byId("sql-query-drawer"),
    queryDrawerToggle: byId("saved-queries-tool"),
    queryDrawerClose: byId("close-sql-query-drawer"),
    savedQueries: byId("sql-saved-queries"),
    queryHistory: byId("sql-query-history"),
    historyCount: byId("sql-history-count"),
    saveQueryButton: byId("save-query-tool"),
    saveDialog: byId("sql-save-dialog"),
    saveForm: byId("sql-save-form"),
    saveName: byId("sql-save-name"),
    initialDraft: linkedSqlDraft,
    getRequestedWorkspaceId: () => readWorkspaceNavigation(window.location.href).workspaceId,
  });
  // Console setup adds activity, notices and preferences beside the results.
  const compactSqlPanes = window.matchMedia("(max-height: 680px)");
  compactSqlPanes.addEventListener("change", () => {
    // A resize must not hide the focused editor or reset its native selection.
    const editing = draft.closest(".sql-editor-panel").contains(document.activeElement);
    const pane = compactSqlPanes.matches && editing ? "editor" : panes.dataset.activePane;
    setSqlPane(pane, { focusEditor: false });
  }, { signal });
  setSqlPane(panes.dataset.activePane, { focusEditor: false });

  function setSqlPane(pane, { focusEditor = true } = {}) {
    const activePane = pane === "results" ? "results" : "editor";
    panes.dataset.activePane = activePane;
    const editorVisible = activePane === "editor" || !compactSqlPanes.matches;
    showEditor.setAttribute("aria-expanded", String(editorVisible));
    showResults.setAttribute("aria-expanded", String(activePane === "results"));
    for (const child of results.parentElement.children) {
      if (!child.contains(showResults)) child.inert = activePane !== "results";
    }
    if (frame !== null) cancelAnimationFrame(frame);
    frame = null;
    if (focusEditor && activePane === "editor") {
      frame = requestAnimationFrame(() => {
        frame = null;
        if (!draft.closest("[hidden]")) draft.focus({ preventScroll: true });
      });
    }
  }

  byId("new-sql-draft-button").addEventListener("click", async () => {
    if (!draft.value) return showToast("The SQL draft is already empty.");
    if (await sqlConsole.clearDraft()) {
      changeCues.show([{
        objectId: "sql-draft",
        scope: "sql",
        fields: ["value"],
        tone: "blue",
      }]);
      showToast("Unsaved SQL draft cleared.");
      draft.focus();
    }
  }, { signal });
  byId("new-query-tool").addEventListener("click", sqlConsole.addQuery, { signal });
  byId("copy-sql-button").addEventListener("click", async () => {
    if (!draft.value) return showToast("The SQL draft is empty.");
    try {
      await navigator.clipboard.writeText(draft.value);
      showToast("SQL copied.");
    } catch {
      showToast("Could not copy SQL.");
    }
  }, { signal });
  showEditor.addEventListener("click", () => setSqlPane("editor"), { signal });
  showResults.addEventListener("click", () => setSqlPane("results"), { signal });

  signal.addEventListener("abort", () => {
    if (frame !== null) cancelAnimationFrame(frame);
  }, { once: true });

  function renderSqlTarget() {
    const workspace = getWorkspace();
    sqlConsole.syncWorkspace(workspace);
    target.hidden = !workspace;
    if (!workspace) return;
    if (!workspace.connectionId) {
      connection.textContent = "Local design · no database";
      database.textContent = workspace.name;
      namespace.textContent = "Desired schema";
      return;
    }
    connection.textContent = connectionById(workspace.connectionId)?.name || workspace.connectionId;
    database.textContent = workspace.database;
    namespace.textContent = workspace.namespace;
  }

  return { renderSqlTarget, receiveLinkedDraft: sqlConsole.receiveLinkedDraft, hasOpenTransaction: sqlConsole.hasOpenTransaction };
}
