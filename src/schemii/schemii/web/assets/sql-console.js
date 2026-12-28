import { createConsoleDrafts } from "./console-drafts.js";
import { createQueryLibrary } from "./query-library.js";
import { consoleIdForWorkspace, rawSessionId, storeRawSessionId } from "./console-storage.js";
import { scheduleExecutionPoll } from "#common/query-execution.js";
import { downloadArtifact } from "#common/query-plan.js";
import { browserIdentifier, createTabStrip, selectedTab, tabName, failureTab } from "./console-tabs.js";
import { createResultView, statePanel } from "./console-results.js";
import { createResultPreferences } from "./console-preferences.js";
import { consoleProgress, createEditorInput, createRunControls } from "./console-editor.js";
import { createConsolePaging, pageErrorPhase } from "./console-paging.js";
import { serializeCsv } from "#common/csv.js";
import { createElapsedTimer, formatElapsed, timeoutText } from "#common/elapsed-time.js";
import { ApiError } from "#common/http.js";
import { element } from "#common/dom.js";
import { formatDataCell } from "#common/data-grid.js";
import { createIconButton } from "./ui.js";
import { canStartCopy, copyUploadTab, openConsoleCopy, sessionSettled } from "./console-copy.js";
import { openBulkJobs } from "./bulk-jobs.js";
import { createTransactionBar, createTransactionControl } from "./console-transactions.js";

const TERMINAL_EXECUTION_STATUSES = new Set(["succeeded", "failed", "cancelled", "uncertain", "partial_committed"]);

export function formatConsoleCell(value) {
  return formatDataCell(value);
}

export function rawResultCsv(page) {
  return serializeCsv(page.columns.map(column => column.name), page.rows);
}

