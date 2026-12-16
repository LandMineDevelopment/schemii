import { scheduleExecutionPoll } from "#common/query-execution.js";
import { downloadArtifact } from "#common/query-plan.js";
import { browserIdentifier, createQuery, createTabStrip, restoreQueries, selectedTab, tabName } from "./console-tabs.js";
import { createResultView, statePanel } from "./console-results.js";
import { createEditorGuide } from "./console-editor.js";
import { createConsolePaging, isPageCancelled } from "./console-paging.js";
import { serializeCsv } from "#common/csv.js";
import { createElapsedTimer, formatElapsed } from "#common/elapsed-time.js";
import { ApiError } from "#common/http.js";
import { element, replace } from "#common/dom.js";
import { formatDataCell } from "#common/data-grid.js";
import { createStatementIndex, sqlForRun } from "./sql-statements.js";
import { createIconButton } from "./ui.js";
import { canStartCopy, openConsoleCopy, sessionSettled } from "./console-copy.js";
import { openConsoleTransactions } from "./console-transactions.js";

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
  return [
    phase,
    typeof elapsedMs === "number" && Number.isFinite(elapsedMs) && elapsedMs >= 0
      ? formatElapsed(elapsedMs) : null,
    "Query activity",
  ].filter(Boolean).join(" · ");
}

function newConsoleId() {
  const bytes = new Uint8Array(16);
  globalThis.crypto.getRandomValues(bytes);
  return `con_${Array.from(bytes, value => value.toString(16).padStart(2, "0")).join("")}`;
}

function storedValue(key) {
  try {
    return globalThis.sessionStorage?.getItem(key) || null;
  } catch {
    return null;
  }
}

function storeValue(key, value) {
  try {
    const storage = globalThis.sessionStorage;
    if (!storage) return false;
    if (value === null) storage.removeItem(key);
    else storage.setItem(key, value);
    return true;
  } catch {
    // Browser storage is a convenience; transaction authority remains server-side.
    return false;
  }
}

function consoleStorageKey(workspaceId, kind) {
  return `schemii.sql.${kind}.${workspaceId}`;
}

