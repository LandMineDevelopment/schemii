import { api } from "./api.js";
import { element } from "#common/dom.js";
import { requestJson } from "#common/http.js";
import { confirmAction } from "#common/confirmation.js";
import { createIconButton, createIconElement } from "#common/ui.js";
import { formatElapsed } from "#common/elapsed-time.js";

const isOpen = session => ["intrans", "inerror"].includes(session.transactionStatus) || (session.status === "running" && Boolean(session.transactionStartedAt));

export function createTransactionBar({ transactionBar, transactionStatus, commitButton, rollbackButton, onChange, onBegin }) {
  const beginButton = createIconButton({ icon: "begin", label: "Begin", tooltip: "Begin transaction", className: "compact" });
  const autoCommit = element("input", { type: "checkbox", attrs: { "aria-label": "Auto-commit" } });
  const commitTiming = element("select", { attrs: { "aria-label": "Auto-commit timing" } }, [
    element("option", { text: "Each statement", attrs: { value: "each_statement" } }),
    element("option", { text: "Whole run", attrs: { value: "whole_run" } }),
  ]);
  const commitChoice = element("div", { className: "sql-commit-choice" }, [element("label", {}, [autoCommit, "Auto-commit"]), commitTiming]);
  transactionBar?.querySelector(".sql-transaction-controls")?.append(commitChoice, beginButton, rollbackButton, commitButton);
  autoCommit.onchange = commitTiming.onchange = onChange;
  beginButton.onclick = onBegin;
  const selectedCommitMode = () => autoCommit.checked ? commitTiming.value : "manual";

  function render({ transaction, isWrite, busy, open, uncertain }) {
    if (transactionBar) {
      transactionBar.hidden = !isWrite;
      transactionBar.dataset.state = transaction?.transactionStatus || "idle";
    }

    commitButton.hidden = !isWrite;
    rollbackButton.hidden = !isWrite;
    beginButton.hidden = !isWrite;
    commitButton.disabled = busy || uncertain || !open || transaction?.transactionStatus === "inerror";
    rollbackButton.disabled = busy || uncertain || !open;
    beginButton.disabled = busy || open || uncertain;
    autoCommit.disabled = busy || open || uncertain;
    commitTiming.disabled = busy || open || uncertain || !autoCommit.checked;
    if (!isWrite) transactionStatus.textContent = "Read-only · database changes are not permitted";
    else if (transaction?.status === "running" && transaction.transactionStartedAt) {
      transactionStatus.textContent = "Transaction open · statement running";
    } else if (transaction?.transactionStatus === "inerror") {
      transactionStatus.textContent = "Transaction aborted · use ROLLBACK or ROLLBACK TO SAVEPOINT";
    } else if (transaction?.transactionStatus === "intrans") {
      transactionStatus.textContent = "Transaction open · changes uncommitted";
    } else if (uncertain) {
      transactionStatus.textContent = "Session status unconfirmed · check the session before continuing";
    } else transactionStatus.textContent = autoCommit.checked
      ? `No transaction open · auto-commit ${commitTiming.value === "whole_run" ? "after the whole run" : "after each statement"}`
      : "No transaction open · next Run starts a transaction";
    transactionStatus.dataset.compact = transaction?.transactionStatus === "inerror" ? "Aborted"
      : transaction?.status === "running" ? "Running" : open ? "Uncommitted"
      : transaction?.transactionStatus === "unknown" ? "Unknown" : "Idle";
    transactionStatus.title = `${transactionStatus.textContent}${transaction?.idleTimeoutSeconds ? ` · Idle sessions close after ${transaction.idleTimeoutSeconds / 60} minutes; uncommitted changes roll back.` : ""}`;
  }
  function destroy() {
    beginButton.remove();
    commitChoice.remove();
  }
  return { render, selectedCommitMode, destroy };
}

export function createTransactionControl({ api, workspace, sessionId, onChange, getSignal }) {
  const button = createIconButton({ icon: "transactions", label: "Open transactions", className: "compact" });
  const badge = element("span", { className: "sql-transaction-count", hidden: true, attrs: { "aria-hidden": "true" } });
  button.append(badge);
  let request = 0;
  function display(count) {
    const text = count === null ? "?" : count ? String(count) : "";
    badge.textContent = text;
    badge.hidden = !text;
    button.dataset.uiTooltip = text ? `Open transactions (${text})` : "Open transactions";
    button.setAttribute("aria-label", button.dataset.uiTooltip);
    button.classList.toggle("has-open-transactions", count > 0);
  }
  async function refresh() {
    const pending = ++request, id = workspace()?.id;
    if (!id || !api.listRawSessions) return display(0);
    try {
      const result = await api.listRawSessions(id, { signal: getSignal() });
      if (request === pending && workspace()?.id === id) display(result.unavailable ? null : result.sessions.filter(isOpen).length);
    } catch {
      if (request === pending && workspace()?.id === id) display(null);
    }
  }
  button.onclick = () => {
    const id = workspace()?.id;
    if (!id) return;
    return openConsoleTransactions({
      workspaceId: id, currentSessionId: sessionId(), onChange, signal: getSignal(),
      onCount(count) {
        if (workspace()?.id !== id) return;
        ++request;
        display(count);
      },
    });
  };
  return { button, refresh };
}

