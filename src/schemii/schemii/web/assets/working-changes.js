import { element, replace } from "#common/dom.js";
import { createIconElement } from "#common/ui.js";
import { workingReviewApi } from "./api.js";
import { createLatestRequestController } from "./request-coordinator.js";
import { backup, focusDefinition, rebuildDetails, rebuildRequirement, reviewedTable } from "./snapshot-review.js";
import { importEditor, importPreview } from "./working-import.js";

const rebuild = "migration_apply";
const insert = "bulk_import";
const uuid = id => typeof id === "string" && /^[a-f\d]{8}-[a-f\d]{4}-4[a-f\d]{3}-[89ab][a-f\d]{3}-[a-f\d]{12}$/.test(id);
const reviewPrefix = "schemii.review.";
const prefix = (actor, workspace) => `${reviewPrefix}${JSON.stringify([actor, workspace])}.`;
const rebuiltNotice = "The working table was rebuilt. This saved diagram still shows the previous schema.";
const unknown = "Outcome unknown. Do not submit again. Check the outcome using this ID. If it stays uncertain, ask an administrator to preserve the original workspace and record recovery separately on a new copy.";
const outcomes = new Map([
  ["busy", "The copy was busy. Wait before starting a new review."],
  ["rolled_back", "The change rolled back. Earlier commits are intact."],
  ["stale", "The reviewed data or schema changed. Inspect the working copy and start a new review."],
  ["validation", "The change was rejected. Check types, keys, limits and table constraints before reviewing again."],
  ["revoked", "Access changed. Ask an administrator to check your permissions."],
]);

// Storage events reach other tabs. Tell the open diagram in this tab too.
const reviewUpdates = new EventTarget();
const approvalId = value => /^chat_[a-f\d]{32}\/prop_[a-f\d]{32}$/.test(value);
function notify(actorId, workspaceId, committed = false) {
  reviewUpdates.dispatchEvent(new CustomEvent("change", { detail: { actorId, workspaceId, committed } }));
}

// Store only the IDs needed to recover an interrupted request and its kind.
// Keep simultaneous tabs independent. Status always checks today's authority.
export function rememberReview(actorId, workspaceId, reviewId, operation) {
  localStorage.setItem(prefix(actorId, workspaceId) + reviewId, operation);
  notify(actorId, workspaceId);
}

// A request can fail before the writer reserves a receipt. Keep its lookup
// IDs until we have a matching operation or a definitive approval decision.
export function trackApproval(proposal, response) {
  if (proposal?.details?.operation !== "working_apply") return;
  const { args: { review }, reviewContext: { actorId } } = proposal.details;
  const { workspaceId, reviewId } = review;
  const attempt = `${proposal.chatId}/${proposal.id}`;
  if (response === "sending") {
    const pending = pendingReview(actorId, workspaceId);
    if (pending) throw new Error(pending.warning || "Check the existing outcome in the saved diagram before approving.");
    if (!approvalId(attempt) || !uuid(reviewId)) throw new Error("Refresh this approval before continuing.");
    rememberReview(actorId, workspaceId, reviewId, attempt);
    return;
  }
  if (response?.kind !== "app_action" || response.chatId !== proposal.chatId || response.proposalId !== proposal.id) return;
  const { status, resultSummary } = response;
  const key = prefix(actorId, workspaceId) + reviewId;
  if (localStorage.getItem(key) !== attempt) return;
  // A rejection proves only that this proposal did not dispatch. Another
  // invocation can own the review's receipt, so Check outcome still needs the IDs.
  if (resultSummary?.approvalStatus != null) {
    if (status === "failed" && resultSummary.operationId === reviewId
        && resultSummary.approvalStatus === "not_applied" && Object.keys(resultSummary).length === 2) return "not_applied";
    return;
  }
  const committed = status === "succeeded";
  // An app action can fail before dispatch or lose its result after commit.
  // Keep the approval identity until a matching working receipt settles it.
  if (!matchesOutcome(resultSummary, reviewId, true)) return;
  const failed = status === "failed" && outcomes.has(resultSummary.outcome);
  if (!failed && !(committed && resultSummary.outcome === "committed")) return;
  localStorage.removeItem(key);
  notify(actorId, workspaceId, committed);
  return status;
}

