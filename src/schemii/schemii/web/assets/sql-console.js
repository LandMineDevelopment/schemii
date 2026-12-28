import { createConsoleDrafts } from "./console-drafts.js";
import { createQueryLibrary } from "./query-library.js";
import { downloadArtifact } from "#common/query-plan.js";
import { browserIdentifier, createTabStrip, selectedTab, tabName, failureTab } from "./console-tabs.js";
import { createResultView, statePanel } from "./console-results.js";
import { createEditorInput, createRunControls } from "./console-editor.js";
import { createConsolePaging } from "./console-paging.js";
import { serializeCsv } from "#common/csv.js";
import { element } from "#common/dom.js";
import { formatDataCell } from "#common/data-grid.js";
import { createIconButton } from "#common/ui.js";
import { copyUploadTab } from "./console-copy.js";
import { createConsoleActivity } from "./console-activity.js";
import { createConsoleRun } from "./console-run.js";
import { createConsoleSession } from "./console-session.js";
export { formatConsoleActivitySummary } from "./console-activity.js";

export function formatConsoleCell(value) {
  return formatDataCell(value);
}

export function rawResultCsv(page) {
  return serializeCsv(page.columns.map(column => column.name), page.rows);
}

export function executionFailure(receipt, tabs = [], info = null) {
  const tab = failureTab(tabs, receipt, info);
  if (tab.cancelled) {
    return { ...tab, mark: null, title: "Query cancelled", message: "Your draft is still in the editor. Review it before running again." };
  }
  const { status, errorCode, errorStatementIndex, errorMessage } = receipt;
  const prefix = Number.isInteger(errorStatementIndex) ? `Statement ${errorStatementIndex + 1}. ` : "";
  const message = prefix + (errorMessage || "The query did not produce a retained result.");
  if (status === "uncertain" || status === "partial_committed") return { ...tab, message };
  if (errorCode === "postgres_connection_capacity_reached" || errorCode === "metadata_capacity_exceeded") {
    return { ...tab, meta: "At capacity", mark: "CAPACITY", title: "Schemii is busy", message };
  }
  return errorMessage ? tab : { ...tab, title: "Query failed", message };
}

