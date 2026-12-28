import { ApiError } from "#common/http.js";
import { createIconButton } from "#common/ui.js";
import { rawSessionId, storeRawSessionId } from "./console-storage.js";
import { canStartCopy, openConsoleCopy, sessionSettled } from "./console-copy.js";
import { openBulkJobs } from "./bulk-jobs.js";
import { createTransactionBar, createTransactionControl } from "./console-transactions.js";

function transactionOpen(transaction) {
  return Boolean(transaction && ["intrans", "inerror"].includes(transaction.transactionStatus));
}

function sessionOpen(session) { return Boolean(session && session.status !== "closed"); }

function sessionGone(error) { return error instanceof ApiError && [404, 410].includes(error.status); }

function sessionUncertain(session) { return sessionOpen(session) && !sessionSettled(session); }

// Mounted only for the writable console. Raw session controls share the
// execution owner's lock but never replay a command to reconcile a session.
export function createConsoleSession({
  writeModeToggleButton, readModeButton, writeModeButton, transactionBar,
  transactionStatus, commitButton, rollbackButton, modeRoot, draft,
}, { api, target, runner, selectedSource, runControl, onUpload, confirm, updateControls, showToast, onError, signal }) {
  let transaction = null;
  let isWrite = false;
  let scope = new AbortController();
  const { getGeneration, locked, exclusive } = runner;
  const { button, refresh: refreshBadge } = createTransactionControl({
    api, workspace: target, sessionId: () => transaction?.id,
    getSignal: () => scope.signal,
    onChange: async () => {
      const expected = getGeneration();
      await refresh(target(), expected);
      if (getGeneration() === expected) updateControls();
    },
  });
  const bar = createTransactionBar({
    transactionBar, transactionStatus, commitButton, rollbackButton, onChange: updateControls,
    onBegin: () => { if (isWrite && !locked()) void runControl({ sql: "BEGIN" }); },
  });
  const bulkJobs = document.getElementById("bulk-jobs-tool");
  if (bulkJobs) bulkJobs.onclick = () => {
    if (!isWrite || locked() || !target()) return;
    openBulkJobs({ workspace: target(), consoleId: runner.consoleId, initialSql: selectedSource(), signal: scope.signal });
  };
  globalThis.addEventListener("focus", refreshBadge, { signal });
  const copyButton = createIconButton({ icon: "copy-file", label: "COPY file", tooltip: "Upload or download a COPY file", className: "compact" });
  copyButton.onclick = async () => {
    if (locked() || !isWrite || !target()) return;
    if (sessionUncertain(transaction)) return reconcile();
    const current = target(), sql = selectedSource(), generation = getGeneration();
    await exclusive(async owner => {
      const policy = await api.getConsoleSettings({ signal: scope.signal });
      if (owner !== getGeneration()) return;
      const session = await ensure(current, {
        consoleId: runner.consoleId, expectedWorkspaceRevision: current.revision, expectedSettingsRevision: policy.revision,
      }, owner);
      if (!session || owner !== getGeneration()) return;
      if (!canStartCopy(session)) {
        showToast("Check the write session and resolve any aborted transaction before using COPY.");
        return;
      }
      await openConsoleCopy({
        workspaceId: current.id, sessionId: session.id, sql, commitMode: bar.selectedCommitMode(),
        signal: scope.signal, onError,
        onUpload(receipt) {
          if (owner === getGeneration() && transaction?.id === session.id) onUpload(receipt);
        },
        onStatus(state) {
          if (owner !== getGeneration() || transaction?.id !== state.id) return;
          transaction = { ...transaction, ...state };
          updateControls();
        },
      });
    });
    if (generation !== getGeneration()) return;
    void refreshBadge();
    (copyButton.disabled ? draft : copyButton).focus();
  };

  function render() {
    const available = Boolean(target());
    const busy = locked();
    const uncertain = sessionUncertain(transaction);
    button.disabled = !available;
    if (bulkJobs) {
      bulkJobs.disabled = !isWrite || busy || !available;
      bulkJobs.dataset.uiTooltip = isWrite ? "Bulk jobs" : "Switch to Write to manage bulk jobs";
    }
    readModeButton?.classList.toggle("active", !isWrite);
    writeModeButton?.classList.toggle("active", isWrite);
    readModeButton?.setAttribute("aria-pressed", String(!isWrite));
    writeModeButton?.setAttribute("aria-pressed", String(isWrite));
    if (readModeButton) readModeButton.disabled = busy || !available;
    if (writeModeButton) writeModeButton.disabled = busy || !available;
    writeModeToggleButton.disabled = busy || !available;
    writeModeToggleButton.classList.toggle("active", isWrite);
    writeModeToggleButton.setAttribute("aria-pressed", String(isWrite));
    const label = isWrite ? "Read-only" : "Write";
    writeModeToggleButton.setAttribute("aria-label", label);
    writeModeToggleButton.dataset.uiTooltip = label;

    if (modeRoot) modeRoot.dataset.writeMode = String(isWrite);

    bar.render({ transaction, isWrite, busy, open: transactionOpen(transaction), uncertain });
  }

  async function refresh(current, expected) {
    if (!transaction?.id || !current || expected !== getGeneration()) return;
    const id = transaction.id;
    let next;
    try {
      next = await api.getRawSession(current.id, id, { signal: scope.signal });
    } catch (error) {
      if (!sessionGone(error)) throw error;
      next = null;
    }
    if (expected !== getGeneration() || transaction?.id !== id) return;
    transaction = next;
    storeRawSessionId(current.id, sessionOpen(transaction) ? transaction.id : null);
  }

  async function reconcile(onUnknown = null) {
    const expected = getGeneration();
    let failure;
    await exclusive(async owner => {
      try { await refresh(target(), owner); }
      catch (error) { failure = error; }
    });
    if (expected !== getGeneration()) return;
    const unknown = transaction?.status === "open" && transaction.transactionStatus === "unknown";
    if (onUnknown && (failure || unknown)) return onUnknown(transaction, failure);
    if (failure) return onError(failure);
    void refreshBadge();
    if (!sessionOpen(transaction)) {
      isWrite = false;
      updateControls();
      return showToast("The session ended. Verify the last transaction before repeating any work.");
    }
    showToast(sessionUncertain(transaction)
      ? "Session status is still unconfirmed. Check again before continuing."
      : "Session refreshed. Review the transaction before continuing.");
  }

  async function ensure(current, binding, owner) {
    if (sessionOpen(transaction)) return transaction;
    const session = await api.createRawSession(current.id, binding);
    if (owner !== getGeneration()) {
      await api.closeRawSession(current.id, session.id);
      return null;
    }
    transaction = session;
    storeRawSessionId(current.id, session.id);
    return transaction;
  }

  async function submit(current, binding, source, owner, explain, control, command) {
    const commitMode = control ? "manual" : bar.selectedCommitMode();
    // Finish only the reviewed session. Never reopen it after the settings read.
    const session = control?.reviewed ?? await ensure(current, binding, owner);
    command?.ensureActive();
    if (!session || owner !== getGeneration()) return null;
    try {
      return explain === null
        ? await api.runRawSql(current.id, session.id, source, commitMode, control?.revision, command)
        : await api.explainRawSql(current.id, session.id, source, explain, commitMode, command);
    } catch (error) {
      // A transport failure after dispatch cannot prove the write was rejected.
      const uncertain = !error.status || error.status === 408 || error.status >= 500 || error.code === "invalid_response";
      if ((uncertain || error.code === "console_session_changed") && owner === getGeneration() && transaction?.id === session.id) {
        transaction = { ...session, transactionStatus: "unknown" };
      }
      throw error;
    }
  }

  function requestFinish(action) {
    if (!transactionOpen(transaction) || locked()) return;
    const reviewed = transaction, generation = getGeneration();
    const revision = reviewed.revision;
    if (!Number.isSafeInteger(revision) || revision < 1) return reconcile();
    const finish = () => {
      if (!isWrite || locked() || generation !== getGeneration() || reviewed !== transaction) return;
      return runControl({ sql: action.toUpperCase(), reviewed, revision });
    };
    if (typeof confirm !== "function") return finish();
    const committing = action === "commit";
    confirm({
      title: committing ? "Commit write transaction" : "Roll back write transaction",
      message: committing
        ? "Make every change in this open transaction durable in PostgreSQL? This cannot be undone from the Console."
        : "Discard every uncommitted change in this open transaction?",
      label: committing ? "Commit" : "Roll back",
      tone: committing ? "primary" : "danger",
      callback: finish,
    });
  }

  function restore(current) {
    void refreshBadge();
    if (!target()) return;
    const id = rawSessionId(current.id);
    if (!/^raw_[0-9a-f]{32}$/.test(id || "")) return;
    return exclusive(async expected => {
      try {
        const restored = await api.getRawSession(current.id, id, { signal: scope.signal });
        if (expected !== getGeneration() || target()?.id !== current.id) return;
        transaction = restored;
        if (sessionOpen(restored)) {
          isWrite = true;
          showToast("PostgreSQL session restored for this tab.");
        } else storeRawSessionId(current.id, null);
      } catch (error) {
        if (expected !== getGeneration()) return;
        if (sessionGone(error)) {
          storeRawSessionId(current.id, null);
        } else {
          transaction = { id, status: "open", transactionStatus: "unknown" };
          isWrite = true;
          throw error;
        }
      }
    });
  }

  function setMode(next) {
    if (!target() || locked() || next === isWrite) return;
    if (next) { isWrite = true; updateControls(); return; }
    const expected = getGeneration(), session = transaction;
    const leave = (reviewed, detach = false) => {
      if (expected !== getGeneration() || reviewed !== transaction) return;
      return exclusive(async owner => {
        const id = target()?.id;
        if (!id) return;
        if (!detach && sessionOpen(reviewed)) {
          try { await api.closeRawSession(id, reviewed.id); }
          catch (error) {
            if (!sessionGone(error)) {
              if (owner === getGeneration()) transaction = { ...reviewed, transactionStatus: "unknown" };
              throw error;
            }
          }
        }
        if (owner !== getGeneration()) return;
        transaction = null;
        if (rawSessionId(id) === reviewed?.id) storeRawSessionId(id, null);
        isWrite = false;
        if (detach) {
          // The unreachable session still owns its original console reservation.
          runner.identify(id, { renew: true });
          showToast("Tab detached. Check the previous transaction outcome before repeating any work.");
        }
        void refreshBadge();
      });
    };
    if (sessionUncertain(session)) {
      // A connection change can prevent status reads while the owner can
      // still close the old session. Never infer that it is idle.
      if (typeof confirm !== "function") return reconcile();
      return reconcile((reviewed, failure) => {
        if (reviewed?.id !== session.id) return;
        if (failure?.code === "owner_unavailable") {
          return confirm({
            title: "Detach from the unavailable session?",
            message: "This only removes the session from this tab. The transaction may still be open. Verify its outcome before repeating any work.",
            label: "Detach this tab", callback: () => leave(reviewed, true),
          });
        }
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

  async function retire(id, { preserveSession = false } = {}) {
    const previous = transaction;
    scope.abort();
    scope = new AbortController();
    isWrite = false;
    transaction = null;
    if (preserveSession || !id || !sessionOpen(previous)) return;
    try {
      await api.closeRawSession(id, previous.id);
      if (rawSessionId(id) === previous.id) storeRawSessionId(id, null);
    } catch (error) {
      if (!signal.aborted) onError(error);
    }
  }

  readModeButton?.addEventListener("click", () => setMode(false), { signal });
  writeModeButton?.addEventListener("click", () => setMode(true), { signal });
  writeModeToggleButton.addEventListener("click", () => setMode(!isWrite), { signal });
  commitButton.addEventListener("click", () => requestFinish("commit"), { signal });
  rollbackButton.addEventListener("click", () => requestFinish("rollback"), { signal });
  signal.addEventListener("abort", () => {
    if (bulkJobs) bulkJobs.onclick = null;
    bar.destroy();
  }, { once: true });

  return {
    button, copyButton, render, refresh, refreshBadge, restore, retire, submit, reconcile,
    get explicit() { return isWrite; },
    get open() { return transactionOpen(transaction); },
    get uncertain() { return sessionUncertain(transaction); },
    get aborted() { return transaction?.transactionStatus === "inerror"; },
  };
}