// Only a completed lookup can establish that no operation needs recovery.
const storageUnavailable = { warning: "Could not check pending changes. Enable browser storage and reload diagrams." };
export function pendingReview(actorId, workspaceId) {
  if (!actorId || !workspaceId) return { warning: "Could not check pending changes. Reload diagrams to verify access." };
  const start = prefix(actorId, workspaceId);
  let unreadable;
  try {
    for (const key of Object.keys(localStorage)) {
      if (!key.startsWith(start)) continue;
      const reviewId = key.slice(start.length);
      const operation = localStorage.getItem(key);
      if (uuid(reviewId) && [rebuild, insert].includes(operation)) return { operation, reviewId };
      if (uuid(reviewId) && approvalId(operation)) return { operation: rebuild, reviewId, attempt: operation };
      unreadable = storageUnavailable;
    }
  } catch { return storageUnavailable; }
  return unreadable;
}

export function workspaceReview(actorId, workspace) {
  // A revoked diagram has no mode. Only a known immutable snapshot is exempt.
  if (!workspace || workspace.mode === "read_only") return;
  const pending = pendingReview(actorId, workspace.id);
  if (!pending?.reviewId) return pending;
  const warning = workspace.access === "revoked" ? "Pending change · Ask an administrator to restore access."
    : "A change is unconfirmed. Check the outcome before making another change.";
  return { ...pending, warning };
}

function button(text, onClick, style = "") {
  const control = element("button", { text, type: "button", className: `ui-button compact ${style}` });
  control.addEventListener("click", () => {
    if (control.isConnected && !control.disabled && !control.hidden && !document.hidden) onClick();
  });
  return control;
}

function allowed(state, operation) {
  const { live, view, design, designOpen, comparison } = state;
  if (!state.actorId || state.conflict || live?.mode !== "read_write" || !view?.canDesign
      || (comparison !== null && comparison !== "current")) return false;
  if (operation === insert) return !designOpen && live.canImport;
  return designOpen && live.canReview && live.canPlan && design?.saved && !design.drafts.size
    && comparison === "current" && Boolean(reviewedTable(state));
}

function sameNames(names, expected) {
  return Array.isArray(names) && names.length === expected.length && names.every((name, i) => name === expected[i]);
}

export function validWorkingPreview(plan, state, operation, batch) {
  const { id, revision } = state.view.workspace;
  if (!uuid(plan?.reviewId) || typeof plan.digest !== "string" || !/^[a-f\d]{64}$/.test(plan.digest)
      || plan.workspaceId !== id || plan.revision !== revision || plan.operation !== operation
      || plan.destructive !== (operation === rebuild)) return false;
  if (operation === insert) return plan.table === batch.table && plan.rows === batch.rows.length
    && sameNames(plan.columns, batch.columns) && sameNames(plan.additions, []) && plan.requiredBytes === null;
  const desired = reviewedTable(state);
  const prior = state.view.catalog.objects.find(item => item.kind === "table" && item.name === plan.table);
  return desired !== null && desired.name === plan.table
    && Number.isSafeInteger(plan.rows) && plan.rows >= 0 && Number.isSafeInteger(plan.requiredBytes) && plan.requiredBytes > 0
    && prior?.columns?.length > 0 && Array.isArray(plan.additions)
    && sameNames(plan.columns, prior.columns.map(c => c.name))
    && sameNames([...plan.columns, ...plan.additions], desired.columns.map(c => c.name));
}

// These structured refusals on the first apply precede writer reservation.
// A transport or permission failure can also occur after commit, so keep its ID.
function refusal(error) {
  if (error?.status === 409 && error.code === "working_backup_required") return backup;
  if (error?.status === 409 && ["working_stale", "workspace_conflict"].includes(error.code)) return outcomes.get("stale");
  if (error?.status === 422 && ["working_invalid", "working_limit"].includes(error.code)) return outcomes.get("validation");
  if (error?.status === 503 && error.code === "working_busy") return outcomes.get("busy");
}

function matchesOutcome(result, reviewId, schema) {
  return result?.operationId === reviewId && result.refreshBaseline === (schema && result.outcome === "committed");
}

