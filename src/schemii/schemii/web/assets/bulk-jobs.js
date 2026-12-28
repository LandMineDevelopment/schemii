import { element } from "#common/dom.js";
import { requestJson } from "#common/http.js";
import { confirmAction } from "#common/confirmation.js";
import { bulkSubmissions } from "./bulk-submissions.js";
import { formatElapsed } from "#common/elapsed-time.js";

/** Explicit batches, never guessed transaction boundaries in a pasted script. */
export function openBulkJobs({ workspace, consoleId, initialSql = "", signal }) {
  const base = `/api/v1/schemii/workspaces/${encodeURIComponent(workspace.id)}/console/bulk-jobs`;
  const submissions = bulkSubmissions(workspace, base, signal);
  const previousFocus = document.activeElement;
  const dialog = element("dialog", { className: "ui-dialog bulk-jobs-dialog", attrs: { "aria-label": "Bulk jobs" } });
  const error = element("p", { attrs: { role: "alert" } });
  const close = element("button", { type: "button", text: "Close", className: "ui-button" });
  const refresh = element("button", { type: "button", text: "Refresh jobs", className: "ui-button" });
  const recovery = element("p", { attrs: { role: "status" } });
  const check = element("button", { type: "button", text: "Check submission", className: "ui-button primary" });
  const name = element("input", { attrs: { "aria-label": "Job name", maxlength: "120", placeholder: "Load reporting table" } });
  const batches = element("div", { className: "bulk-job-batches" });
  const add = element("button", { type: "button", text: "Add batch", className: "ui-button" });
  const start = element("button", { type: "button", text: "Review & start", className: "ui-button" });
  const choices = element("select", { attrs: { "aria-label": "Saved bulk jobs" } });
  const progress = element("p", { attrs: { role: "status" } });
  const detail = element("div");
  const actions = element("div", { className: "query-plan-actions" });
  const editor = element("details", { attrs: { open: "" } }, [element("summary", { text: "New bulk job" }),
    element("p", { text: "Each batch commits separately. Earlier commits remain if a later batch fails or you stop the job. Use bounded INSERT, UPDATE or DELETE batches; do not include BEGIN, COMMIT or ROLLBACK." }),
    element("label", { text: "Job name" }, [name]), batches,
    element("div", { className: "query-plan-actions" }, [add, start])]);
  const body = element("div", { className: "bulk-jobs-body" }, [
    element("p", { text: `${workspace.database} · ${workspace.namespace}. Jobs continue when this dialog closes. Reopen it to check progress or resume.` }),
    recovery, check, editor, element("label", { text: "Saved jobs" }, [choices]), progress, detail, actions, error]);
  dialog.append(element("header", { className: "ui-dialog__head" }, [element("h2", { text: "Bulk jobs" })]), body,
    element("footer", { className: "ui-dialog__actions" }, [refresh, close]));
  let jobs = [], selected = null, polling = null, pending = false, disposed = false;
  let choiceKey = null;
  let selectedDocument = null, loadGeneration = 0;
  let renderedRevision = null, elapsedBase = 0, elapsedAt = performance.now(), active = false;
  let resolution = "";
  function updateRecovery() {
    let unresolved = false;
    try {
      unresolved = Boolean(submissions.pending());
      check.hidden = !unresolved;
      recovery.hidden = !unresolved && !resolution;
      const message = unresolved
        ? "Submission unconfirmed. Check it to find the saved job or close an unaccepted request. No SQL will be sent."
        : resolution;
      if (recovery.textContent !== message) recovery.textContent = message;
    } catch (failure) {
      unresolved = true;
      check.hidden = true;
      recovery.hidden = false;
      recovery.textContent = failure.message;
    }
    start.disabled = pending || unresolved;
    check.disabled = pending;
    choices.disabled = pending || !jobs.length;
    refresh.disabled = pending;
    for (const button of actions.querySelectorAll("button")) {
      button.disabled = pending || (unresolved && "needsReceipt" in button.dataset);
    }
  }
  function beginAction() {
    pending = true;
    clearTimeout(polling);
    ++loadGeneration;
    resolution = "";
    error.textContent = "";
    updateRecovery();
  }
  async function finishAction() {
    pending = false;
    renderedRevision = null;
    await load();
    if (dialog.open && (document.activeElement === document.body || document.activeElement === dialog)) {
      const next = check.hidden ? (choices.disabled ? refresh : choices) : check;
      next.focus();
    }
  }
  check.onclick = async () => {
    if (pending) return;
    beginAction();
    try {
      const result = await submissions.resolve();
      if (result.jobId) selected = result.jobId;
      error.textContent = "";
      resolution = result.message;
      if (result.jobId) editor.open = false;
    } catch (failure) {
      error.textContent = failure.message;
    } finally {
      await finishAction();
    }
  };
  const batchCount = (count, label = "") => count + label + (count === 1 ? " batch" : " batches");
  const ticking = setInterval(() => {
    const job = jobs.find(item => item.id === selected);
    if (job && renderedRevision) progress.textContent = `${job.status === "reconciliation_required" ? "Needs verification" : job.status} · ${job.completedBatches} / ${batchCount(job.totalBatches)} committed · Active time: ${formatElapsed(elapsedBase + (active ? performance.now() - elapsedAt : 0)).replace(" ", "\u00a0")}`;
  }, 100);
  function addBatch(sql = "") {
    const textarea = element("textarea", { attrs: { "aria-label": "Batch SQL", rows: "5", spellcheck: "false" } });
    textarea.value = sql;
    const remove = element("button", { type: "button", text: "Remove batch", className: "ui-button" });
    const field = element("fieldset", {}, [element("legend", { text: `Batch ${batches.children.length + 1}` }), textarea, remove]);
    remove.onclick = () => { field.remove(); [...batches.children].forEach((node, index) => { node.querySelector("legend").textContent = `Batch ${index + 1}`; }); };
    batches.append(field);
  }
  function render() {
    const job = jobs.find(item => item.id === selected);
    const nextChoiceKey = JSON.stringify(jobs.map(item => [item.id, item.name]));
    if (choiceKey !== nextChoiceKey) {
      choices.replaceChildren(...jobs.map(item => element("option", { text: item.name, attrs: { value: item.id } })));
      choiceKey = nextChoiceKey;
    }
    choices.value = selected || "";
    if (!job) { progress.textContent = "No bulk jobs yet."; detail.replaceChildren(); actions.replaceChildren(); return; }
    elapsedBase = job.elapsedMs || 0; elapsedAt = performance.now(); active = ["running", "cancelling"].includes(job.status);
    if (renderedRevision === `${job.id}:${job.revision}`) return;
    renderedRevision = `${job.id}:${job.revision}`;
    detail.replaceChildren(); actions.replaceChildren();
    if (job.errorMessage) detail.append(element("p", { text: job.errorMessage }));
    job.batches.forEach((batch, index) => {
      const row = element("details", {}, [element("summary", { text: `Batch ${index + 1} · ${batch.status}` }), element("pre", { text: batch.sql })]);
      if (batch.errorMessage) row.append(element("p", { text: batch.errorMessage }));
      detail.append(row);
    });
    function action(label, path) {
      const button = element("button", { type: "button", text: label, className: "ui-button" });
      if (path === "resume") button.dataset.needsReceipt = "";
      button.onclick = async () => {
        if (pending) return;
        beginAction();
        try {
          let resumeSettings = {};
          if (path === "resume") {
            const [settings, currentWorkspace] = await Promise.all([
              requestJson("/api/v1/schemii/console/settings"), requestJson(`/api/v1/schemii/workspaces/${workspace.id}`),
            ]);
            resumeSettings = { expectedSettingsRevision: settings.revision, expectedWorkspaceRevision: currentWorkspace.revision };
          }
          if (disposed || signal?.aborted) return;
          const perform = () => {
            const url = `${base}/${job.id}/${path}`;
            const command = { expectedRevision: job.revision, ...resumeSettings };
            return path === "resume" ? submissions.submit(url, command) : requestJson(url, { method: "POST", body: command });
          };
          if (path === "resume") await confirmAction({ signal, title: "Resume remaining batches?", message: `${batchCount(job.completedBatches, " committed")} will be skipped. Resume the remaining batches using your current console settings?`, details: "The server verifies that this is still the original database target. Each remaining batch commits independently.", confirmLabel: "Resume remaining batches", busyLabel: "Resuming…", onConfirm: perform });
          else if (path === "archive") await confirmAction({
            signal, title: "Archive unresolved job?",
            message: "The database outcome is still unknown. This job can never be resumed or checked again.",
            details: "Archiving keeps an unresolved receipt. It cannot undo database changes. Check the target before starting new work.",
            confirmLabel: label, busyLabel: "Archiving…", onConfirm: perform,
          });
          else await perform();
        } catch (failure) { error.textContent = failure.message; }
        finally { await finishAction(); }
      };
      actions.append(button);
    }
    if (["queued", "running"].includes(job.status)) action("Stop job", "cancel");
    if (job.status === "cancelling") {
      detail.append(element("p", { text: "Stop requested. Waiting for the current batch to finish or roll back." }));
    }
    if (job.canResume) action("Resume remaining batches", "resume");
    else if (["paused", "failed"].includes(job.status)) {
      detail.append(element("p", { text: "The original database identity is missing. Check the target before reviewing a new job." }));
    }
    if (job.status === "reconciliation_required") {
      action("Check database outcome", "reconcile");
      action("Archive unresolved job", "archive");
    }
    if (["completed", "paused", "failed", "archived"].includes(job.status)) {
      const remove = element("button", { type: "button", text: "Delete job record", className: "ui-button" });
      remove.dataset.needsReceipt = "";
      remove.onclick = async () => {
        if (pending) return;
        beginAction();
        try {
          await confirmAction({ signal, title: "Delete job record?", message: `Delete “${job.name}” and its saved checkpoints?`, details: job.status === "archived"
              ? "The unresolved receipt remains on file. This does not change the database."
              : "Committed database changes remain. You will no longer be able to resume this job.", confirmLabel: "Delete job record",
            onConfirm: () => requestJson(`${base}/${job.id}?expectedRevision=${job.revision}`, { method: "DELETE" }) });
        } finally { await finishAction(); }
      };
      actions.append(remove);
    }
  }
  async function load() {
    clearTimeout(polling);
    if (disposed) return;
    const ticket = ++loadGeneration;
    try {
      const response = await requestJson(base, { signal });
      if (disposed || ticket !== loadGeneration) return;
      jobs = response.jobs;
      if (!jobs.some(item => item.id === selected)) selected = jobs[0]?.id || null;
      const summary = jobs.find(item => item.id === selected);
      if (summary) {
        if (selectedDocument?.id !== selected || selectedDocument.revision !== summary.revision) {
          const document = await requestJson(`${base}/${selected}`, { signal });
          if (disposed || ticket !== loadGeneration) return;
          selectedDocument = document;
        }
        jobs = jobs.map(item => item.id !== selected ? item : selectedDocument.revision > item.revision
          ? selectedDocument : { ...item, batches: selectedDocument.batches });
      }
      render();
    } catch (failure) { if (!disposed && ticket === loadGeneration) error.textContent = `${failure.message} Use Refresh jobs to reconnect.`; }
    finally {
      if (!disposed && ticket === loadGeneration) {
        updateRecovery();
        polling = setTimeout(load, 1500);
      }
    }
  }
  choices.onchange = () => {
    selected = choices.value;
    renderedRevision = null;
    resolution = "";
    error.textContent = "";
    progress.textContent = "Loading job…";
    detail.replaceChildren();
    actions.replaceChildren();
    updateRecovery();
    void load();
  };
  add.onclick = () => addBatch();
  refresh.onclick = () => { error.textContent = ""; void load(); };
  start.onclick = async () => {
    if (pending) return;
    const sqlBatches = [...batches.querySelectorAll("textarea")].map(node => ({ sql: node.value.trim() }));
    if (!name.value.trim() || !sqlBatches.length || sqlBatches.some(batch => !batch.sql)) { error.textContent = "Enter a job name and SQL for every batch."; return; }
    beginAction();
    try {
      await confirmAction({ signal, title: "Start bulk job?", message: `Run ${batchCount(sqlBatches.length)} against ${workspace.database}.${workspace.namespace}?`,
        details: "Each batch commits independently. Stopping the job does not undo earlier committed batches.", confirmLabel: "Start bulk job", busyLabel: "Starting…",
        onConfirm: async () => {
          const settings = await requestJson("/api/v1/schemii/console/settings", { signal });
          if (disposed || signal?.aborted) return;
          const job = await submissions.submit(base, {
            consoleId, expectedWorkspaceRevision: workspace.revision, expectedSettingsRevision: settings.revision,
            name: name.value.trim(), batches: sqlBatches,
          });
          selected = job.id; editor.open = false;
        } });
    } finally { await finishAction(); }
  };
  close.onclick = () => dialog.close();
  signal?.addEventListener("abort", close.onclick, { once: true });
  dialog.addEventListener("close", () => {
    signal?.removeEventListener("abort", close.onclick);
    disposed = true;
    clearTimeout(polling);
    clearInterval(ticking);
    dialog.remove();
    if (previousFocus?.isConnected && !signal?.aborted) previousFocus.focus();
  }, { once: true });
  updateRecovery();
  if (!check.hidden && !initialSql) editor.open = false;
  addBatch(initialSql); document.body.append(dialog); dialog.showModal(); void load();
}