export function formatConsoleActivitySummary(activity, execution = null, runningElapsedMs = null) {
  const terminal = TERMINAL_EXECUTION_STATUSES.has(execution?.status);
  const phase = terminal || execution?.sessionId ? execution.status : activity.phase ?? execution?.status ?? activity.status;
  const elapsedMs = terminal ? execution.elapsedMs ?? activity.elapsedMs
    : execution?.sessionId ? runningElapsedMs : activity.elapsedMs;
  const duration = Number.isFinite(elapsedMs) && elapsedMs >= 0 ? formatElapsed(elapsedMs) : null;
  return [phase, duration, "Query activity"].filter(Boolean).join(" · ");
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

function transactionOpen(transaction) {
  return Boolean(transaction && ["intrans", "inerror"].includes(transaction.transactionStatus));
}

function sessionOpen(session) { return Boolean(session && session.status !== "closed"); }

function sessionUncertain(session) { return sessionOpen(session) && !sessionSettled(session); }

function executionActive(execution) {
  return Boolean(execution && !TERMINAL_EXECUTION_STATUSES.has(execution.status));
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
  onCommit = null,
  initialDraft = null,
  getRequestedWorkspaceId = () => null,
  ...libraryControls
}) {
  const supportsWrite = Boolean(writeModeToggleButton && transactionStatus && commitButton && rollbackButton);
  const runControls = createRunControls(runButton, runAllButton, cancelButton, modeRoot?.querySelector(".sql-run-keys"));
  const { selectedSource, describe } = createEditorInput({
    modeRoot, draft, results, editorSummary, onPaneRequest, updateEditor, run,
  });
  let consoleIdentifier = consoleIdForWorkspace(null);
  let workspaceId = null;
  let execution = null;
  let transaction = null;
  let generation = 0;
  let cancelPoll = null;
  let busy = false;
  let operationExecutionId = null;
  let cancelling = false;
  let activityMonitor = null;
  let explainRequest = null;
  let comparisonPlan = null;
  let elapsedLabel = "Elapsed";
  let runInfo = null;
  const diagnostics = element("div", { className: "sql-diagnostics" });
  const elapsedDisplay = element("p", { className: "sql-query-elapsed", hidden: true, attrs: { "aria-label": "Query duration" } });
  const elapsedTimer = createElapsedTimer({ onTick: milliseconds => {
    elapsedDisplay.textContent = `${elapsedLabel}: ${formatElapsed(milliseconds)}`;
  } });
  const activityPanel = element("details", { className: "sql-query-activity", hidden: true });
  const activitySummary = element("summary", { text: "Query activity" });
  const activityBody = element("div", { attrs: { role: "status" } });
  activityPanel.append(activitySummary, activityBody);
  const noticesPanel = element("details", { hidden: true, className: "sql-query-notices" });
  const noticesBody = element("pre");
  noticesPanel.append(element("summary", { text: "PostgreSQL notices" }), noticesBody);
  diagnostics.append(activityPanel, noticesPanel);
  if (resultsSummary) resultsSummary.parentElement.after(elapsedDisplay);
  else results.before(elapsedDisplay);
  results.before(diagnostics);

  function setDiagnosticVisible(panel, visible) {
    // On narrow screens an open detail takes the entire diagnostics row.
    if (!visible) panel.open = false;
    panel.hidden = !visible;
  }

  function displayInfo(info, pageError = null) {
    if (!elapsedTimer.running) {
      elapsedDisplay.hidden = !info?.duration;
      elapsedDisplay.textContent = info?.duration || "";
    }
    const phase = pageError ? pageErrorPhase(pageError) : info?.phase;
    setDiagnosticVisible(activityPanel, Boolean(phase));
    activityPanel.dataset.phase = phase || "";
    activitySummary.textContent = ["cancelled", "released"].includes(phase) ? "Query activity"
      : formatConsoleActivitySummary({ phase, elapsedMs: pageError ? null : info?.serverMs });
    activityBody.textContent = pageError?.message || info?.details || "";
    noticesBody.textContent = info?.notices || "";
    setDiagnosticVisible(noticesPanel, Boolean(noticesBody.textContent));
  }

  function stopMonitoring() {
    if (activityMonitor) globalThis.clearTimeout(activityMonitor.timer);
    activityMonitor = null;
  }

  function finishElapsed(label) {
    elapsedLabel = label;
    elapsedTimer.stop();
    runInfo.duration = elapsedDisplay.textContent;
  }

  // The current attempt owns submission, polling and terminal status. Retained
  // tabs reference that receipt, but fetching a page never mutates it.
  function finishActivity(phase, details) {
    stopMonitoring();
    runInfo.phase = phase;
    runInfo.details = details;
    displayInfo(runInfo);
  }

  function displayTabInfo(tab) {
    displayInfo(tab?.info, tab?.pageError ?? tab?.pagingError ?? tab?.resultSet?.cancellation);
  }

  const explainButton = createIconButton({ icon: "explain", label: "Explain", tooltip: "Explain query plan", className: "compact" });
  const analyzeButton = createIconButton({ icon: "analyze", label: "Run & Analyze", tooltip: "Run and analyze query plan", className: "compact" });
  const planActions = element("div", { className: "query-plan-actions" }, [explainButton, analyzeButton]);
  const { button: transactionsButton, refresh: refreshOpenTransactions } = createTransactionControl({
    api, workspace: () => supportsWrite && available() ? workspace() : null,
    sessionId: () => transaction?.id,
    onChange: async () => { await refreshTransaction(workspace(), generation); updateControls(); },
  });
  const bulkJobs = supportsWrite && document.getElementById("bulk-jobs-tool");
  if (bulkJobs) bulkJobs.onclick = () => {
    if (mode !== "explicit" || busy || operationActive() || !available()) return;
    openBulkJobs({ workspace: workspace(), consoleId: consoleIdentifier, initialSql: selectedSource() });
  };
  if (supportsWrite) {
    planActions.append(transactionsButton);
    globalThis.addEventListener("focus", refreshOpenTransactions);
  }
  const transactionControls = createTransactionBar({
    transactionBar, transactionStatus, commitButton, rollbackButton, onChange: updateControls,
    onBegin: () => void executeControl("BEGIN"),
  });
  const copyButton = createIconButton({ icon: "copy-file", label: "COPY file", tooltip: "Upload or download a COPY file", className: "compact" });
  if (supportsWrite) planActions.append(copyButton);
  copyButton.onclick = async () => {
    if (busy || operationActive() || mode !== "explicit") return;
    if (sessionUncertain(transaction)) return reconcileSession();
    const current = workspace(), copyGeneration = generation;
    const sql = selectedSource();
    busy = true; updateControls();
    try {
      const policy = await loadSettings(copyGeneration);
      if (!policy || copyGeneration !== generation) return;
      const session = await ensureTransaction(current, policy, copyGeneration);
      if (!session || copyGeneration !== generation) return;
      if (!canStartCopy(session)) {
        showToast("Check the write session and resolve any aborted transaction before using COPY.");
        return;
      }
      await openConsoleCopy({ workspaceId: current.id, sessionId: session.id, sql, commitMode: transactionControls.selectedCommitMode(),
        onError, onUpload(receipt) {
          if (copyGeneration !== generation || transaction?.id !== session.id) return;
          const query = activeQuery();
          const tab = copyUploadTab(query, receipt);
          query.resultTabs.push(tab);
          query.activeResultTabId = tab.id;
          renderResults();
        }, onStatus(state) {
          if (copyGeneration !== generation || transaction?.id !== state.id) return;
          transaction = { ...transaction, ...state };
          updateModeControls();
        } });
    } catch (error) { if (copyGeneration === generation) onError(error); }
    finally {
      if (copyGeneration === generation) {
        busy = false; updateControls();
        void refreshOpenTransactions();
        (copyButton.disabled ? draft : copyButton).focus();
      }
    }
  };
  if (api.explainConsoleQuery) {
    const editorActions = draft.closest(".sql-editor-panel")?.querySelector(".sql-pane-actions");
    if (editorActions) editorActions.prepend(...planActions.children);
    else draft.before(planActions);
  }

  function operationActive() { return executionActive(execution) || Boolean(operationExecutionId); }

  function finishExportMonitoring() {
    stopMonitoring();
    operationExecutionId = null;
    updateControls();
    displayTabInfo(selectedTab(activeQuery()));
  }

  function ownsActivity(watch) {
    return activityMonitor === watch && watch.generation === generation && watch.query === activeQuery();
  }

  function showsActivity(watch, tab) {
    return !watch?.exportWatch || tab?.executionId === watch.executionId;
  }

  async function monitor(watch) {
    if (!api.getConsoleActivity || !ownsActivity(watch)) return;
    const { executionId, exportWatch } = watch;
    try {
      if (document.hidden) return;
      const activity = execution?.sessionId && execution.id === executionId
        ? await api.getRawActivity(workspaceId, execution.sessionId)
        : await api.getConsoleActivity(executionId);
      if (!ownsActivity(watch)) return;
      if (exportWatch) {
        if (activity.executionId != null && activity.executionId !== executionId) return finishExportMonitoring();
        if (activity.phase !== "exporting") {
          if (exportWatch.started || Date.now() > exportWatch.deadline) return finishExportMonitoring();
          // A quick download can finish between samples. Keep the result's
          // own receipt until the server confirms an active export.
          return displayTabInfo(exportWatch.tab);
        }
        exportWatch.started = true;
        operationExecutionId = activity.cancellable ? executionId : null;
        updateControls();
        if (!showsActivity(watch, selectedTab(watch.query))) return;
      }
      const currentExecution = !exportWatch && execution?.id === executionId && !operationExecutionId ? execution : null;
      activityPanel.dataset.phase = currentExecution?.sessionId ? currentExecution.status : activity.phase;
      if (!exportWatch && !operationActive()) {
        displayTabInfo(selectedTab(activeQuery()));
        return;
      }
      activitySummary.textContent = formatConsoleActivitySummary(activity, currentExecution, elapsedTimer.value());
      const parts = [
        activity.statementIndex == null ? null : `Statement ${activity.statementIndex + 1}`,
        ...consoleProgress(activity, currentExecution),
        activity.transactionStatus ? `Transaction: ${activity.transactionStatus}` : null,
        activity.databaseState,
        activity.waitEvent ? `Waiting: ${activity.waitEventType || "database"} / ${activity.waitEvent}` : null,
        activity.blockerPids?.length ? `Blocked by PID: ${activity.blockerPids.join(", ")}` : null,
        timeoutText("Statement", activity.statementTimeoutMs, activity.configuredStatementTimeoutMs),
        timeoutText("Lock", activity.lockTimeoutMs, activity.configuredLockTimeoutMs),
        activity.monitoringMessage,
      ].filter(Boolean);
      activityBody.textContent = parts.join(" · ");
    } catch (error) {
      if (!ownsActivity(watch)) return;
      if (exportWatch && Date.now() > exportWatch.deadline) return finishExportMonitoring();
      if (!showsActivity(watch, selectedTab(watch.query))) return;
      activityBody.textContent = `Live monitoring unavailable: ${error.message}. Query execution is independent of monitoring.`;
    } finally {
      if (ownsActivity(watch) && (operationActive() || exportWatch)) {
        watch.timer = globalThis.setTimeout(() => monitor(watch), 750);
      }
    }
  }

  function startMonitoring(executionId, exportWatch = null) {
    stopMonitoring();
    activityMonitor = { generation, query: activeQuery(), executionId, exportWatch };
    const phase = exportWatch ? "exporting" : operationExecutionId ? "fetching" : execution.status;
    activityPanel.hidden = false;
    activitySummary.textContent = formatConsoleActivitySummary({ phase });
    activityPanel.dataset.phase = phase;
    activityBody.textContent = "";
    const watch = activityMonitor;
    if (exportWatch) void monitor(watch);
    else if (api.getConsoleActivity) watch.timer = setTimeout(() => monitor(watch), 300);
  }

  async function duringOperation(tab, callback) {
    const operationGeneration = generation;
    operationExecutionId = tab.executionId;
    updateControls();
    startMonitoring(tab.executionId);
    try { return await callback(); }
    finally {
      if (operationGeneration === generation) {
        stopMonitoring();
        operationExecutionId = null;
        updateControls();
        // The request can outlive its tab. Restore the visible receipt even
        // when the page itself must be discarded.
        const visible = selectedTab(activeQuery());
        if (visible !== tab) {
          displayTabInfo(visible);
          if (visible?.page?.nextCursor) paging.check();
        }
      }
    }
  }

  let mode = "managed_read";

  function workspace() {
    const current = getWorkspace();
    return current?.id === workspaceId ? current : null;
  }

  function available(current = workspace()) {
    return Boolean(current?.connectionId && current?.database && current?.namespace);
  }

  const locked = () => busy || operationActive();
  const getGeneration = () => generation;
  const drafts = createConsoleDrafts({
    draft, queryTabs, showToast, getRequestedWorkspaceId, workspace, locked, getGeneration,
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
    api, draft, drafts, workspace, available, getGeneration, locked, showToast, onError,
  });

  function stopPolling() {
    cancelPoll?.();
    cancelPoll = null;
    stopMonitoring();
    elapsedTimer.stop();
    runInfo = null;
    cancelling = false;
    displayInfo(null);
  }

  function updateModeControls() {
    if (!supportsWrite) return;
    const isWrite = mode === "explicit";
    const active = operationActive();
    if (bulkJobs) {
      bulkJobs.disabled = !isWrite || busy || active || !available();
      bulkJobs.dataset.uiTooltip = isWrite ? "Bulk jobs" : "Switch to Write to manage bulk jobs";
    }
    readModeButton?.classList.toggle("active", !isWrite);
    writeModeButton?.classList.toggle("active", isWrite);
    readModeButton?.setAttribute("aria-pressed", String(!isWrite));
    writeModeButton?.setAttribute("aria-pressed", String(isWrite));
    if (readModeButton) readModeButton.disabled = busy || active || !available();
    if (writeModeButton) writeModeButton.disabled = busy || active || !available();
    if (writeModeToggleButton) {
      writeModeToggleButton.disabled = busy || active || !available();
      writeModeToggleButton.classList.toggle("active", isWrite);
      writeModeToggleButton.setAttribute("aria-pressed", String(isWrite));
      const label = isWrite ? "Read-only" : "Write";
      writeModeToggleButton.setAttribute("aria-label", label);
      writeModeToggleButton.dataset.uiTooltip = label;
    }

    if (modeRoot) modeRoot.dataset.writeMode = String(isWrite);
    transactionControls.render({
      transaction, isWrite, busy: busy || active, open: transactionOpen(transaction), uncertain: sessionUncertain(transaction),
    });
  }

  function updateEditor(event) {
    const state = describe(event);
    if (!state) return;
    const { selection, hasText, runnable } = state;
    const current = workspace();
    const active = operationActive();
    const check = mode === "explicit" && sessionUncertain(transaction);
    const runDisabled = busy || active || !available(current) || (!check && !runnable);
    runControls({
      active, busy, cancelling, check, runDisabled, selection,
      allDisabled: check || busy || active || !available(current) || !hasText,
    });
    explainButton.disabled = check || runDisabled;
    analyzeButton.disabled = explainButton.disabled;
    copyButton.disabled = check || !available() || active || busy || mode !== "explicit" || !runnable;
    if (modeRoot) {
      modeRoot.querySelector("#new-sql-draft-button").disabled = busy || active || !draft.value;
      document.getElementById("new-query-tool").disabled = busy || active;
    }
    library?.update(hasText);

    if (active) {
      editorStatus.textContent = `${operationExecutionId ? "Fetching / exporting" : execution.status === "reserved" ? "Queued" : "Running"} · ${mode === "explicit" ? (transactionOpen(transaction) ? "transaction" : "write session") : "read-only"}`;
    } else if (!workspaceId && queryTabs && hasText && !activeQuery()?.requestedWorkspaceId) {
      editorStatus.textContent = "No workspace selected. Copy this draft to use it in a workspace.";
    } else if (!available(current)) {
      editorStatus.textContent = "A database-backed workspace is required to run SQL.";
    } else if (transaction?.transactionStatus === "inerror") {
      editorStatus.textContent = "PostgreSQL aborted this transaction. Run ROLLBACK or recover with ROLLBACK TO SAVEPOINT.";
    } else if (mode === "explicit" && transactionOpen(transaction)) {
      editorStatus.textContent = "Changes are uncommitted. Typed transaction commands and the buttons act on this same session.";
    } else if (drafts.unsaved()) {
      editorStatus.textContent = "Tab changes may be lost. Copy your SQL before reloading.";
    } else {
      editorStatus.textContent = draft.selectionStart !== draft.selectionEnd
        ? "Run uses the selected text" : "Run uses the statement at the cursor";
    }
  }

  function updateControls() {
    updateEditor();
    const active = operationActive();
    transactionsButton.disabled = !available();
    draft.readOnly = active || busy;
    if (queryTabs) queryTabs.inert = active || busy;
    view.updateDownload();
    updateModeControls();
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
    managedAvailable: () => workspace() && !busy && !operationActive(),
    results, onPaneRequest, exportResult, retry: (tab, next) => paging.retry(tab, next),
    onCompare(record) {
      comparisonPlan = record;
      showToast("Plan kept for comparison with the next plan.");
      renderResults();
    },
  });
  const paging = createConsolePaging({
    api, results, view, onError, request: duringOperation, displayTabInfo,
    activeTab: () => selectedTab(activeQuery()),
    available: () => !busy && !operationActive(),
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
    displayInfo(null);
    setResultsSummary("Nothing run yet");
    if (!workspace()) {
      view.show(statePanel("SQL", "No workspace open", "Open a database-backed workspace to query PostgreSQL."));
    } else if (!available()) {
      view.show(statePanel("SQL", "No PostgreSQL target", "Local designs do not have a database to query."));
    } else {
      view.show(statePanel("RESULTS", "Ready for a query", "Select text, place the cursor in a statement, or choose Run all."));
    }
  }

  function renderExecutionState() {
    const running = execution.status === "running";
    setResultsSummary(running ? "Running" : "Queued");
    view.show(statePanel(running ? "RUNNING" : "QUEUED",
      running ? "PostgreSQL is executing the query" : "Waiting for execution",
      "Stop cancels the active statement and keeps your draft."));
  }

  function renderFailure(receipt) {
    const query = activeQuery();
    const tab = executionFailure(receipt, query.resultTabs, runInfo);
    query.resultTabs.push(tab);
    query.activeResultTabId = tab.id;
    renderResults();
  }

  function displayResult(tab) {
    if (tab.kind === "copy") {
      displayInfo(null);
      setResultsSummary("COPY upload completed");
      return view.show(statePanel("COPY", tab.meta, tab.message), tab);
    }
    const columns = tab.page?.columns?.length;
    const shape = columns ? ` · ${columns} column${columns === 1 ? "" : "s"}` : "";
    setResultsSummary(tab.kind === "error" ? tab.label : `Statement ${tab.summary.statementIndex + 1}${shape}`);
    if (!operationActive() || !showsActivity(activityMonitor, tab)) displayTabInfo(tab);
    else if (activityMonitor?.exportWatch) displayInfo({ ...tab.info, phase: "exporting", serverMs: null, details: "" });
    view.render(tab, comparisonPlan);
    if (tab.page?.nextCursor) paging.check();
  }

  function renderResults() {
    const query = activeQuery();
    const tab = selectedTab(query);
    // Pending downloads do not lock navigation. Leaving the source result
    // retires its timer and any in-flight sample, even if we later return.
    const pending = activityMonitor?.exportWatch;
    if (pending && !operationExecutionId && pending.tab !== tab) stopMonitoring();
    if (!tab) return renderIdle();
    resultStrip(query.resultTabs, query.activeResultTabId);
    displayResult(tab);
  }

  async function loadSettings(runGeneration) {
    const response = await api.getConsoleSettings();
    if (runGeneration !== generation) return null;
    return response;
  }

  if (api.updateConsoleSettings) diagnostics.append(createResultPreferences(api));

  for (const detail of diagnostics.children) {
    detail.addEventListener("toggle", () => {
      if (detail.open) for (const other of diagnostics.children) if (other !== detail) other.open = false;
    });
  }

  async function openResults(runGeneration) {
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
        kind: "result", pinned: false, workspaceId, info: runInfo, resultSet,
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
      if (runGeneration !== generation) return;
      if (elapsedTimer.running && execution.status === "succeeded" && tab.page && !tab.pageError) {
        finishElapsed("Time to first results");
      }
    }
    if (elapsedTimer.running && execution.status === "succeeded") {
      finishElapsed(newTabs.some(tab => tab.pageError) ? "Stopped after" : "Finished in");
    }
  }

  async function refreshTransaction(current, expectedGeneration) {
    if (!transaction?.id || !current || expectedGeneration !== generation) return;
    const id = transaction.id;
    let next;
    try {
      next = await api.getRawSession(current.id, id);
    } catch (error) {
      if (!(error instanceof ApiError && [404, 410].includes(error.status))) throw error;
      next = null;
    }
    if (expectedGeneration !== generation || transaction?.id !== id) return;
    transaction = next;
    storeRawSessionId(current.id, sessionOpen(transaction) ? transaction.id : null);
  }

  // A failed status read after a transfer must not authorize another write
  // or discard a transaction. Reconcile first and let the user review it.
  async function reconcileSession(onUnknown = null) {
    const expected = generation;
    busy = true;
    updateControls();
    let failure;
    try {
      await refreshTransaction(workspace(), expected);
    } catch (error) {
      failure = error;
    }
    if (expected !== generation) return;
    busy = false;
    updateControls();
    const unknown = transaction?.status === "open" && transaction.transactionStatus === "unknown";
    if (onUnknown && (failure || unknown)) return onUnknown(transaction);
    if (failure) return onError(failure);
    void refreshOpenTransactions();
    showToast(sessionUncertain(transaction)
      ? "Session status is still unconfirmed. Check again before continuing."
      : "Session refreshed. Review the transaction before continuing.");
  }

  function schedulePoll(runGeneration, attempt) {
    const cancel = scheduleExecutionPoll(attempt, () => {
      if (cancelPoll !== cancel) return;
      cancelPoll = null;
      return poll(runGeneration, attempt + 1);
    });
    cancelPoll = cancel;
  }

  async function poll(runGeneration, attempt = 0) {
    const current = workspace();
    if (!current || runGeneration !== generation || !execution) return;
    try {
      const receipt = execution.sessionId
        ? await api.getRawExecution(current.id, execution.sessionId, execution.id)
        : await api.getConsoleExecution(current.id, execution.id);
      if (runGeneration !== generation) return;
      if (mode === "explicit") await refreshTransaction(current, runGeneration);
      if (runGeneration !== generation) return;
      const changed = execution.status !== receipt.status;
      const reconnected = runInfo.phase === "unavailable";
      if (reconnected) {
        runInfo.phase = receipt.status;
        showToast("Reconnected to execution.");
      }
      execution = receipt;
      if (executionActive(receipt)) {
        if (changed || reconnected) renderExecutionState();
        schedulePoll(runGeneration, attempt);
        return;
      }

      // Only the poll consumes a terminal receipt. Stop can also release retained pages.
      busy = true;
      if (receipt.sessionId) void refreshOpenTransactions();
      const outcome = [
        ...consoleProgress(receipt),
        receipt.transactionStatus ? `Transaction: ${receipt.transactionStatus}` : null,
        receipt.errorMessage,
      ].filter(Boolean).join(" · ") || receipt.status;
      runInfo.serverMs = receipt.elapsedMs;
      runInfo.notices = (receipt.notices || []).map(notice => typeof notice === "string" ? notice : notice.message || JSON.stringify(notice)).join("\n");
      finishActivity(receipt.status, outcome);
      if (receipt.status === "succeeded" || (receipt.sessionId && receipt.results?.length)) {
        await openResults(runGeneration);
        if (runGeneration !== generation) return;
      }
      if (receipt.status !== "succeeded") {
        finishElapsed(receipt.status === "cancelled" ? "Elapsed" : "Failed after");
        renderFailure(receipt);
      }
      library?.refreshIfOpen();
    } catch (error) {
      if (runGeneration !== generation) return;
      setResultsSummary("Status unavailable");
      const panel = statePanel("ERROR", "Execution status unavailable", error.message, { error: true });
      view.show(panel);
      finishActivity("unavailable", error.message);
      if (executionActive(execution)) {
        const reconnect = element("button", { type: "button", className: "ui-button", text: "Reconnect to execution" });
        reconnect.addEventListener("click", () => {
          reconnect.disabled = true;
          startMonitoring(execution.id);
          void poll(runGeneration);
        });
        panel.append(reconnect);
      } else finishElapsed("Stopped after");
      onError(error);
    } finally {
      if (runGeneration === generation) {
        busy = false;
        updateControls();
        if (selectedTab(activeQuery())?.page?.nextCursor) paging.check();
      }
    }
  }

  async function ensureTransaction(current, policy, runGeneration) {
    if (sessionOpen(transaction)) return transaction;
    const session = await api.createRawSession(current.id, {
      consoleId: consoleIdentifier,
      expectedWorkspaceRevision: current.revision,
      expectedSettingsRevision: policy.revision,
    });
    if (runGeneration !== generation) { await api.closeRawSession(current.id, session.id); return null; }
    transaction = session;
    storeRawSessionId(current.id, transaction.id);
    return transaction;
  }

  function submitRead(current, policy, source) {
    return api.createConsoleExecution(current.id, {
      consoleId: consoleIdentifier,
      expectedWorkspaceRevision: current.revision,
      expectedSettingsRevision: policy.revision,
      mode: "managed_read",
      statements: [source],
    });
  }

  async function submitTransaction(current, policy, source, runGeneration, explain = null, commitMode = transactionControls.selectedCommitMode()) {
    const session = await ensureTransaction(current, policy, runGeneration);
    if (!session || runGeneration !== generation) return false;
    return explain === null
      ? await api.runRawSql(current.id, session.id, source, commitMode)
      : await api.explainRawSql(current.id, session.id, source, explain, commitMode);
  }

  async function run(all = false, explain = null, controlSql = null) {
    const current = workspace();
    const source = controlSql ?? selectedSource(all);
    if (!available(current) || busy || operationActive()) return;
    if (sessionUncertain(transaction)) return reconcileSession();
    if (!source) return;
    library?.close();
    if (typeof onRunStart === "function") onRunStart();
    stopPolling();
    const query = activeQuery();
    const replacedTabs = query?.resultTabs.filter(tab => !tab.pinned) || [];
    if (query) {
      query.resultTabs = query.resultTabs.filter(tab => tab.pinned);
      query.activeResultTabId = null;
    }
    resultStrip([], null);
    const runGeneration = ++generation;
    runInfo = {};
    elapsedLabel = "Elapsed";
    elapsedDisplay.hidden = false;
    elapsedTimer.start();
    busy = true;
    execution = null;
    explainRequest = explain === null ? null : { sql: source, analyze: explain };
    void releaseResultTabs(current.id, replacedTabs);
    updateControls();
    setResultsSummary("Submitting");
    view.show(statePanel("SUBMITTING", "Validating query", "Checking the selected SQL and PostgreSQL target."));
    try {
      const policy = await loadSettings(runGeneration);
      if (!policy || runGeneration !== generation) return;
      let submitted;
      if (mode === "explicit") {
        submitted = await submitTransaction(current, policy, source, runGeneration, explain, controlSql ? "manual" : transactionControls.selectedCommitMode());
      } else if (explain !== null) {
        explainRequest.settings = policy;
        submitted = await api.explainConsoleQuery(current.id, {
          consoleId: consoleIdentifier, expectedWorkspaceRevision: current.revision,
          expectedSettingsRevision: policy.revision, sql: source, analyze: explain,
        });
      } else {
        submitted = await submitRead(current, policy, source);
      }
      if (runGeneration !== generation) {
        if (submitted) void releaseExecution(current.id, submitted);
        return;
      }
      execution = submitted;
      busy = false;
      startMonitoring(execution.id);
      renderExecutionState();
      updateControls();
      schedulePoll(runGeneration, 0);
    } catch (error) {
      if (runGeneration !== generation) return;
      busy = false;
      execution = null;
      finishElapsed("Could not start after");
      finishActivity("failed", error.message);
      renderFailure({ status: "not_started", errorCode: error.code, errorMessage: error.message });
      updateControls();
      onError(error);
    }
  }

  async function cancel() {
    const current = workspace();
    if (!current || !operationActive() || cancelling) return;
    const requestGeneration = generation;
    const id = operationExecutionId || execution.id;
    cancelling = true;
    updateControls();
    try {
      if (execution?.sessionId && execution.id === id) await api.cancelRawSession(current.id, execution.sessionId);
      else {
        const stop = api.cancelConsoleExecution(current.id, id);
        if (execution?.id === id && runInfo) runInfo.stopped = stop.then(() => true, () => false);
        await stop;
      }
      if (requestGeneration === generation && operationActive()) {
        showToast("Console cancellation requested.");
        if (cancelPoll && execution?.id === id) {
          cancelPoll();
          cancelPoll = null;
          void poll(requestGeneration);
        }
      }
    } catch (error) {
      if (requestGeneration === generation) onError(error);
    } finally {
      if (requestGeneration === generation) {
        cancelling = false;
        updateControls();
      }
    }
  }

  async function executeControl(sql) {
    if (mode !== "explicit" || busy || operationActive()) return;
    await run(false, null, sql);
  }

  async function finishTransaction(action) {
    await executeControl(action.toUpperCase());
  }

  function requestFinish(action) {
    if (!transactionOpen(transaction)) return;
    if (typeof confirm !== "function") {
      void finishTransaction(action);
      return;
    }
    const committing = action === "commit";
    confirm({
      title: committing ? "Commit write transaction" : "Roll back write transaction",
      message: committing
        ? "Make every change in this open transaction durable in PostgreSQL? This cannot be undone from the Console."
        : "Discard every uncommitted change in this open transaction?",
      label: committing ? "Commit" : "Roll back",
      tone: committing ? "primary" : "danger",
      callback: () => finishTransaction(action),
    });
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
    if (api.getConsoleActivity) startMonitoring(tab.executionId, { tab, started: false, deadline: Date.now() + 15000 });
  }

  async function releaseExecution(previousWorkspaceId, previousExecution) {
    if (!previousWorkspaceId || !previousExecution) return;
    if (previousExecution.sessionId) return;
    try {
      // A reservation can finish during cancellation and return new handles.
      const receipt = executionActive(previousExecution)
        ? await api.cancelConsoleExecution(previousWorkspaceId, previousExecution.id)
        : previousExecution;
      await Promise.all((receipt?.results ?? previousExecution.results ?? []).map(summary => (
        api.closeConsoleResult(previousWorkspaceId, previousExecution.id, summary.id)
      )));
    } catch (error) {
      if (!(error instanceof ApiError && [404, 410].includes(error.status))) return;
    }
  }

  async function rollbackAbandonedTransaction(previousWorkspaceId, previousTransaction) {
    if (!previousWorkspaceId || !sessionOpen(previousTransaction)) return;
    try {
      await api.closeRawSession(previousWorkspaceId, previousTransaction.id);
      storeRawSessionId(previousWorkspaceId, null);
    } catch (error) {
      onError(error);
    }
  }

  async function restoreTransaction(current, expectedGeneration) {
    if (!supportsWrite || !available(current)) return;
    const transactionId = rawSessionId(current.id);
    if (!/^raw_[0-9a-f]{32}$/.test(transactionId || "")) return;
    busy = true;
    updateControls();
    try {
      const restored = await api.getRawSession(current.id, transactionId);
      if (expectedGeneration !== generation || workspace()?.id !== current.id) return;
      transaction = restored;
      if (sessionOpen(restored)) {
        mode = "explicit";
        showToast("PostgreSQL session restored for this tab.");
      } else {
        storeRawSessionId(current.id, null);
      }
    } catch (error) {
      if (expectedGeneration !== generation) return;
      storeRawSessionId(current.id, null);
      if (!(error instanceof ApiError && [404, 410].includes(error.status))) onError(error);
    } finally {
      if (expectedGeneration === generation) {
        busy = false;
        updateControls();
      }
    }
  }

  function setMode(nextMode) {
    if (!supportsWrite || !available() || operationActive() || busy) return;
    const next = nextMode === "explicit" ? "explicit" : "managed_read";
    if (next === mode) return;
    if (next === "explicit") { mode = next; updateControls(); return; }
    const expected = generation, session = transaction;
    const leave = async reviewed => {
      if (expected !== generation || reviewed !== transaction || busy || operationActive()) return;
      busy = true; updateControls();
      try {
        if (sessionOpen(reviewed)) await api.closeRawSession(workspaceId, reviewed.id);
        if (expected !== generation) return;
        transaction = null;
        storeRawSessionId(workspaceId, null);
        mode = next;
        void refreshOpenTransactions();
      } catch (error) { if (expected === generation) onError(error); }
      finally { if (expected === generation) { busy = false; updateControls(); } }
    };
    if (sessionUncertain(session)) {
      // A connection change can prevent status reads while the owner can
      // still close the old session. Never infer that it is idle.
      if (typeof confirm !== "function") return reconcileSession();
      return reconcileSession(reviewed => {
        if (reviewed?.id !== session.id) return;
        confirm({
          title: "Disconnect write session?",
          message: "Session status could not be verified. Disconnecting rolls back any uncommitted changes. Previously committed changes remain.",
          label: "Roll back and disconnect", tone: "danger", callback: () => leave(reviewed),
        });
      });
    }
    if (transactionOpen(session)) {
      if (typeof confirm === "function") confirm({ title: "Leave write session", message: "Closing this session rolls back its uncommitted transaction. Previously committed changes remain.", label: "Roll back and switch", tone: "danger", callback: () => leave(session) });
      return;
    }
    void leave(session);
  }

  function syncWorkspace(current) {
    const nextId = current?.id || null;
    if (nextId && nextId !== getWorkspace()?.id) return;
    if (nextId !== workspaceId) {
      const previousWorkspaceId = workspaceId;
      const previousExecution = execution;
      const previousTransaction = transaction;
      generation += 1;
      stopPolling();
      workspaceId = nextId;
      consoleIdentifier = consoleIdForWorkspace(supportsWrite ? nextId : null);
      drafts.switchWorkspace(nextId);
      library?.syncWorkspace(nextId);
      execution = null;
      operationExecutionId = null;
      comparisonPlan = null;
      transaction = null;
      busy = false;
      mode = "managed_read";
      if (executionActive(previousExecution)) void releaseExecution(previousWorkspaceId, previousExecution);
      void rollbackAbandonedTransaction(previousWorkspaceId, previousTransaction);
      renderIdle();
      if (current) void restoreTransaction(current, generation);
      void refreshOpenTransactions();
    }
    updateControls();
  }

  function reset(value = "") {
    const previousExecution = execution;
    const previousTransaction = transaction;
    generation += 1;
    stopPolling();
    execution = null;
    operationExecutionId = null;
    transaction = null;
    busy = false;
    mode = "managed_read";
    drafts.reset(value);
    if (executionActive(previousExecution)) void releaseExecution(workspaceId, previousExecution);
    void rollbackAbandonedTransaction(workspaceId, previousTransaction);
    renderIdle();
  }

  explainButton.addEventListener("click", () => void run(false, false));
  analyzeButton.addEventListener("click", () => {
    const reviewedQuery = activeQuery(), reviewedSql = selectedSource(), reviewedMode = mode;
    if (typeof confirm === "function") confirm({
      title: "Run & Analyze", message: mode === "explicit"
        ? "Execute the selected statement in your current PostgreSQL session to measure its plan? ANALYZE executes writes too, using the session's transaction state."
        : "Execute the full selected read-only statement to measure its PostgreSQL plan? This can take as long as the query itself. The analysis uses a fresh read-only snapshot.",
      label: "Run & Analyze", tone: "primary", callback: () => {
        if (activeQuery() !== reviewedQuery || selectedSource() !== reviewedSql || mode !== reviewedMode) {
          return showToast("The query or SQL mode changed. Review it before running Analyze.");
        }
        return run(false, true);
      },
    });
    else void run(false, true);
  });
  runButton.addEventListener("click", () => void run(false));
  runAllButton?.addEventListener("click", () => void run(true));
  cancelButton.addEventListener("click", cancel);
  readModeButton?.addEventListener("click", () => setMode("managed_read"));
  writeModeButton?.addEventListener("click", () => setMode("explicit"));
  writeModeToggleButton?.addEventListener("click", () => setMode(mode === "explicit" ? "managed_read" : "explicit"));
  commitButton?.addEventListener("click", () => requestFinish("commit"));
  rollbackButton?.addEventListener("click", () => requestFinish("rollback"));
  results.tabIndex = 0;
  draft.addEventListener("input", event => {
    library?.invalidateSave();
    drafts.edit();
    updateEditor(event);
  });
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
    cancel,
    hasOpenTransaction: () => transactionOpen(transaction) || sessionUncertain(transaction),
  });
}
