import { QueryControl, controlledDownload, receiptState, stopText } from "#common/query-control.js";
import { scheduleExecutionPoll } from "#common/query-execution.js";
import { consoleIdForWorkspace } from "./console-storage.js";
import { executionActive } from "./console-activity.js";
import { consoleProgress } from "./console-editor.js";
import { selectedTab } from "./console-tabs.js";

// All submission, status, cancellation and page activity belong to one
// console. The generation changes before any retired work can publish.
export function createConsoleRun({
  api, workspace, activeQuery, activity, showToast, onError, updateControls,
  renderStatus, renderFailure, openResults, checkPaging, refreshLibrary,
}) {
  let generation = 0;
  let consoleId = consoleIdForWorkspace(null);
  let execution = null;
  let busy = false;
  let cancelling = false, command = null, settingsRead = null;
  let operationExecutionId = null;
  let activityMonitor = null;
  let cancelPoll = null;
  let reads = new AbortController();
  let paused = false, deferredPoll = null;
  const { displayTabInfo } = activity;

  function operationActive() { return executionActive(execution) || Boolean(operationExecutionId || command); }

  const locked = () => paused || busy || operationActive();
  const getGeneration = () => generation;

  async function exclusive(action) {
    if (locked()) return;
    const owner = generation;
    busy = true;
    updateControls();
    try {
      return await action(owner);
    } catch (error) {
      if (owner === generation) onError(error);
    } finally {
      if (owner === generation) {
        busy = false;
        updateControls();
      }
    }
  }

  function stopMonitoring() {
    if (activityMonitor) {
      clearTimeout(activityMonitor.timer);
      activityMonitor.controller.abort();
      activityMonitor = null;
    }
  }

  function ownsActivity(watch) {
    return activityMonitor === watch && watch.generation === generation && watch.query === activeQuery();
  }

  function showsActivity(watch, tab) {
    return !watch?.exportWatch || tab?.executionId === watch.executionId;
  }

  async function monitor(watch) {
    if (paused || watch.pending || !api.getConsoleActivity || !ownsActivity(watch)) return;
    watch.pending = true;
    const { executionId, exportWatch, controller } = watch;
    const options = { signal: controller.signal };
    try {
      if (document.hidden) return;
      const sample = execution?.sessionId && execution.id === executionId
        ? await api.getRawActivity(workspace()?.id, execution.sessionId, options)
        : await api.getConsoleActivity(executionId, options);
      if (!ownsActivity(watch)) return;
      if (exportWatch && (sample.phase !== "exporting" || !showsActivity(watch, selectedTab(watch.query)))) return;
      const currentExecution = !exportWatch && execution?.id === executionId && !operationExecutionId ? execution : null;
      if (!exportWatch && !operationActive()) {
        displayTabInfo(selectedTab(activeQuery()));
        return;
      }
      activity.sample(sample, currentExecution);
    } catch (error) {
      if (!ownsActivity(watch)) return;
      if (!showsActivity(watch, selectedTab(watch.query))) return;
      activity.unavailable(error);
    } finally {
      watch.pending = false;
      if (!paused && ownsActivity(watch) && (operationActive() || exportWatch)) {
        watch.timer = setTimeout(() => monitor(watch), 750);
      }
    }
  }

  function startMonitoring(executionId, exportWatch = null) {
    stopMonitoring();
    const query = activeQuery();
    const info = exportWatch?.tab.info ?? query?.resultTabs.find(tab => tab.executionId === executionId)?.info;
    const watch = { generation, query, executionId, exportWatch, info, controller: new AbortController() };
    activityMonitor = watch;
    activity.waiting(exportWatch ? "exporting" : operationExecutionId ? "fetching" : execution.status);
    if (paused || !api.getConsoleActivity) return;
    if (exportWatch) void monitor(watch);
    else watch.timer = setTimeout(() => monitor(watch), 300);
  }

  async function watchExport(tab, path) {
    if (locked()) return;
    const control = command = new QueryControl();
    const current = () => control === command;
    operationExecutionId = tab.executionId;
    startMonitoring(tab.executionId, { tab });
    updateControls();
    try {
      const state = await controlledDownload(path, { signal: reads.signal, control, current });
      if (current() && !control.stopping) showToast(state === "completed"
        ? "Transfer finished. Check browser downloads." : "Download could not be confirmed. Check browser downloads.");
    } catch (error) {
      if (current()) onError(error);
    } finally {
      if (current()) {
        stopMonitoring();
        command = operationExecutionId = null;
        updateControls();
        displayTabInfo(selectedTab(activeQuery()));
      }
    }
  }

  function select(tab) {
    const pending = activityMonitor?.exportWatch;
    if (pending && !operationExecutionId && pending.tab !== tab) stopMonitoring();
    if (!operationActive() || !showsActivity(activityMonitor, tab)) displayTabInfo(tab);
    else if (pending) activity.displayInfo({ ...tab.info, phase: "exporting", serverMs: null, details: "" });
  }

  async function duringOperation(tab, callback) {
    const operationGeneration = generation;
    operationExecutionId = tab.executionId;
    updateControls();
    startMonitoring(tab.executionId);
    command = new QueryControl();
    try { return await callback(reads.signal, command); }
    finally {
      if (operationGeneration === generation) {
        stopMonitoring();
        command = operationExecutionId = null;
        updateControls();
        // The request can outlive its tab. Restore the visible receipt even
        // when the page itself must be discarded.
        const visible = selectedTab(activeQuery());
        if (visible !== tab) {
          displayTabInfo(visible);
          if (visible?.page?.nextCursor) checkPaging();
        }
      }
    }
  }

  // A bfcache return continues the same status read, never the SQL.
  function pause() {
    paused = true;
    if (cancelPoll) {
      cancelPoll();
      cancelPoll = null;
    }
    if (activityMonitor) clearTimeout(activityMonitor.timer);
  }

  function resume() {
    if (!paused) return;
    paused = false;
    if (deferredPoll) schedulePoll(...deferredPoll);
    if (activityMonitor) void monitor(activityMonitor);
    updateControls();
    checkPaging();
  }

  function schedulePoll(attempt, owner) {
    deferredPoll = [attempt, owner];
    if (paused) return;
    const cancel = scheduleExecutionPoll(attempt, () => {
      if (cancelPoll !== cancel) return;
      deferredPoll = cancelPoll = null;
      return poll(owner, attempt + 1);
    });
    cancelPoll = cancel;
  }

  async function poll(owner, attempt = 0) {
    const current = workspace();
    if (!current || owner.generation !== generation || !execution) return;
    const options = { signal: reads.signal };
    try {
      const receipt = execution.sessionId
        ? await api.getRawExecution(current.id, execution.sessionId, execution.id, options)
        : await api.getConsoleExecution(current.id, execution.id, options);
      if (owner.generation !== generation) return;
      if (owner.session) await owner.session.refresh(current, generation);
      if (owner.generation !== generation) return;
      const runInfo = activity.info;
      const changed = execution.status !== receipt.status;
      const reconnected = runInfo.phase === "unavailable";
      if (reconnected) {
        runInfo.phase = receipt.status;
        showToast("Reconnected to execution.");
      }
      execution = receipt;
      if (executionActive(receipt)) {
        if (changed || reconnected) renderStatus(receipt.status);
        schedulePoll(attempt, owner);
        return;
      }

      // Only the poll consumes a terminal receipt. Stop can also release retained pages.
      busy = true;
      if (receipt.sessionId) void owner.session?.refreshBadge();
      const outcome = [
        ...consoleProgress(receipt),
        receipt.transactionStatus ? `Transaction: ${receipt.transactionStatus}` : null,
        receipt.errorMessage,
      ].filter(Boolean).join(" · ") || receipt.status;
      runInfo.serverMs = receipt.elapsedMs;
      runInfo.notices = (receipt.notices || []).map(notice => typeof notice === "string" ? notice : notice.message || JSON.stringify(notice)).join("\n");
      stopMonitoring();
      activity.finishActivity(receipt.status, outcome);
      if (receipt.status === "succeeded" || (receipt.sessionId && receipt.results?.length)) {
        await openResults(receipt, owner.explain, owner.generation);
        if (owner.generation !== generation) return;
      }
      if (receipt.status !== "succeeded") {
        activity.finishElapsed(receipt.status === "cancelled" ? "Elapsed" : "Failed after");
        renderFailure(receipt);
      }
      refreshLibrary();
    } catch (error) {
      if (owner.generation !== generation) return;
      stopMonitoring();
      activity.finishActivity("unavailable", error.message);
      const reconnect = executionActive(execution) && (() => {
        if (owner.generation !== generation || activity.info.phase !== "unavailable") return;
        startMonitoring(execution.id);
        void poll(owner);
      });
      renderStatus("unavailable", error, reconnect);
      if (!reconnect) activity.finishElapsed("Stopped after");
      onError(error);
    } finally {
      if (owner.generation === generation) {
        busy = false;
        updateControls();
        checkPaging();
      }
    }
  }

  async function submit(current, source, explain, session, control) {
    reset();
    const owner = { generation, session, explain: explain === null ? null : { sql: source, analyze: explain } };
    activity.start();
    command = new QueryControl();
    busy = true;
    updateControls();
    renderStatus("submitting");
    try {
      settingsRead = new AbortController();
      const policy = await api.getConsoleSettings({ signal: settingsRead.signal });
      if (owner.generation !== generation) return;
      settingsRead = null;
      command?.ensureActive();
      const binding = { consoleId, expectedWorkspaceRevision: current.revision, expectedSettingsRevision: policy.revision };
      let submitted;
      if (session) {
        submitted = await session.submit(current, binding, source, generation, explain, control, command);
      } else if (owner.explain) {
        owner.explain.settings = policy;
        submitted = await api.explainConsoleQuery(current.id, { ...binding, sql: source, analyze: explain }, { control: command });
      } else {
        submitted = await api.createConsoleExecution(current.id, { ...binding, mode: "managed_read", statements: [source] }, { control: command });
      }
      if (owner.generation !== generation) {
        if (submitted) void releaseExecution(current.id, submitted);
        return;
      }
      execution = submitted;
      command = null;
      busy = false;
      startMonitoring(execution.id);
      renderStatus(execution.status);
      updateControls();
      schedulePoll(0, owner);
    } catch (error) {
      if (owner.generation !== generation) return;
      settingsRead = null;
      const stopping = command?.stopping;
      command = null;
      if (stopping) {
        const state = await stopping;
        if (owner.generation !== generation) return;
        error = new Error(stopText(state));
        if (state === "confirmed") {
          busy = false;
          execution = null;
          activity.finishElapsed("Elapsed");
          activity.finishActivity("cancelled", error.message);
          renderFailure({ status: "cancelled", errorMessage: error.message });
          updateControls();
          return;
        }
      }
      busy = false;
      execution = null;
      // A rejected revision needs a session refresh but never executed SQL.
      const uncertain = session?.uncertain && error.code !== "console_session_changed";
      activity.finishElapsed(uncertain ? "Elapsed" : "Could not start after");
      activity.finishActivity(uncertain ? "uncertain" : "failed", error.message);
      renderFailure({ status: uncertain ? "uncertain" : "not_started", errorCode: error.code, errorMessage: error.message });
      updateControls();
      onError(error);
    }
  }

  async function cancel() {
    const current = workspace();
    if (!current || !operationActive() || cancelling) return;
    const requestGeneration = generation;
    const id = operationExecutionId || execution?.id;
    const info = operationExecutionId ? activityMonitor?.info : activity.info;
    cancelling = true;
    updateControls();
    try {
      const local = command;
      const stop = local && (local.booking || !operationExecutionId) ? local.stop()
        : execution?.sessionId && execution.id === id ? api.cancelRawSession(current.id, execution.sessionId, id).then(receipt => receipt.state)
        : api.cancelConsoleExecution(current.id, id).then(receiptState);
      settingsRead?.abort();
      if (info) info.stopped = stop.then(state => state === "confirmed", () => false);
      showToast(stopText("requested"));
      const state = await stop;
      if (requestGeneration === generation && (!command || local === command)) {
        showToast(stopText(state));
        if (cancelPoll && execution?.id === id) {
          const owner = deferredPoll[1];
          cancelPoll();
          deferredPoll = cancelPoll = null;
          void poll(owner);
        }
      }
    } catch (error) {
      if (requestGeneration === generation) showToast(stopText("unconfirmed"));
    } finally {
      if (requestGeneration === generation) {
        cancelling = false;
        updateControls();
      }
    }
  }

  // If cancellation races a completed reservation, release its newly
  // delivered handles too. A stale execution must never replace the editor.
  async function releaseExecution(workspaceId, previous) {
    if (!workspaceId || previous.sessionId) return;
    try {
      const receipt = executionActive(previous)
        ? await api.cancelConsoleExecution(workspaceId, previous.id)
        : previous;
      await Promise.allSettled((receipt?.results ?? previous.results ?? []).map(summary =>
        api.closeConsoleResult(workspaceId, previous.id, summary.id)));
    } catch {
      // No longer attached. The server's retained-result lease bounds cleanup.
    }
  }

  function reset(previousId) {
    ++generation;
    if (command) void command.stop();
    command = null;
    settingsRead?.abort();
    settingsRead = null;
    reads.abort();
    reads = new AbortController();
    cancelPoll?.();
    deferredPoll = cancelPoll = null;
    stopMonitoring();
    activity.reset();
    if (executionActive(execution)) void releaseExecution(previousId, execution);
    execution = null;
    operationExecutionId = null;
    cancelling = busy = false;
  }

  return {
    locked, getGeneration, exclusive, submit, cancel, select, duringOperation, watchExport,
    reset, pause, resume,
    identify(id, options) { consoleId = consoleIdForWorkspace(id, options); },
    get consoleId() { return consoleId; },
    get busy() { return busy; },
    get active() { return operationActive(); },
    get cancelling() { return cancelling; },
    get phase() { return operationExecutionId ? "Fetching / exporting" : execution?.status === "reserved" ? "Queued" : "Running"; },
  };
}