// Reconcile only the requested ID. A separate tab can still have its own
// outstanding change on this diagram, even after a definitive response.
export function receiveWorkingOutcome(session, { operation, reviewId, attempt }, result, applyError) {
  const schema = operation === rebuild;
  const verified = matchesOutcome(result, reviewId, schema);
  const committed = verified && result.outcome === "committed";
  const success = schema ? "Table rebuilt. Inspect the updated copy to save a separate diagram. Your original diagram is preserved."
    : "Rows inserted. This batch committed.";
  let message = committed ? success : (verified && outcomes.get(result.outcome)) || refusal(applyError);
  let warning = "", guidance;
  const decision = schema && attempt && verified && result.outcome === "uncertain" && result.approvalStatus;
  if (message || decision) {
    const { actorId, view } = session.state;
    const key = prefix(actorId, view.workspace.id) + reviewId;
    try {
      // Another tab may have started a new attempt for the same review.
      if (localStorage.getItem(key) === (attempt ?? operation)) {
        if (decision === "not_applied") message = "The rebuild did not run. Review the working copy again.";
        if (decision === "pending") guidance = "Approval is still pending. Do not submit again. Dismiss it in the conversation, then check again.";
        if (message) localStorage.removeItem(key);
      }
    } catch { warning = "Could not dismiss the saved operation ID."; }
  }
  if (committed && schema) {
    session.invalidateRead("changed", rebuiltNotice);
  } else if (!message && schema && session.state.review) {
    // The prior design comparison can no longer promise an unchanged table.
    session.invalidateRead(null, session.state.notice);
  } else session.refreshReviews();
  return { committed, message, warning, guidance };
}

function reviewFailure(error) {
  if (error.code === "working_backup_required") return backup;
  if (error.code === "working_limit") return "Review exceeds the size or storage limit. Reduce the batch or check available space.";
  if (error.status === 409) return "The copy or design has changed. Reopen the diagram and check the source before reviewing again.";
  if (error.status === 422) return "Could not verify this change. Check the column mappings, types and constraints.";
  return "Review unavailable. Check the working copy and try again.";
}