export function createSqlConsole({
  api,
  draft,
  runButton,
  runAllButton = null,
  cancelButton,
  writeModeToggleButton = null,
  modeRoot = null,
  transactionBar = null,
  editorStatus,
  editorSummary = null,
  results,
  resultsSummary = null,
  readModeButton = null,
  writeModeButton = null,
  transactionStatus = null,
  commitButton = null,
  rollbackButton = null,
  queryTabs = null,
  resultTabs = null,
  confirm = null,
  getWorkspace,
  showToast,
  onError,
  onRunStart = null,
  onPaneRequest = null,
  initialDraft = null,
  getRequestedWorkspaceId = () => null,
  ...libraryControls
}) {
  const supportsWrite = Boolean(writeModeToggleButton && transactionStatus && commitButton && rollbackButton);
  const lifetime = new AbortController();
  const { signal } = lifetime;
  let workspaceId = null;
  let comparisonPlan = null;
  const runControls = createRunControls(runButton, runAllButton, cancelButton, modeRoot?.querySelector(".sql-run-keys"));
  const { selectedSource, describe } = createEditorInput({
    modeRoot, draft, results, editorSummary, onPaneRequest, updateEditor, run, signal,
  });

  function workspace() {
    const current = getWorkspace();
    return !signal.aborted && current?.id === workspaceId ? current : null;
  }

  function available(current = workspace()) {
    return Boolean(current?.connectionId && current?.database && current?.namespace);
  }

  const activity = createConsoleActivity({ api, results, resultsSummary });
  const runner = createConsoleRun({
    api, workspace, activeQuery: () => drafts.activeQuery(), activity, updateControls,
    showToast, onError, renderStatus, renderFailure, openResults,
    checkPaging() { if (selectedTab(activeQuery())?.page?.nextCursor) paging.check(); },
    refreshLibrary() { library?.refreshIfOpen(); },
  });
  const { locked, getGeneration } = runner;
  const drafts = createConsoleDrafts({
    draft, queryTabs, signal, showToast, getRequestedWorkspaceId, workspace, locked, getGeneration,
    releaseResultTabs, updateControls, reviewing: () => library?.reviewing,
    onSelection({ reveal, open } = {}) {
      if (open) library?.close();
      renderResults();
      updateControls();
      if (reveal) onPaneRequest?.("editor", { focusEditor: false });
    },
  });
  const { activeQuery } = drafts;
  const library = queryTabs && createQueryLibrary(libraryControls, {
    api, draft, drafts, workspace, available, getGeneration, locked, showToast, onError, signal,
  });

  const session = supportsWrite ? createConsoleSession({
    writeModeToggleButton, readModeButton, writeModeButton, transactionBar,
    transactionStatus, commitButton, rollbackButton, modeRoot, draft,
  }, {
    api, target: () => available() ? workspace() : null, runner, selectedSource, signal, confirm,
    updateControls, showToast, onError, runControl: control => run(false, null, control),
    onUpload(receipt) {
      const query = activeQuery();
      const tab = copyUploadTab(query, receipt);
      query.resultTabs.push(tab);
      query.activeResultTabId = tab.id;
      renderResults();
    },
  }) : null;

  const explainButton = createIconButton({ icon: "explain", label: "Explain", tooltip: "Explain query plan", className: "compact" });
  const analyzeButton = createIconButton({ icon: "analyze", label: "Run & Analyze", tooltip: "Run and analyze query plan", className: "compact" });
  const planActions = element("div", { className: "query-plan-actions" }, [explainButton, analyzeButton]);
  if (session) planActions.append(session.button, session.copyButton);
  const actions = [...planActions.children];
  if (api.explainConsoleQuery) {
    const editorActions = draft.closest(".sql-editor-panel")?.querySelector(".sql-pane-actions");
    if (editorActions) editorActions.prepend(...planActions.children);
    else draft.before(planActions);
  }

  function updateEditor(event) {
    const state = describe(event);
    if (!state) return;
    const { selection, hasText, runnable } = state;
    const current = workspace();
    const { busy, active, cancelling } = runner;
    const check = session?.uncertain;
    const runDisabled = busy || active || !available(current) || (!check && !runnable);
    runControls({
      active, busy, cancelling, check, runDisabled, selection,
      allDisabled: check || busy || active || !available(current) || !hasText,
    });
    explainButton.disabled = check || runDisabled;
    analyzeButton.disabled = explainButton.disabled;
    if (session) session.copyButton.disabled = check || !available(current) || active || busy || !session.explicit || !runnable;
    if (modeRoot) {
      modeRoot.querySelector("#new-sql-draft-button").disabled = busy || active || !draft.value;
      document.getElementById("new-query-tool").disabled = busy || active;
    }
    library?.update(hasText);

    if (active) {
      editorStatus.textContent = `${runner.phase} · ${session?.explicit ? (session?.open ? "transaction" : "write session") : "read-only"}`;
    } else if (!workspaceId && queryTabs && hasText && !activeQuery()?.requestedWorkspaceId) {
      editorStatus.textContent = "No workspace selected. Copy this draft to use it in a workspace.";
    } else if (!available(current)) {
      editorStatus.textContent = "A database-backed workspace is required to run SQL.";
    } else if (session?.aborted) {
      editorStatus.textContent = "PostgreSQL aborted this transaction. Run ROLLBACK or recover with ROLLBACK TO SAVEPOINT.";
    } else if (session?.explicit && session?.open) {
      editorStatus.textContent = "Changes are uncommitted. Typed transaction commands and the buttons act on this same session.";
    } else if (drafts.unsaved()) {
      editorStatus.textContent = "Tab changes may be lost. Copy your SQL before reloading.";
    } else {
      editorStatus.textContent = draft.selectionStart !== draft.selectionEnd
        ? "Run uses the selected text" : "Run uses the statement at the cursor";
    }
  }

  function updateControls() {
    if (signal.aborted) return;
    updateEditor();
    draft.readOnly = locked();
    if (queryTabs) queryTabs.inert = locked();
    view.updateDownload();
    session?.render();
  }

  function setResultsSummary(value) {
    if (resultsSummary) resultsSummary.textContent = value;
  }

  const resultStrip = createTabStrip(resultTabs, {
    result: true,
    select(tab) {
      const query = activeQuery();
      if (!query || query.activeResultTabId === tab.id) return;
      query.activeResultTabId = tab.id;
      renderResults();
    },
    close: tab => closeResultTab(activeQuery(), tab),
    rename(tab, value) { tab.label = tabName(activeQuery().resultTabs, value, tab, true); },
  });
  const view = createResultView({
    managedAvailable: () => workspace() && !locked(),
    results, onPaneRequest, exportResult, retry: (tab, next) => paging.retry(tab, next),
    onCompare(record) {
      comparisonPlan = record;
      showToast("Plan kept for comparison with the next plan.");
      renderResults();
    },
  });
  const paging = createConsolePaging({
    api, results, view, onError, request: runner.duringOperation, displayTabInfo: activity.displayTabInfo,
    activeTab: () => selectedTab(activeQuery()),
    available: () => !locked(),
    isCurrent: tab => workspace()?.id === tab.workspaceId && activeQuery()?.resultTabs.includes(tab),
    display(tab) {
      const query = activeQuery();
      if (tab.plan) resultStrip(query.resultTabs, query.activeResultTabId);
      if (selectedTab(query) === tab) displayResult(tab);
    },
  });

  function closeResultTab(query, tab) {
    const index = query.resultTabs.indexOf(tab);
    if (index < 0) return;
    query.resultTabs.splice(index, 1);
    void releaseResultTabs(workspaceId, [tab]);
    if (query.activeResultTabId === tab.id) {
      query.activeResultTabId = query.resultTabs[Math.min(index, query.resultTabs.length - 1)]?.id || null;
      renderResults();
    } else resultStrip(query.resultTabs, query.activeResultTabId);
  }

  function renderIdle() {
    resultStrip([], null);
    activity.displayInfo(null);
    setResultsSummary("Nothing run yet");
    if (!workspace()) {
      view.show(statePanel("SQL", "No workspace open", "Open a database-backed workspace to query PostgreSQL."));
    } else if (!available()) {
      view.show(statePanel("SQL", "No PostgreSQL target", "Local designs do not have a database to query."));
    } else {
      view.show(statePanel("RESULTS", "Ready for a query", "Select text, place the cursor in a statement, or choose Run all."));
    }
  }

  function renderStatus(status, error, retry) {
    if (status === "submitting") {
      setResultsSummary("Submitting");
      return view.show(statePanel("SUBMITTING", "Validating query", "Checking the selected SQL and PostgreSQL target."));
    }
    if (status === "unavailable") {
      setResultsSummary("Status unavailable");
      const panel = statePanel("ERROR", "Execution status unavailable", error.message, { error: true });
      if (retry) {
        const reconnect = element("button", { type: "button", className: "ui-button", text: "Reconnect to execution" });
        reconnect.addEventListener("click", () => { reconnect.disabled = true; retry(); }, { once: true });
        panel.append(reconnect);
      }
      return view.show(panel);
    }
    const running = status === "running";
    setResultsSummary(running ? "Running" : "Queued");
    view.show(statePanel(running ? "RUNNING" : "QUEUED",
      running ? "PostgreSQL is executing the query" : "Waiting for execution",
      "Stop cancels the active statement and keeps your draft."));
  }

  function renderFailure(receipt) {
    const query = activeQuery();
    const tab = executionFailure(receipt, query.resultTabs, activity.info);
    query.resultTabs.push(tab);
    query.activeResultTabId = tab.id;
    renderResults();
  }

  function displayResult(tab) {
    runner.select(tab);
    if (tab.kind === "copy") {
      activity.displayInfo(null);
      setResultsSummary("COPY upload completed");
      return view.show(statePanel("COPY", tab.meta, tab.message), tab);
    }
    const columns = tab.page?.columns?.length;
    const shape = columns ? ` · ${columns} column${columns === 1 ? "" : "s"}` : "";
    setResultsSummary(tab.kind === "error" ? tab.label : `Statement ${tab.summary.statementIndex + 1}${shape}`);
    view.render(tab, comparisonPlan);
    if (tab.page?.nextCursor) paging.check();
  }

  function renderResults() {
    const query = activeQuery();
    const tab = selectedTab(query);
    if (!tab) {
      runner.select(null);
      return renderIdle();
    }
    resultStrip(query.resultTabs, query.activeResultTabId);
    displayResult(tab);
  }

  async function openResults(execution, explainRequest, runGeneration) {
    const query = activeQuery();
    // A cancelled FETCH closes every server cursor from this execution.
    const resultSet = { cancellation: null };
    const newTabs = execution.results.map((source, index) => {
      const summary = { ...source, id: source.id || `${execution.id}_${index}`, statementIndex: source.statementIndex ?? index };
      const command = summary.command.replace(/^SELECT \d+$/, "SELECT");
      return {
        id: browserIdentifier("rtab"),
        label: tabName(query.resultTabs, `Result ${index + 1}`, null, true),
        meta: summary.rowCount == null || !summary.columns?.length
          ? command : `${command} · ${summary.rowCount} ${summary.rowCount === 1 ? "row" : "rows"}`,
        kind: "result", pinned: false, workspaceId, info: activity.info, resultSet,
        executionId: execution.id, rawSessionId: execution.sessionId || null,
        explainRequest, summary, page: null,
      };
    });
    query.resultTabs.push(...newTabs);
    query.activeResultTabId = newTabs[0]?.id || query.activeResultTabId;
    renderResults();
    // PostgreSQL can first evaluate a managed SELECT at FETCH. Visit every
    // live cursor in order, even when a different tab is visible. The view
    // builds a grid only for the selected tab.
    for (const tab of newTabs) {
      await paging.first(tab);
      if (runGeneration !== getGeneration()) return;
      if (activity.running && execution.status === "succeeded" && tab.page && !tab.pageError) {
        activity.finishElapsed("Time to first results");
      }
    }
    if (activity.running && execution.status === "succeeded") {
      activity.finishElapsed(newTabs.some(tab => tab.pageError) ? "Stopped after" : "Finished in");
    }
  }

  function run(all = false, explain = null, control = null) {
    const current = workspace();
    if (!available(current) || locked()) return;
    if (session?.uncertain) return session.reconcile();
    const source = control?.sql ?? selectedSource(all);
    if (!source) return;
    library?.close();
    onRunStart?.();
    const query = activeQuery();
    if (!query || workspace()?.id !== current.id || locked()) return;
    const replacedTabs = query.resultTabs.filter(tab => !tab.pinned);
    query.resultTabs = query.resultTabs.filter(tab => tab.pinned);
    query.activeResultTabId = null;
    resultStrip([], null);
    void releaseResultTabs(current.id, replacedTabs);
    return runner.submit(current, source, explain, session?.explicit ? session : null, control);
  }

  async function releaseResultTabs(previousWorkspaceId, tabs) {
    if (!previousWorkspaceId || !tabs?.length) return;
    for (const tab of tabs) view.forget(tab);
    await Promise.allSettled(tabs.filter(tab => tab.kind === "result" && !tab.rawSessionId).map(tab => (
      api.closeConsoleResult(previousWorkspaceId, tab.executionId, tab.summary.id)
    )));
  }

  function exportResult(tab) {
    const current = workspace();
    if (tab !== selectedTab(activeQuery()) || !view.canDownload(tab)) return;
    if (tab.rawSessionId) {
      downloadArtifact("displayed-result.csv", new Blob([rawResultCsv(tab.page)], { type: "text/csv" }));
      return;
    }
    const link = element("a", { attrs: {
      href: api.consoleResultExportUrl(current.id, tab.executionId, tab.summary.id),
      download: `${tab.label.replace(/[^a-z0-9_-]+/gi, "-") || "result"}.csv`,
    } });
    link.click();
    runner.watchExport(tab);
  }

  function syncWorkspace(current) {
    const nextId = current?.id || null;
    if (signal.aborted || (nextId && nextId !== getWorkspace()?.id)) return;
    if (nextId !== workspaceId) {
      runner.reset(workspaceId);
      session?.retire(workspaceId);
      workspaceId = nextId;
      runner.identify(supportsWrite ? nextId : null);
      comparisonPlan = null;
      drafts.switchWorkspace(nextId);
      library?.syncWorkspace(nextId);
      renderIdle();
      session?.restore(current);
    }
    updateControls();
  }

  function reset(value = "") {
    if (signal.aborted) return;
    runner.reset(workspaceId);
    session?.retire(workspaceId);
    comparisonPlan = null;
    drafts.reset(value);
    renderIdle();
  }

  explainButton.addEventListener("click", () => void run(false, false));
  analyzeButton.addEventListener("click", () => {
    const reviewedQuery = activeQuery(), reviewedSql = selectedSource(), reviewedMode = session?.explicit;
    if (typeof confirm === "function") confirm({
      title: "Run & Analyze", message: session?.explicit
        ? "Execute the selected statement in your current PostgreSQL session to measure its plan? ANALYZE executes writes too, using the session's transaction state."
        : "Execute the full selected read-only statement to measure its PostgreSQL plan? This can take as long as the query itself. The analysis uses a fresh read-only snapshot.",
      label: "Run & Analyze", tone: "primary", callback: () => {
        if (activeQuery() !== reviewedQuery || selectedSource() !== reviewedSql || session?.explicit !== reviewedMode) {
          return showToast("The query or SQL mode changed. Review it before running Analyze.");
        }
        return run(false, true);
      },
    });
    else void run(false, true);
  });
  runButton.addEventListener("click", () => void run(false), { signal });
  runAllButton?.addEventListener("click", () => void run(true), { signal });
  cancelButton.addEventListener("click", runner.cancel, { signal });
  results.tabIndex = 0;
  draft.addEventListener("input", event => {
    library?.invalidateSave();
    drafts.edit();
    updateEditor(event);
  }, { signal });

  function destroy({ preserveSession = false } = {}) {
    if (signal.aborted) return;
    lifetime.abort();
    runner.reset(workspaceId);
    session?.retire(workspaceId, { preserveSession });
    drafts.destroy();
    paging.destroy();
    view.destroy();
    resultStrip([], null);
    activity.destroy();
    for (const action of actions) action.remove();
    planActions.remove();
  }
  globalThis.addEventListener?.("pagehide", event => {
    if (event.persisted) runner.pause();
    else destroy({ preserveSession: true });
  }, { signal });
  globalThis.addEventListener?.("pageshow", runner.resume, { signal });
  drafts.receiveLinkedDraft(initialDraft);
  updateControls();

  return Object.freeze({
    receiveLinkedDraft: drafts.receiveLinkedDraft,
    syncWorkspace,
    clearDraft: drafts.clearDraft,
    setDraft: drafts.setDraft,
    reset,
    addQuery: drafts.addQuery,
    run: () => run(false),
    runAll: () => run(true),
    cancel: runner.cancel,
    hasOpenTransaction: () => Boolean(session?.open || session?.uncertain),
    destroy,
  });
}