function consoleIdForWorkspace(workspaceId) {
  const key = consoleStorageKey(workspaceId, "console-id");
  const stored = storedValue(key);
  if (/^con_[0-9a-f]{32}$/.test(stored || "")) return stored;
  const identifier = newConsoleId();
  storeValue(key, identifier);
  return identifier;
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
  queryDrawer = null,
  queryDrawerToggle = null,
  queryDrawerClose = null,
  savedQueries = null,
  queryHistory = null,
  historyCount = null,
  saveQueryButton = null,
  saveDialog = null,
  saveForm = null,
  saveName = null,
  confirm = null,
  getWorkspace,
  showToast,
  onError,
  onRunStart = null,
  onPaneRequest = null,
  onCommit = null,
  initialDraft = null,
  getRequestedWorkspaceId = () => null,
}) {
  const supportsWrite = Boolean(
    writeModeToggleButton && transactionStatus && commitButton && rollbackButton,
  );
  const updateGuide = createEditorGuide(modeRoot, draft, results, onPaneRequest);
  const index = createStatementIndex();
  const selectedSource = (all = false) => sqlForRun(draft.value, draft.selectionStart, draft.selectionEnd, { all, index });
  const libraryFilter = queryDrawer?.querySelector("#sql-library-filter");
  libraryFilter?.addEventListener("input", renderQueryDrawer);
  let consoleIdentifier = newConsoleId();
  let settings = null;
  let workspaceId = null;
  let execution = null;
  let transaction = null;
  let queries = [];
  let activeQueryId = null;
  let savedQueryItems = [];
  let historyItems = [];
  let libraryLoading = false;
  let libraryError = null;
  let libraryBusy = false;
  let saveReview = null;
  let starterHydrationPending = false;
  const pendingQueryIds = new Set();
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
    const phase = pageError ? (isPageCancelled(pageError) ? "cancelled" : "failed") : info?.phase;
    setDiagnosticVisible(activityPanel, Boolean(phase));
    activityPanel.dataset.phase = phase || "";
    activitySummary.textContent = formatConsoleActivitySummary({ phase, elapsedMs: pageError ? null : info?.serverMs });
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
  const transactionCount = element("span", { className: "sql-transaction-count", hidden: true, attrs: { "aria-hidden": "true" } });
  const transactionsButton = createIconButton({ icon: "transactions", label: "Open transactions", className: "compact" });
  transactionsButton.append(transactionCount);
  if (supportsWrite) planActions.append(transactionsButton);
  async function refreshOpenTransactions() {
    const current = workspace();
    if (!supportsWrite || !available(current) || !api.listRawSessions) return;
    try {
      const response = await api.listRawSessions(current.id);
      if (workspace()?.id !== current.id) return;
      const count = response.sessions.filter(session => transactionOpen(session) || (session.status === "running" && session.transactionStartedAt)).length;
      transactionCount.textContent = count ? String(count) : "";
      transactionCount.hidden = !count;
      transactionsButton.dataset.uiTooltip = count ? `Open transactions (${count})` : "Open transactions";
      transactionsButton.classList.toggle("has-open-transactions", count > 0);
    } catch { transactionCount.textContent = "?"; transactionCount.hidden = false; }
  }
  transactionsButton.onclick = () => {
    if (!available()) return;
    void openConsoleTransactions({ workspaceId, currentSessionId: transaction?.id,
      onChange: async () => { await refreshTransaction(workspace(), generation); await refreshOpenTransactions(); updateControls(); } });
  };
  if (supportsWrite) globalThis.addEventListener("focus", () => void refreshOpenTransactions());
  const beginButton = createIconButton({ icon: "begin", label: "Begin", tooltip: "Begin transaction", className: "compact" });
  const autoCommit = element("input", { type: "checkbox", attrs: { "aria-label": "Auto-commit" } });
  const commitTiming = element("select", { attrs: { "aria-label": "Auto-commit timing" } }, [
    element("option", { text: "Each statement", attrs: { value: "each_statement" } }),
    element("option", { text: "Whole run", attrs: { value: "whole_run" } }),
  ]);
  const commitChoice = element("div", { className: "sql-commit-choice" }, [element("label", {}, [autoCommit, "Auto-commit"]), commitTiming]);
  if (supportsWrite) transactionBar?.querySelector(".sql-transaction-controls")?.append(commitChoice, beginButton, rollbackButton, commitButton);
  autoCommit.onchange = () => updateControls();
  commitTiming.onchange = () => updateControls();
  const selectedCommitMode = () => autoCommit.checked ? commitTiming.value : "manual";
  const copyButton = createIconButton({ icon: "copy-file", label: "COPY file", tooltip: "Upload or download a COPY file", className: "compact" });
  if (supportsWrite) planActions.append(copyButton);
  beginButton.onclick = () => void executeControl("BEGIN");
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
      await openConsoleCopy({ workspaceId: current.id, sessionId: session.id, sql, commitMode: selectedCommitMode(),
        onError, onStatus(state) {
          if (copyGeneration !== generation || transaction?.id !== state.id) return;
          transaction = { ...transaction, ...state };
          updateModeControls();
        } });
    } catch (error) { if (copyGeneration === generation) onError(error); }
    finally { if (copyGeneration === generation) { busy = false; updateControls(); } }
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
        Array.isArray(activity.completedStatementIndexes)
          ? `${activity.completedStatementIndexes.length} statements completed`
          : Number.isInteger(currentExecution?.completedStatements)
            ? `${currentExecution.completedStatements} statements completed` : null,
        activity.fetchedRows == null ? null : `${activity.fetchedRows} rows fetched`,
        activity.transactionStatus ? `Transaction: ${activity.transactionStatus}` : null,
        activity.databaseState,
        activity.waitEvent ? `Waiting: ${activity.waitEventType || "database"} / ${activity.waitEvent}` : null,
        activity.blockerPids?.length ? `Blocked by PID: ${activity.blockerPids.join(", ")}` : null,
        activity.statementTimeoutMs == null
          ? (activity.configuredStatementTimeoutMs == null ? null : `Configured statement timeout: ${activity.configuredStatementTimeoutMs === 0 ? "unlimited" : `${activity.configuredStatementTimeoutMs} ms`}`)
          : `Statement timeout: ${activity.statementTimeoutMs === 0 ? "unlimited" : `${activity.statementTimeoutMs} ms`}`,
        activity.lockTimeoutMs == null
          ? (activity.configuredLockTimeoutMs == null ? null : `Configured lock timeout: ${activity.configuredLockTimeoutMs === 0 ? "unlimited" : `${activity.configuredLockTimeoutMs} ms`}`)
          : `Lock timeout: ${activity.lockTimeoutMs === 0 ? "unlimited" : `${activity.lockTimeoutMs} ms`}`,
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
  const unsavedDrafts = new Map();
  let unassignedQueries = [];
  let unassignedActiveId = null;

  function workspace() {
    const current = getWorkspace();
    return current?.id === workspaceId ? current : null;
  }

  function available(current = workspace()) {
    return Boolean(current?.connectionId && current?.database && current?.namespace);
  }

  function activeQuery() {
    return queries.find(item => item.id === activeQueryId) || null;
  }

  function nextQueryName() {
    let number = 1;
    const occupied = new Set(queries.map(item => item.name.toLocaleLowerCase()));
    while (occupied.has(`query ${number}`)) number += 1;
    return `Query ${number}`;
  }

  // Input updates the in-memory tab immediately. Bound the write delay even
  // during continuous typing and flush before leaving this workspace/page.
  let draftTimer = null;
  function flushDraft() {
    if (draftTimer !== null) persistQueries();
  }
  globalThis.addEventListener?.("pagehide", event => {
    flushDraft();
    if (queryTabs && !workspaceId && !event.persisted) leaveUnassignedEditor();
  });
  document.addEventListener?.("visibilitychange", () => { if (document.hidden) flushDraft(); });

  // Only keep an in-memory copy when session storage is unavailable or full.
  // As in session storage, never retain result or transaction handles here.
  function readDrafts(key) {
    return unsavedDrafts.has(key) ? unsavedDrafts.get(key) : storedValue(key);
  }

  function serializeDrafts(items, activeId) {
    return items?.length ? JSON.stringify({
      activeQueryId: activeId,
      queries: items.map(({ id, name, sql }) => ({ id, name, sql })),
    }) : null;
  }

  function writeDrafts(key, items, activeId) {
    const value = serializeDrafts(items, activeId);
    const stored = storeValue(key, value);
    if (stored) unsavedDrafts.delete(key);
    else {
      if (value && !unsavedDrafts.size) {
        showToast("Browser storage is full or unavailable. Recent tab changes may be lost on reload. Copy important SQL first.", { error: true });
      }
      unsavedDrafts.set(key, value);
    }
    return stored;
  }

  function persistQueries() {
    if (draftTimer !== null) clearTimeout(draftTimer);
    draftTimer = null;
    if (!workspaceId || !queryTabs) return;
    starterHydrationPending = false;
    const key = consoleStorageKey(workspaceId, "queries");
    const wasUnsaved = unsavedDrafts.has(key);
    const stored = writeDrafts(key, queries, activeQueryId);
    if (pendingQueryIds.size) {
      const pendingKey = consoleStorageKey(workspaceId, "pending");
      const before = stored ? null : storedValue(pendingKey);
      if (!stored) syncExistingDrafts(key);
      const remaining = stored ? [] : queries.filter(query => pendingQueryIds.has(query.id));
      if (!remaining.length) pendingQueryIds.clear();
      if (!writeDrafts(pendingKey, remaining, activeQueryId) && remaining.length) {
        storePendingSubset(pendingKey, remaining, restoredDrafts(before));
      }
      // A smaller pending copy can free enough space for the entire workspace,
      // including edits that no longer fit in the pending copy. Retry once.
      if (before && (storedValue(pendingKey)?.length ?? 0) < before.length) {
        if (writeDrafts(key, queries, activeQueryId)) {
          pendingQueryIds.clear();
          if (remaining.length) writeDrafts(pendingKey, [], activeQueryId);
        } else if (remaining.length) syncExistingDrafts(key);
      }
    }
    if (wasUnsaved !== unsavedDrafts.has(key)) updateEditor();
  }

  // A PostgreSQL workspace has a fixed target. Its revision can change on
  // rename, so use its ID for both pending and open tabs across reloads.
  function restoredDrafts(stored) {
    if (!stored) return null;
    const restored = restoreQueries(stored, "");
    // An explicitly cleared tab is valid. Ignore only a generated placeholder.
    return restored.starterHydrationPending ? null : restored;
  }

  function syncExistingDrafts(key) {
    // The same quota failure can hide edits to tabs that already fit before
    // the link arrived. Update just those tabs, keeping the full set in memory.
    const stored = storedValue(key);
    const previous = restoredDrafts(stored);
    if (!previous) return;
    const ids = new Set(previous.queries.map(query => query.id));
    const existing = queries.filter(query => ids.has(query.id));
    const current = serializeDrafts(existing, ids.has(activeQueryId) ? activeQueryId : previous.activeQueryId);
    if (current !== stored) storeValue(key, current);
  }

  function storePendingSubset(key, remaining, previous) {
    // Protect surviving drafts that already fit. Give their growing edits
    // priority over new links. The complete set stays in unsavedDrafts.
    const prior = new Map(previous?.queries.map(query => [query.id, query]));
    const retained = [], growing = [], added = [];
    for (const [index, { id, name, sql }] of remaining.entries()) {
      const old = prior.get(id);
      const draft = { id, name: old?.name ?? name, sql };
      const item = { ...draft, index, size: JSON.stringify(draft).length };
      if (!old) added.push(item);
      else if (sql === old.sql || JSON.stringify(sql).length <= JSON.stringify(old.sql).length) retained.push(item);
      else growing.push(item);
    }

    // Only a storage write can tell us what fits. Try smaller records first
    // with logarithmically many writes, serializing each subset in tab order.
    function save(items) {
      items.sort((left, right) => left.index - right.index);
      return storeValue(key, serializeDrafts(items, activeQueryId));
    }
    let saved = false;
    for (const candidates of [growing, added]) {
      candidates.sort((left, right) => left.size - right.size);
      let low = 0, high = candidates.length;
      while (low < high) {
        const count = Math.ceil((low + high) / 2);
        if (save(retained.concat(candidates.slice(0, count)))) {
          low = count;
          saved = true;
        } else high = count - 1;
      }
      retained.push(...candidates.slice(0, low));
    }
    if (!saved) save(retained);
  }

  function queueQuery(destination, query) {
    const key = consoleStorageKey(destination, "pending");
    const pending = restoredDrafts(readDrafts(key))?.queries ?? [];
    writeDrafts(key, [...pending, query], query.id);
  }

  function receiveLinkedDraft(link) {
    if (!queryTabs || !link?.workspaceId || !link.sql?.trim()) return;
    const query = createQuery("Linked query", link.sql);
    queueQuery(link.workspaceId, query);
    if (workspace()?.id !== link.workspaceId) return;
    pendingQueryIds.add(query.id);
    captureDraft();
    query.name = tabName(queries, query.name);
    queries.push(query);
    if (busy || operationActive() || saveDialog?.open) {
      persistQueries();
      renderQueryTabs();
    } else openQueryInEditor(query);
  }

  // Keep work typed during startup separate from the incoming link. An edit
  // without a requested destination belongs to the no-workspace editor.
  function leaveUnassignedEditor() {
    unassignedQueries = [];
    unassignedActiveId = activeQueryId;
    for (const query of queries) {
      if (!query.sql.trim()) continue;
      if (query.requestedWorkspaceId) queueQuery(query.requestedWorkspaceId, query);
      else unassignedQueries.push(query);
    }
  }

  function loadBrowserWorkspace(nextWorkspaceId) {
    ({ queries, activeQueryId, starterHydrationPending } = restoreQueries(
      readDrafts(consoleStorageKey(nextWorkspaceId, "queries")),
      storedValue(consoleStorageKey(nextWorkspaceId, "draft")) ?? "",
    ));
    pendingQueryIds.clear();
    const incoming = restoredDrafts(readDrafts(consoleStorageKey(nextWorkspaceId, "pending")));
    if (incoming) {
      // Only the generated, empty starter placeholder is disposable.
      if (starterHydrationPending) queries = [];
      starterHydrationPending = false;
      for (const query of incoming.queries) {
        pendingQueryIds.add(query.id);
        // The previous visit may have persisted the tab but failed to clear
        // its pending entry. Keep the user's newer edits in that case.
        if (queries.some(item => item.id === query.id)) continue;
        query.name = tabName(queries, query.name);
        queries.push(query);
        if (query.id === incoming.activeQueryId) activeQueryId = query.id;
      }
    }
    historyItems = [];
    savedQueryItems = [];
    libraryLoading = false;
    libraryError = null;
    draft.value = activeQuery()?.sql || "";
    // Do not turn a temporary placeholder into a restored tab if the user
    // switches workspaces or reloads while starter discovery is in flight.
    if (!starterHydrationPending) persistQueries();
    renderQueryTabs();
    renderQueryDrawer();
    void refreshLibrary(nextWorkspaceId, generation);
  }

  function hydrateStarterQueries() {
    if (!starterHydrationPending) return;
    starterHydrationPending = false;
    const current = activeQuery();
    if (
      queries.length !== 1
      || !current
      || current.sql.trim()
      || current.resultTabs.length
      || draft.value.trim()
    ) return;
    const starters = savedQueryItems
      .filter(item => item.starter)
      .sort((left, right) => left.name.localeCompare(right.name));
    if (!starters.length) return persistQueries();
    queries = starters.map(item => createQuery(item.name, item.sql));
    activeQueryId = queries[0].id;
    draft.value = queries[0].sql;
    persistQueries();
    renderQueryTabs();
    renderResults();
    updateControls();
  }

  function captureDraft() {
    let query = activeQuery();
    if (!workspaceId && queryTabs && !query && draft.value.trim()) {
      query = createQuery(nextQueryName());
      queries.push(query);
      activeQueryId = query.id;
      renderQueryTabs();
    }
    if (query) {
      if (!workspaceId && queryTabs && !query.sql.trim()) {
        query.requestedWorkspaceId = getRequestedWorkspaceId();
      }
      query.sql = draft.value;
      query.selection = [draft.selectionStart, draft.selectionEnd, draft.selectionDirection];
      query.scrollTop = draft.scrollTop;
      query.scrollLeft = draft.scrollLeft;
    }
  }

  function persistDraft() {
    captureDraft();
    // The table inspector owns a transient editor. Writing it under the
    // legacy single-draft key would seed the main console on first load.
    if (queryTabs) persistQueries();
  }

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
    if (transactionBar) {
      transactionBar.hidden = !isWrite;
      transactionBar.dataset.state = transaction?.transactionStatus || "idle";
    }

    const open = transactionOpen(transaction);
    const uncertain = sessionUncertain(transaction);
    commitButton.hidden = !isWrite;
    rollbackButton.hidden = !isWrite;
    beginButton.hidden = !isWrite;
    commitButton.disabled = busy || active || !open || transaction?.transactionStatus === "inerror";
    rollbackButton.disabled = busy || active || !open;
    beginButton.disabled = busy || active || open || uncertain;
    autoCommit.disabled = busy || active || open || uncertain;
    commitTiming.disabled = busy || active || open || uncertain || !autoCommit.checked;
    if (!isWrite) transactionStatus.textContent = "Read-only · database changes are not permitted";
    else if (transaction?.status === "running" && transaction.transactionStartedAt) {
      transactionStatus.textContent = "Transaction open · statement running";
    } else if (transaction?.transactionStatus === "inerror") {
      transactionStatus.textContent = "Transaction aborted · use ROLLBACK or ROLLBACK TO SAVEPOINT";
    } else if (transaction?.transactionStatus === "intrans") {
      transactionStatus.textContent = "Transaction open · changes uncommitted";
    } else if (uncertain) {
      transactionStatus.textContent = "Session status unconfirmed · use Run to check before continuing";
    } else transactionStatus.textContent = autoCommit.checked
      ? `No transaction open · auto-commit ${commitTiming.value === "whole_run" ? "after the whole run" : "after each statement"}`
      : "No transaction open · next Run starts a transaction";
    transactionStatus.dataset.compact = transaction?.transactionStatus === "inerror" ? "Aborted"
      : transaction?.status === "running" ? "Running" : open ? "Uncommitted"
      : transaction?.transactionStatus === "unknown" ? "Unknown" : "Idle";
    transactionStatus.title = `${transactionStatus.textContent}${transaction?.idleTimeoutSeconds ? ` · Idle sessions close after ${transaction.idleTimeoutSeconds / 60} minutes; uncommitted changes roll back.` : ""}`;
  }

  let editorSource, hadSelection;
  function updateEditor(event) {
    updateGuide();
    const source = draft.value;
    const selection = draft.selectionStart !== draft.selectionEnd;
    // Native input, select and selectionchange may describe the same edit.
    // A collapsed caret changes the guide but never the Run affordance.
    if (event && source === editorSource && !selection && !hadSelection) return;
    editorSource = source;
    hadSelection = selection;
    const current = workspace();
    const active = operationActive();
    const hasText = Boolean(source.trim());
    const count = selection ? 0 : index(source, draft.selectionStart).length;
    const runnable = selection ? Boolean(selectedSource()) : count > 0;
    const runDisabled = busy || active || !available(current) || !runnable;
    const runLabel = selection ? "Run selection" : "Run current statement";
    runButton.hidden = active;
    runButton.disabled = runDisabled;
    runButton.setAttribute("aria-label", runLabel);
    runButton.dataset.uiTooltip = runLabel;
    if (runAllButton) {
      runAllButton.hidden = active;
      runAllButton.disabled = busy || active || !available(current) || !hasText;
    }
    explainButton.disabled = runDisabled;
    analyzeButton.disabled = explainButton.disabled;
    copyButton.disabled = !available() || active || busy || mode !== "explicit" || !runnable;
    if (modeRoot) {
      modeRoot.querySelector("#new-sql-draft-button").disabled = busy || active || !draft.value;
      document.getElementById("new-query-tool").disabled = busy || active;
    }
    if (saveQueryButton) saveQueryButton.disabled = busy || active || !available(current) || !hasText;
    if (editorSummary) {
      const summary = !hasText ? "Empty draft"
        : selection ? (runnable ? "Selection ready" : "Selection is empty")
        : !count ? "No statement found" : `${count} statement${count === 1 ? "" : "s"}`;
      if (editorSummary.textContent !== summary) editorSummary.textContent = summary;
    }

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
    } else if (queryTabs && unsavedDrafts.has(consoleStorageKey(workspaceId, "queries"))) {
      editorStatus.textContent = "Tab changes may be lost. Copy your SQL before reloading.";
    } else {
      editorStatus.textContent = draft.selectionStart !== draft.selectionEnd
        ? "Run uses the selected text" : "Run uses the statement at the cursor";
    }
  }

  function updateControls() {
    if (saveReview && !currentSaveReview(saveReview)) dismissSaveReview();
    updateEditor();
    const current = workspace();
    const active = operationActive();
    cancelButton.hidden = !active;
    cancelButton.disabled = cancelling;
    transactionsButton.disabled = !available();
    draft.readOnly = active || busy;
    if (queryTabs) queryTabs.inert = active || busy;
    if (queryDrawerToggle) queryDrawerToggle.disabled = active || busy || !available(current);
    updateModeControls();
  }

  function setResultsSummary(value) {
    if (resultsSummary) resultsSummary.textContent = value;
  }

  const queryStrip = createTabStrip(queryTabs, {
    select: query => switchQuery(query.id),
    close: query => closeQuery(query.id),
    rename(query, value) {
      query.name = tabName(queries, value, query);
      persistQueries();
    },
  });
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

  function renderQueryTabs() {
    queryStrip(queries, activeQueryId);
  }

  function activateQuery(query) {
    activeQueryId = query.id;
    draft.value = query.sql;
    if (query.selection) {
      draft.setSelectionRange(...query.selection);
      draft.scrollTop = query.scrollTop;
      draft.scrollLeft = query.scrollLeft;
    }
    persistQueries();
    renderQueryTabs();
    renderResults();
    updateControls();
    onPaneRequest?.("editor", { focusEditor: false });
  }

  function switchQuery(queryId) {
    if (queryId === activeQueryId || busy || operationActive()) return;
    captureDraft();
    activateQuery(queries.find(item => item.id === queryId));
  }

  function openQueryInEditor(query) {
    toggleQueryDrawer(false);
    activateQuery(query);
    draft.focus();
  }

  function addQuery() {
    if (busy || operationActive()) return;
    captureDraft();
    const query = createQuery(nextQueryName());
    queries.push(query);
    openQueryInEditor(query);
  }

  function closeQuery(queryId) {
    if (busy || operationActive()) return;
    const index = queries.findIndex(item => item.id === queryId);
    if (index < 0) return;
    const [removed] = queries.splice(index, 1);
    void releaseResultTabs(workspaceId, removed.resultTabs);
    if (!queries.length) queries.push(createQuery("Query 1"));
    if (activeQueryId === queryId) activateQuery(queries[Math.min(index, queries.length - 1)]);
    else { persistQueries(); renderQueryTabs(); }
  }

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

  async function refreshLibrary(expectedWorkspaceId = workspaceId, expectedGeneration = generation) {
    const current = workspace();
    if (!queryTabs || current?.id !== expectedWorkspaceId || !available(current)) return;
    libraryLoading = true;
    libraryError = null;
    renderQueryDrawer();
    try {
      const [saved, history] = await Promise.all([
        api.listConsoleSavedQueries(expectedWorkspaceId),
        api.listConsoleHistory(expectedWorkspaceId, { limit: 10 }),
      ]);
      if (workspaceId !== expectedWorkspaceId || generation !== expectedGeneration) return;
      savedQueryItems = saved;
      historyItems = history.map(historyItem);
      hydrateStarterQueries();
    } catch (error) {
      if (workspaceId !== expectedWorkspaceId || generation !== expectedGeneration) return;
      libraryError = error;
      onError(error);
    } finally {
      if (workspaceId === expectedWorkspaceId && generation === expectedGeneration) {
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
      removeButton.disabled = libraryBusy;
      removeButton.addEventListener("click", () => removeSavedQuery(item));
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
    if (!workspaceId || libraryBusy) return;
    const removingWorkspace = workspaceId;
    libraryBusy = true;
    renderQueryDrawer();
    try {
      await api.deleteConsoleSavedQuery(removingWorkspace, item.id, item.revision);
      if (workspaceId !== removingWorkspace) return;
      savedQueryItems = savedQueryItems.filter(saved => saved.id !== item.id);
      showToast(`Deleted saved query ${item.name}.`);
    } catch (error) {
      onError(error);
      if (error instanceof ApiError && error.status === 409) {
        await refreshLibrary(removingWorkspace, generation);
      }
    } finally {
      libraryBusy = false;
      renderQueryDrawer();
    }
  }

  function openStoredQuery(item) {
    if (!activeQuery() || busy || operationActive()) return;
    captureDraft();
    const existing = queries.find(query => query.sql === item.sql);
    const query = existing || createQuery(tabName(queries, item.name), item.sql);
    if (!existing) queries.push(query);
    openQueryInEditor(query);
  }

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

  function showFailureTab({ meta, title, message, mark = "QUERY ERROR", cancelled = false }) {
    const query = activeQuery();
    const tab = {
      id: browserIdentifier("rtab"),
      label: tabName(query.resultTabs, cancelled ? "Cancelled" : "Error", null, true),
      kind: "error", info: runInfo, cancelled, meta, mark, title, message,
    };
    query.resultTabs.push(tab);
    query.activeResultTabId = tab.id;
    renderResults();
  }

  function renderFailure({ status, errorStatementIndex, errorMessage }) {
    const cancelled = status === "cancelled";
    const uncertain = status === "uncertain" || status === "partial_committed";
    const statement = Number.isInteger(errorStatementIndex) ? `Statement ${errorStatementIndex + 1}. ` : "";
    showFailureTab({
      cancelled,
      meta: cancelled ? "Cancelled" : uncertain ? "Review outcome" : "Query failed",
      mark: cancelled ? "CANCELLED" : uncertain ? "CHECK TRANSACTION" : "QUERY ERROR",
      title: cancelled ? "Execution cancelled" : uncertain ? "Verify the outcome before retrying" : "PostgreSQL rejected the query",
      message: `${statement}${errorMessage || "The query did not produce a retained result."}`,
    });
  }

  function displayResult(tab) {
    const columns = tab.page?.columns?.length;
    const shape = columns ? ` · ${columns} column${columns === 1 ? "" : "s"}` : "";
    setResultsSummary(tab.kind === "error" ? tab.meta : `Statement ${tab.summary.statementIndex + 1}${shape}`);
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
    settings = response;
    return response;
  }

  // The main console and inspector share this preference and component. It only
  // sizes future result pages; it never unlocks writes or changes retained pages.
  if (api.updateConsoleSettings) {
    const preferences = element("details", { className: "sql-console-preferences" });
    preferences.append(element("summary", { text: "Result preferences" }));
    const pageSize = element("input", { type: "number", attrs: { min: "1", step: "1", required: "", "aria-label": "Rows per page" } });
    const save = createIconButton({ icon: "save", label: "Save result preferences", tooltip: "Save result preferences", className: "compact" });
    save.type = "submit";
    const feedback = element("small", { attrs: { role: "status" } });
    const form = element("form", { className: "sql-console-preferences-form" }, [
      element("label", {}, ["Rows per page", pageSize]), save,
      element("small", { text: "Sets read-only page size and write-session preview size. Use COPY for full write-session output." }), feedback,
    ]);
    preferences.append(form);
    diagnostics.append(preferences);
    let preferenceRevision = null;
    let savingPreferences = false;
    async function reloadPreferences() {
      save.disabled = true;
      feedback.textContent = "Loading…";
      try {
        const current = await api.getConsoleSettings();
        preferenceRevision = current.revision;
        pageSize.value = current.rowPageSize;
        pageSize.max = current.maximumRowPageSize;
        feedback.textContent = `Administrator maximum: ${current.maximumRowPageSize} rows per page.`;
        save.disabled = false;
      } catch (error) {
        feedback.textContent = error.message;
      }
    }
    preferences.addEventListener("toggle", () => {
      if (preferences.open && !savingPreferences) void reloadPreferences();
    });
    form.addEventListener("submit", async event => {
      event.preventDefault();
      if (savingPreferences || save.disabled || !form.reportValidity()) return;
      savingPreferences = true;
      save.disabled = true;
      try {
        settings = await api.updateConsoleSettings({ expectedRevision: preferenceRevision, rowPageSize: Number(pageSize.value) });
        preferenceRevision = settings.revision;
        feedback.textContent = "Saved for future queries. Existing results and transactions are unchanged.";
      } catch (error) {
        if (error.code === "console_settings_changed") {
          await reloadPreferences();
          feedback.textContent = "Preferences changed elsewhere. Current values loaded; review and save again.";
        } else feedback.textContent = error.message;
      } finally {
        savingPreferences = false;
        save.disabled = false;
      }
    });
  }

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
    storeValue(
      consoleStorageKey(current.id, "raw-session-id"),
      sessionOpen(transaction) ? transaction.id : null,
    );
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

      // Only the poll consumes a terminal receipt. A Stop response is an
      // acknowledgement, and a late activity sample may still say reserved.
      busy = true;
      if (receipt.sessionId) void refreshOpenTransactions();
      const count = receipt.completedStatements ?? receipt.completedStatementIndexes?.length;
      const outcome = [
        count == null ? null : `${count} statement${count === 1 ? "" : "s"} completed`,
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
        finishElapsed(receipt.status === "cancelled" ? "Cancelled after" : "Failed after");
        renderFailure(receipt);
      }
      if (queryDrawer && !queryDrawer.hidden) void refreshLibrary(current.id, runGeneration);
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
    storeValue(consoleStorageKey(current.id, "raw-session-id"), transaction.id);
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

  async function submitTransaction(current, policy, source, runGeneration, explain = null, commitMode = selectedCommitMode()) {
    const session = await ensureTransaction(current, policy, runGeneration);
    if (!session || runGeneration !== generation) return false;
    return explain === null
      ? await api.runRawSql(current.id, session.id, source, commitMode)
      : await api.explainRawSql(current.id, session.id, source, explain, commitMode);
  }

  async function run(all = false, explain = null, controlSql = null) {
    const current = workspace();
    const source = controlSql ?? selectedSource(all);
    if (!available(current) || busy || operationActive() || !source) return;
    if (sessionUncertain(transaction)) return reconcileSession();
    toggleQueryDrawer(false);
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
        submitted = await submitTransaction(current, policy, source, runGeneration, explain, controlSql ? "manual" : selectedCommitMode());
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
      if (error instanceof ApiError && error.code === "console_settings_changed") settings = null;
      busy = false;
      execution = null;
      finishElapsed("Could not start after");
      finishActivity("failed", error.message);
      showFailureTab({ meta: "Could not start", title: "Query could not start", message: error.message });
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
      else await api.cancelConsoleExecution(current.id, id);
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
    if (tab !== selectedTab(activeQuery()) || tab.resultSet.cancellation) return;
    if (tab?.rawSessionId && tab.page) {
      downloadArtifact("displayed-result.csv", new Blob([rawResultCsv(tab.page)], { type: "text/csv" }));
      return;
    }
    if (!current || !tab?.executionId || !tab?.summary?.id || busy || operationActive()) return;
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
      storeValue(consoleStorageKey(previousWorkspaceId, "raw-session-id"), null);
    } catch (error) {
      onError(error);
    }
  }

  async function restoreTransaction(current, expectedGeneration) {
    if (!supportsWrite || !available(current)) return;
    const transactionId = storedValue(consoleStorageKey(current.id, "raw-session-id"));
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
        storeValue(consoleStorageKey(current.id, "raw-session-id"), null);
      }
    } catch (error) {
      if (expectedGeneration !== generation) return;
      storeValue(consoleStorageKey(current.id, "raw-session-id"), null);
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
        storeValue(consoleStorageKey(workspaceId, "raw-session-id"), null);
        mode = next;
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
      flushDraft();
      toggleQueryDrawer(false);
      const previousWorkspaceId = workspaceId;
      const previousExecution = execution;
      const previousTransaction = transaction;
      const previousQueries = queries;
      generation += 1;
      stopPolling();
      workspaceId = nextId;
      consoleIdentifier = nextId && supportsWrite
        ? consoleIdForWorkspace(nextId)
        : newConsoleId();
      if (queryTabs) {
        if (!previousWorkspaceId) leaveUnassignedEditor();
        if (nextId) loadBrowserWorkspace(nextId);
        else {
          starterHydrationPending = false;
          queries = unassignedQueries;
          activeQueryId = queries.find(query => query.id === unassignedActiveId)?.id ?? queries[0]?.id ?? null;
          draft.value = activeQuery()?.sql ?? "";
          renderQueryTabs();
          renderQueryDrawer();
        }
      } else {
        queries = nextId
          ? [createQuery("Query", draft.value)]
          : [];
        activeQueryId = queries[0]?.id || null;
      }
      execution = null;
      operationExecutionId = null;
      comparisonPlan = null;
      transaction = null;
      busy = false;
      mode = "managed_read";
      if (executionActive(previousExecution)) void releaseExecution(previousWorkspaceId, previousExecution);
      void Promise.all(previousQueries.map(query => releaseResultTabs(previousWorkspaceId, query.resultTabs)));
      void rollbackAbandonedTransaction(previousWorkspaceId, previousTransaction);
      renderIdle();
      if (current) void restoreTransaction(current, generation);
      void refreshOpenTransactions();
    }
    updateControls();
  }

  function clearDraft() {
    if (!draft.value) {
      if (starterHydrationPending) persistQueries();
      return false;
    }
    draft.value = "";
    persistDraft();
    updateControls();
    return true;
  }

  function setDraft(value) {
    draft.value = value;
    persistDraft();
    updateControls();
  }

  function toggleQueryDrawer(force = null) {
    if (!queryDrawer) return;
    const open = force === null ? queryDrawer.hidden : Boolean(force);
    queryDrawer.hidden = !open;
    queryDrawerToggle?.setAttribute("aria-expanded", String(open));
    if (open) {
      libraryFilter.value = "";
      void refreshLibrary(workspaceId, generation);
      queryDrawerClose.focus();
    }
  }

  function currentSaveReview(review) {
    return review && review === saveReview && saveDialog.open
      && review.workspaceId === workspace()?.id && review.generation === generation
      && review.query === activeQuery() && review.sql === draft.value;
  }

  function dismissSaveReview() {
    saveReview = null;
    if (saveDialog?.open) saveDialog.close();
  }

  function openSaveDialog() {
    const query = activeQuery();
    if (!saveDialog || !available() || !query || !draft.value.trim() || busy || operationActive()) return;
    const review = { workspaceId, generation, query, sql: draft.value, saving: false };
    saveReview = review;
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
    if (!name || libraryBusy || review.saving) return;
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
    for (const query of queries) void releaseResultTabs(workspaceId, query.resultTabs);
    queries = [createQuery("Query 1", value)];
    activeQueryId = queries[0].id;
    draft.value = value;
    persistDraft();
    if (executionActive(previousExecution)) void releaseExecution(workspaceId, previousExecution);
    void rollbackAbandonedTransaction(workspaceId, previousTransaction);
    renderIdle();
    renderQueryTabs();
    updateControls();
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
  queryDrawerToggle?.addEventListener("click", () => toggleQueryDrawer());
  function dismissDrawer() {
    toggleQueryDrawer(false);
    queryDrawerToggle.focus();
  }
  queryDrawerClose?.addEventListener("click", dismissDrawer);
  queryDrawer?.addEventListener("keydown", event => {
    if (event.key === "Escape") { event.preventDefault(); dismissDrawer(); }
  });
  saveQueryButton?.addEventListener("click", openSaveDialog);
  saveDialog?.addEventListener("close", () => { if (!saveDialog.open) saveReview = null; });
  saveForm?.addEventListener("submit", event => void saveCurrentQuery(event));
  results.tabIndex = 0;
  for (const eventName of ["select", "selectionchange"]) {
    draft.addEventListener(eventName, updateEditor);
  }
  draft.addEventListener("input", event => {
    if (saveReview) dismissSaveReview();
    starterHydrationPending = false;
    if (!workspaceId) captureDraft();
    else if (queryTabs) {
      activeQuery().sql = draft.value;
      draftTimer ??= setTimeout(flushDraft, 250);
    } else persistDraft();
    updateEditor(event);
  });
  draft.addEventListener("keydown", event => {
    if (event.isComposing || event.key !== "Enter" || (!event.ctrlKey && !event.metaKey)) return;
    event.preventDefault();
    void run(event.shiftKey);
  });
  receiveLinkedDraft(initialDraft);
  updateControls();

  return Object.freeze({
    receiveLinkedDraft,
    syncWorkspace,
    clearDraft,
    setDraft,
    reset,
    addQuery,
    run: () => run(false),
    runAll: () => run(true),
    cancel,
    hasOpenTransaction: () => transactionOpen(transaction) || sessionUncertain(transaction),
  });
}