export function bindWorkingChanges(session, { openDialog, confirm, leave, workingAssistant }) {
  const get = id => document.getElementById(`snapshot-${id}`);
  const add = button("Import rows", () => open(insert));
  const icon = createIconElement("upload");
  icon.classList.add("ui-leading-icon");
  add.prepend(icon);
  const plan = button("Review rebuild", () => open(rebuild), "primary");
  const check = button("Check outcome", recover);
  const designCheck = button("Check outcome", recover);
  const ask = button("Ask assistant", () => attach());
  get("open-design").after(add, check, ask);
  get("design-review").after(plan, designCheck);
  let active;

  function pending() {
    return pendingReview(session.state.actorId, session.state.view?.workspace.id);
  }

  function recover() {
    const receipt = pending();
    if (receipt?.reviewId) open(receipt.operation, receipt.reviewId, receipt.attempt);
    else session.refreshReviews();
  }

  function render() {
    const state = session.state;
    const working = state.view?.workspace.mode === "read_write" && !state.blocked && state.busy !== "verify";
    const receipt = working && state.pendingReview;
    ask.hidden = !working || !!receipt || state.designOpen || !state.live?.canAskAboutSchema || !workingAssistant?.canAttach();
    ask.disabled = Boolean(state.busy);
    add.hidden = !working || !!receipt || state.designOpen || !state.view.canDesign
      || !state.actorId || state.live?.mode !== "read_write" || !state.live.canImport;
    plan.hidden = !working || !!receipt || !allowed(state, rebuild);
    check.hidden = !receipt?.reviewId || state.designOpen;
    designCheck.hidden = !receipt?.reviewId || !state.designOpen;
    add.disabled = Boolean(state.busy) || !allowed(state, insert);
    plan.disabled = check.disabled = designCheck.disabled = Boolean(state.busy);
    active?.sync(state);
  }

  function attach(plan) {
    const { actorId, view } = session.state;
    leave(() => {
      const state = session.state;
      if (!actorId || !view || actorId !== state.actorId || view !== state.view || !state.live?.canAskAboutSchema
          || !get("dialog").open || state.blocked || state.busy || pending() || !workingAssistant?.canAttach()) return;
      session.close();
      get("dialog").close();
      document.getElementById("workspaces-dialog").close();
      workingAssistant.ask(view.workspace, plan);
    });
  }

  function open(operation, recoveryId, attempt) {
    const original = session.state;
    if (active || !get("dialog").open || original.busy || original.blocked || !original.view
        || !original.actorId || (!recoveryId && !allowed(original, operation))) return;
    if (!recoveryId && pending()) return session.refreshReviews();
    const { actorId, view: { workspace } } = original;
    const schema = operation === rebuild;
    const requests = createLatestRequestController();
    const heading = element("h2", { attrs: { id: "working-change-title", tabindex: -1 } });
    const target = element("div", { className: "working-target" }, [
      element("strong", { text: workspace.name }),
      element("span", { text: `Working copy · Revision ${workspace.revision}` }),
    ]);
    if (schema) target.append(element("code", { text: workspace.connectionId }));
    else target.append(element("details", {}, [
      element("summary", { text: "Connection ID" }),
      element("code", { text: workspace.connectionId }),
    ]));
    const status = element("p", { attrs: { role: "status", tabindex: -1 } });
    const content = element("div", { className: "working-change-content" });
    const cancel = button("Cancel", dismiss);
    const actions = element("footer", { className: "ui-dialog__actions" });
    const dialog = element("dialog", { className: "ui-dialog working-change", attrs: { "aria-labelledby": heading.id } }, [
      element("header", { className: "ui-dialog__head" }, [element("div", {}, [heading, target])]),
      content, status, actions,
    ]);
    let editor = null;
    let applying = false;
    let suspended = false;
    let finished = false;

    function show(title, nodes, ...controls) {
      heading.textContent = title;
      status.textContent = "";
      replace(content, ...nodes);
      replace(actions, cancel, ...controls);
      dialog.scrollTop = 0;
      heading.focus();
    }

    function close() {
      requests.cancel();
      active = null;
      editor = null;
      dialog.close();
      dialog.remove();
      render();
      if (!document.hidden && get("dialog").open && document.activeElement === document.body && session.state.view)
        get(session.state.designOpen ? "design-title" : "canvas").focus();
    }

    function dismiss() {
      if (applying) return;
      if (!editor?.dirty) return close();
      confirm({
        title: "Discard import?", message: "The pasted rows and column mapping will be cleared.",
        label: "Discard rows", cancelLabel: "Keep editing", callback: () => { if (dialog.open) close(); },
      });
    }

    function sync(state) {
      if (state.actorId !== actorId || state.view?.workspace !== workspace) return close();
      if (document.hidden || state.busy === "verify" || state.blocked) {
        // An unacknowledged write is recoverable by ID. Never recreate approval
        // after a visibility change, even if the same grants are still present.
        if (!editor?.dirty || state.blocked) return close();
        requests.cancel();
        suspended = true;
        show("Checking access…", []);
        target.hidden = true;
        return;
      }
      if (!finished && !recoveryId && !allowed(state, operation)) return close();
      if (suspended) {
        suspended = false;
        target.hidden = false;
        edit();
      }
    }

    async function run(request, accept, fail) {
      const current = requests.begin();
      try {
        const response = await request(current.signal);
        if (current.isCurrent()) accept(response);
      } catch (error) {
        if (current.isCurrent()) await fail(error);
      } finally {
        current.finish();
      }
    }

    function edit() {
      cancel.textContent = "Cancel";
      show("Import rows", [editor.node], button("Preview rows", preview, "primary"));
    }

    function preview() {
      if (pending()) return refused({});
      let batch;
      try { batch = editor?.read(); }
      catch (error) {
        status.textContent = error.message;
        status.focus();
        return;
      }
      const body = { actorId, operation, expectedRevision: workspace.revision, sourceFingerprint: workspace.fingerprint, batch };
      show(schema ? "Verifying rebuild and backup…" : "Checking rows…", []);
      run(signal => workingReviewApi.preview(workspace.id, body, signal), result => {
        if (!validWorkingPreview(result, original, operation, batch)) return refused({});
        approve(result, batch);
      }, refused);
    }

    async function refused(error) {
      const denied = [401, 403, 404, 410].includes(error.status);
      if (schema && denied) {
        // Verification closes the preview and clears its comparison. Never
        // point back into a diagram whose access or revision has changed.
        await session.verify();
        const state = session.state;
        if (document.hidden || !get("dialog").open || state.busy) return;
        if (!state.view || state.blocked) return get("reload").focus();
        if (state.view.workspace !== workspace || state.conflict || state.comparison !== null
            || !state.designOpen || state.design !== original.design) return;
        const reason = state.actorId === actorId && state.live?.canPlan && rebuildRequirement(error);
        session.invalidateRead(null, reason ? `Export only. ${reason} The working copy is unchanged.`
          : "Review stopped. Check your access and the working copy before reviewing again.");
        if (reason) focusDefinition(session, original.review[0]);
        else get("design-status").focus();
        return;
      }
      if (denied) editor = null;
      cancel.textContent = "Close";
      const needsBackup = schema && error.status === 409 && error.code === "working_backup_required";
      const message = denied ? "Access changed or this operation is unavailable for this schema. Reopen the diagram to check access."
        : reviewFailure(error);
      show(needsBackup ? "Matching backup required" : "Review stopped",
        [message, " No changes were applied."], editor && button("Edit rows", edit));
    }

    function approve(result, batch) {
      if (schema && !original.live.canRebuild) {
        cancel.textContent = "Close";
        show("Review table rebuild", [element("h3", { text: JSON.stringify(result.table) }),
          ...rebuildDetails(original, result), "Review only. Apply schema permission is required to rebuild this table."]);
        return;
      }
      const count = `${result.rows} ${result.rows === 1 ? "row" : "rows"}`;
      const acknowledge = element("input", { type: "checkbox" });
      const submit = button(schema ? "Rebuild table" : `Insert ${count}`, () => {
        if (schema && !acknowledge.checked) return;
        if (pending()) return refused({});
        try { rememberReview(actorId, workspace.id, result.reviewId, operation); }
        catch {
          status.textContent = "Enable browser storage to remember the operation ID. Nothing was sent.";
          status.focus();
          return;
        }
        editor = null;
        resolve(result.reviewId, { actorId, digest: result.digest, confirmed: schema, batch });
      }, schema ? "danger" : "primary");
      submit.disabled = schema;
      acknowledge.addEventListener("change", () => { submit.disabled = !acknowledge.checked; });
      const details = schema ? [
        ...rebuildDetails(original, result),
        element("label", { className: "working-consent" }, [acknowledge,
          "I understand this drops and replaces the original table in the working copy."]),
      ] : [
        element("p", { text: `${count} · Insert only. A conflict cancels the entire batch. Earlier batches remain committed.` }),
        importPreview(batch),
        element("small", { text: "Text appears in quotes. Unmapped columns receive NULL." }),
      ];
      const assistant = schema && original.live.canAskAboutSchema && workingAssistant?.canAttach() &&
        button("Ask assistant", () => { close(); attach(result); });
      show(schema ? "Review table rebuild" : "Review import",
        [element("h3", { text: JSON.stringify(result.table) }), ...details], editor && button("Edit rows", edit), assistant, submit);
    }

    function resolve(reviewId, payload) {
      applying = !!payload;
      cancel.disabled = applying;
      const receipt = element("code", { text: reviewId });
      show(payload ? "Applying reviewed change…" : "Checking outcome…", ["Operation ID", receipt]);
      function outcome({ result, error }) {
        applying = cancel.disabled = false;
        finished = true;
        const { committed, message, warning, guidance } = receiveWorkingOutcome(
          session, { operation, reviewId, attempt }, result, payload && error,
        );
        const denied = [401, 403, 404, 410].includes(error?.status);
        cancel.textContent = "Close";
        show(message ? (committed ? "Change committed" : "Change not applied") : "Check the outcome",
          [element("p", { text: message || guidance || (denied ? "Access denied. " : "") + unknown }),
            "Operation ID", receipt],
          !message && button("Check outcome", () => resolve(reviewId), "primary"),
          committed && schema && session.state.live && button("Inspect new baseline", () => {
            close();
            leave(() => session.open(session.state.live));
          }, "primary"));
        status.textContent = warning;
      }
      run(async signal => {
        if (payload) return { result: await workingReviewApi.apply(reviewId, payload, signal) };
        const query = { actorId, workspaceId: workspace.id, attempt };
        return { result: await workingReviewApi.status(reviewId, query, signal) };
      }, outcome, error => outcome({ error }));
    }

    active = { dismiss, sync, get dirty() { return Boolean(editor?.dirty); } };
    dialog.addEventListener("cancel", event => { event.preventDefault(); dismiss(); });
    document.body.append(dialog);
    openDialog(dialog);
    if (recoveryId) resolve(recoveryId);
    else if (schema) preview();
    else {
      editor = importEditor(original.view.catalog);
      if (editor) {
        const clearValidation = () => { status.textContent = ""; };
        editor.node.addEventListener("input", clearValidation);
        editor.node.addEventListener("change", clearValidation);
        edit();
      }
      else show("Import rows", ["No supported writable tables in this diagram."]);
    }
  }

  reviewUpdates.addEventListener("change", ({ detail }) => {
    const { actorId, view } = session.state;
    if (actorId !== detail.actorId) return;
    if (detail.committed && view?.workspace.id === detail.workspaceId)
      session.invalidateRead("changed", rebuiltNotice);
    else session.refreshReviews();
  });
  window.addEventListener("storage", event => {
    if (event.key === null || event.key.startsWith(reviewPrefix)) session.refreshReviews();
  });
  return {
    render,
    get dirty() { return active?.dirty; },
    dismiss() {
      if (!active) return false;
      active.dismiss();
      return true;
    },
  };
}
