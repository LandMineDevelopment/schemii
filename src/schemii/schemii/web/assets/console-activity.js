import { element } from "#common/dom.js";
import { createElapsedTimer, formatElapsed, timeoutText } from "#common/elapsed-time.js";
import { consoleProgress } from "./console-editor.js";
import { createResultPreferences } from "./console-preferences.js";
import { pageErrorPhase } from "./console-paging.js";

const TERMINAL_EXECUTION_STATUSES = new Set(["succeeded", "failed", "cancelled", "uncertain", "partial_committed"]);

export function formatConsoleActivitySummary(activity, execution = null, runningElapsedMs = null) {
  const terminal = TERMINAL_EXECUTION_STATUSES.has(execution?.status);
  const phase = terminal || execution?.sessionId ? execution.status : activity.phase ?? execution?.status ?? activity.status;
  const elapsedMs = terminal ? execution.elapsedMs ?? activity.elapsedMs
    : execution?.sessionId ? runningElapsedMs : activity.elapsedMs;
  const duration = Number.isFinite(elapsedMs) && elapsedMs >= 0 ? formatElapsed(elapsedMs) : null;
  return [phase, duration, "Query activity"].filter(Boolean).join(" · ");
}

export function executionActive(execution) {
  return Boolean(execution && !TERMINAL_EXECUTION_STATUSES.has(execution.status));
}

export function createConsoleActivity({ api, results, resultsSummary }) {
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

  if (api.updateConsoleSettings) diagnostics.append(createResultPreferences(api));

  for (const detail of diagnostics.children) {
    detail.addEventListener("toggle", () => {
      if (detail.open) for (const other of diagnostics.children) if (other !== detail) other.open = false;
    });
  }

  function start() {
    runInfo = {};
    elapsedLabel = "Elapsed";
    elapsedDisplay.hidden = false;
    elapsedTimer.start();
  }

  function reset() {
    elapsedTimer.stop();
    runInfo = null;
    displayInfo(null);
  }

  function finishElapsed(label) {
    elapsedLabel = label;
    elapsedTimer.stop();
    runInfo.duration = elapsedDisplay.textContent;
  }

  // The current attempt owns submission, polling and terminal status. Retained
  // tabs reference that receipt, but fetching a page never mutates it.
  function finishActivity(phase, details) {
    runInfo.phase = phase;
    runInfo.details = details;
    displayInfo(runInfo);
  }

  function displayTabInfo(tab) {
    displayInfo(tab?.info, tab?.pageError ?? tab?.pagingError ?? tab?.resultSet?.cancellation);
  }

  function waiting(phase) {
    activityPanel.hidden = false;
    activitySummary.textContent = formatConsoleActivitySummary({ phase });
    activityPanel.dataset.phase = phase;
    activityBody.textContent = "";
  }

  function sample(activity, currentExecution) {
    activityPanel.dataset.phase = currentExecution?.sessionId ? currentExecution.status : activity.phase;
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
  }

  function unavailable(error) {
    activityBody.textContent = `Live monitoring unavailable: ${error.message}. Query execution is independent of monitoring.`;
  }

  function destroy() {
    reset();
    diagnostics.remove();
    elapsedDisplay.remove();
  }

  return {
    start, reset, destroy, waiting, sample, unavailable, displayInfo, displayTabInfo, finishElapsed, finishActivity,
    get running() { return elapsedTimer.running; },
    get info() { return runInfo; },
  };
}