function transactionButton(label, icon) {
  const button = element("button", { type: "button", className: "ui-button", text: label });
  const glyph = createIconElement(icon);
  glyph.classList.add("ui-leading-icon");
  button.prepend(glyph);
  return button;
}

const eligible = (session, action) => session.status === "open" &&
  (session.transactionStatus === "intrans" || (session.transactionStatus === "inerror" && action === "ROLLBACK"));

/** Transaction controls act on a reviewed session revision, never on row guesses. */
export function openConsoleTransactions({ workspaceId, currentSessionId, onChange = () => {}, onCount = () => {}, signal }) {
  const base = `/api/v1/schemii/workspaces/${encodeURIComponent(workspaceId)}/console/sessions`;
  const previousFocus = document.activeElement;
  const dialog = element("dialog", { className: "ui-dialog console-transactions-dialog", attrs: { "aria-label": "Open transactions" } });
  const list = element("div", { className: "console-transactions-list" });
  const status = element("p", { text: "Loading transactions…", attrs: { role: "status" } });
  const connectionError = element("p", { attrs: { role: "alert" } });
  const error = element("p", { attrs: { role: "alert" } });
  const close = element("button", { type: "button", className: "ui-button", text: "Close" });
  const refresh = element("button", { type: "button", className: "ui-button", text: "Refresh" });
  const commitAll = transactionButton("Commit all", "check");
  const rollbackAll = transactionButton("Roll back all", "undo");
  dialog.append(element("header", { className: "ui-dialog__head" }, [element("h2", { text: "Open transactions" })]),
    element("div", { className: "console-transactions-body" }, [
      element("p", { text: "Your console transactions in this workspace, including other tabs. Each transaction commits or rolls back as a whole." }),
      status, connectionError, list, error,
    ]), element("footer", { className: "ui-dialog__actions" }, [
      element("div", {}, [rollbackAll, commitAll]), element("div", {}, [refresh, close]),
    ]));
  let sessions = [], unavailable = 0, busy = false, disposed = false, timer, requestGeneration = 0, renderKey = null;
  let resolveClosed;
  const closed = new Promise(resolve => { resolveClosed = resolve; });
  function controls() {
    const focused = document.activeElement;
    const blocked = busy || unavailable > 0 || !sessions.length;
    commitAll.disabled = blocked || !sessions.every(item => eligible(item, "COMMIT"));
    rollbackAll.disabled = blocked || !sessions.every(item => eligible(item, "ROLLBACK"));
    refresh.disabled = close.disabled = busy;
    if (!busy && (focused === commitAll || focused === rollbackAll) && focused.disabled) refresh.focus();
  }
  async function runAction(action, selected) {
    if (disposed || busy || !selected.length || !selected.every(item => sessions.includes(item) && eligible(item, action))) return;
    busy = true; clearTimeout(timer); controls();
    try {
      await confirmAction({ signal, title: selected.length > 1 ? `${action === "COMMIT" ? "Commit" : "Roll back"} all transactions?` : `${action === "COMMIT" ? "Commit" : "Roll back"} transaction?`,
        message: `${action === "COMMIT" ? "Commit" : "Discard"} the uncommitted changes in ${selected.length} transaction${selected.length === 1 ? "" : "s"}?`,
        details: selected.length > 1 ? "Each transaction is handled separately. If one fails or changes while you review it, the others may already be finished; review the outcome below." : "This applies to the entire transaction, including statements run from another tab. A changed transaction requires a fresh review.",
        confirmLabel: action === "COMMIT" ? "Commit" : "Roll back", busyLabel: "Working…",
        onConfirm: async () => {
          const failures = [];
          for (const session of selected) {
            if (disposed || signal?.aborted) return;
            try {
              const receipt = await requestJson(`${base}/${session.id}/executions`, { method: "POST", body: { sql: action, commitMode: "manual", expectedRevision: session.revision } });
              let execution = receipt;
              const deadline = Date.now() + 15000;
              while (["reserved", "running"].includes(execution.status)) {
                if (Date.now() > deadline) throw new Error("Still running. Refresh to check the outcome; do not submit it again.");
                await new Promise(resolve => setTimeout(resolve, 250));
                if (disposed || signal?.aborted) return;
                execution = await requestJson(`${base}/${session.id}/executions/${receipt.id}`);
              }
              if (execution.status !== "succeeded") throw new Error(execution.errorMessage || execution.status);
            } catch (failure) { failures.push(`Session ${session.backendPid ?? session.id}: ${failure.message}`); }
          }
          if (disposed || signal?.aborted) return;
          await onChange();
          error.textContent = failures.join("\n");
        } });
    } finally {
      busy = false;
      sessions = [];
      renderKey = null;
      list.replaceChildren();
      controls();
      if (!disposed && !signal?.aborted) { refresh.focus(); await load(); }
    }
  }
  function render(key) {
    status.textContent = unavailable ? `${sessions.length} confirmed open · ${unavailable} session${unavailable === 1 ? "" : "s"} unavailable`
      : sessions.length ? `${sessions.length} open transaction${sessions.length === 1 ? "" : "s"}` : "No open transactions.";
    if (key !== renderKey) {
      if (list.contains(document.activeElement)) refresh.focus();
      renderKey = key; list.replaceChildren();
      for (const session of sessions) {
        const article = element("article", { dataset: { sessionId: session.id } });
        const title = element("strong", { text: `${session.id === currentSessionId ? "This console" : "Another console"} · Session ${session.backendPid ?? session.id}` });
        const state = element("p", { text: session.status === "running" ? "Statement running · wait or use Stop in its console" : session.transactionStatus === "inerror" ? "Aborted · roll back, or recover using a savepoint in its console" : "Changes uncommitted" });
        const age = element("span", { dataset: { startedAt: session.transactionStartedAt || "" } });
        const expiry = element("p", { dataset: { expiresAt: session.expiresAt || "" } });
        const sql = element("details", {}, [element("summary", { text: "SQL run in this transaction" })]);
        sql.append(element("p", { text: "This is statement history, not a row-by-row change preview. Savepoint and rollback commands can change which work remains pending." }));
        const statements = session.pendingStatements || [];
        for (const statement of statements) sql.append(element("pre", { text: typeof statement === "string" ? statement : statement.sql }));
        if (!statements.length) sql.append(element("p", { text: "No statement history available." }));
        if (session.pendingStatementsTruncated) sql.append(element("p", { text: "Earlier statement history was omitted to keep this view bounded." }));
        const commit = transactionButton("Commit", "check");
        const rollback = transactionButton("Roll back", "undo");
        commit.disabled = !eligible(session, "COMMIT");
        rollback.disabled = !eligible(session, "ROLLBACK");
        commit.onclick = () => void runAction("COMMIT", [session]);
        rollback.onclick = () => void runAction("ROLLBACK", [session]);
        article.append(title, state, age, expiry, sql, element("div", { className: "query-plan-actions" }, [rollback, commit]));
        list.append(article);
      }
    }
    for (const node of list.querySelectorAll("[data-started-at]")) {
      const started = Date.parse(node.dataset.startedAt);
      node.textContent = Number.isFinite(started) ? `Open for ${formatElapsed(Date.now() - started)}` : "";
    }
    for (const node of list.querySelectorAll("[data-expires-at]")) {
      const expires = Date.parse(node.dataset.expiresAt);
      node.textContent = Number.isFinite(expires)
        ? `Idle session closes in ${formatElapsed(Math.max(0, expires - Date.now()))}; uncommitted changes then roll back.` : "";
    }
    controls();
  }
  async function load() {
    clearTimeout(timer);
    if (disposed || busy) return;
    const generation = ++requestGeneration;
    try {
      const result = await api.listRawSessions(workspaceId, { signal });
      if (disposed || busy || generation !== requestGeneration) return;
      unavailable = result.unavailable ?? 0;
      connectionError.textContent = unavailable ? "Showing verified transactions only. Refresh to check the other sessions." : "";
      const next = result.sessions.filter(isOpen);
      const key = JSON.stringify(next.map(session => [session.id, session.revision, session.status, session.transactionStatus, session.expiresAt]));
      if (key !== renderKey) sessions = next;
      onCount(unavailable ? null : next.length);
      render(key);
    } catch (failure) {
      if (disposed || busy || generation !== requestGeneration) return;
      sessions = [];
      renderKey = null;
      if (list.contains(document.activeElement)) refresh.focus();
      list.replaceChildren();
      status.textContent = "Transaction list unavailable.";
      connectionError.textContent = `${failure.message} Use Refresh to reconnect.`;
      onCount(null);
      controls();
    } finally { if (!disposed && !busy && generation === requestGeneration) timer = setTimeout(load, 1500); }
  }
  commitAll.onclick = () => { if (!commitAll.disabled) void runAction("COMMIT", [...sessions]); };
  rollbackAll.onclick = () => { if (!rollbackAll.disabled) void runAction("ROLLBACK", [...sessions]); };
  refresh.onclick = load;
  close.onclick = () => dialog.close();
  signal?.addEventListener("abort", close.onclick, { once: true });
  dialog.addEventListener("cancel", event => { if (busy) event.preventDefault(); });
  dialog.addEventListener("close", () => {
    signal?.removeEventListener("abort", close.onclick);
    disposed = true;
    clearTimeout(timer);
    dialog.remove();
    if (previousFocus?.isConnected && !signal?.aborted) previousFocus.focus();
    resolveClosed();
  }, { once: true });
  controls();
  document.body.append(dialog); dialog.showModal(); refresh.focus(); void load();
  return closed;
}
