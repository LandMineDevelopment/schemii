import { requestJson } from "#common/http.js";
import { setAssistantStatus } from "#common/ai-presentation.js";
import { trackApproval } from "./working-changes.js";
import { workingReview, workingRecovery } from "./ai-working.js";
import { actionPresentation, hasProposalDetails, proposalWarning } from "./assistant-timeline.js";

function proposalDetailsNode(proposal, design, settings) {
  const wrapper = document.createElement("div"); wrapper.className = "ai-proposal-review__content";
  const summary = document.createElement("strong"); summary.className = "ai-proposal-review__summary"; summary.textContent = proposal.summary;
  const metadata = document.createElement("dl"); metadata.className = "ai-proposal-review__metadata";
  const addMetadata = (label, value) => {
    const term = document.createElement("dt"); term.textContent = label;
    const description = document.createElement("dd"); description.textContent = value;
    metadata.append(term, description);
  };
  addMetadata("Action", proposal.actionType.replaceAll("_", " "));
  addMetadata("Required permission", proposal.capability.replaceAll("_", " "));
  wrapper.append(summary, metadata);
  if (proposal.details?.operation === "working_apply") {
    workingReview(proposal.details, addMetadata, wrapper);
    return wrapper;
  }
  const scope = document.createElement("p"); scope.textContent = actionPresentation(proposal.actionType, settings).scope || ""; wrapper.append(scope);
  if (proposal.destructive) {
    const warning = document.createElement("p"); warning.className = "ai-warning";
    warning.textContent = proposalWarning(proposal.actionType); wrapper.append(warning);
  }
  const actions = proposal.details?.type === "batch" ? proposal.details.actions || [] : [proposal.details || {}];
  if (proposal.details?.type === "batch" && proposal.actionType === "design_change") {
    const note = document.createElement("p"); note.textContent = `${actions.length} changes saved together in one design revision. If validation fails, none are saved.`; wrapper.append(note);
    if (actions.length > 1) {
      const scrollHint = document.createElement("p"); scrollHint.className = "ai-proposal-review__scroll-hint";
      scrollHint.textContent = "Scroll through every change before saving. The approval buttons stay below this review.";
      wrapper.append(scrollHint);
    }
  }
  for (const [index, action] of actions.entries()) {
    if (actions.length > 1) {
      const heading = document.createElement("h4"); heading.textContent = `${index + 1}. ${String(action.type || "Change").replaceAll("_", " ")}`; wrapper.append(heading);
    }
    if (proposal.actionType === "migration_resolve") {
      addMetadata("Migration plan", action.plan_id);
      addMetadata("Design revision", action.expected_design_revision);
      const conflicts = Array.isArray(action.reviewContext) ? action.reviewContext : action.reviewContext?.conflicts || [];
      const choices = document.createElement("dl"); choices.className = "ai-proposal-review__metadata";
      for (const resolution of action.resolutions || []) {
        const conflict = conflicts.find(item => item.id === resolution.conflict_id);
        const target = document.createElement("dt"); target.textContent = conflict?.path || resolution.conflict_id;
        const detail = document.createElement("dd");
        const choice = document.createElement("strong"); choice.textContent = resolution.resolution === "pull_live" ? "Pull live database change" : resolution.resolution === "keep_design" ? "Keep workspace design" : resolution.resolution;
        detail.append(choice);
        if (conflict?.reason) { const reason = document.createElement("p"); reason.textContent = conflict.reason; detail.append(reason); }
        const consequence = document.createElement("p"); consequence.textContent = resolution.resolution === "pull_live"
          ? "Adopt the current database definition for this conflict in the workspace."
          : "Retain the intended workspace change for the next migration review.";
        detail.append(consequence); choices.append(target, detail);
      }
      wrapper.append(choices);
    } else if (proposal.actionType === "migration_reconcile") {
      addMetadata("Migration execution", action.execution_id);
      addMetadata("Execution revision", action.expected_execution_revision);
    } else if (["data_read", "console_script"].includes(proposal.actionType) && action.sql) {
      const label = document.createElement("small"); label.textContent = proposal.actionType === "data_read" ? "READ-ONLY SQL" : "SQL CONSOLE DRAFT";
      const pre = document.createElement("pre"); const code = document.createElement("code"); code.textContent = action.sql; pre.append(code); wrapper.append(label, pre);
    } else if (action.type === "add_table") {
      const heading = document.createElement("small"); heading.textContent = `TABLE ${action.name}`; wrapper.append(heading);
      const list = document.createElement("div"); list.className = "ai-proposal-review__columns";
      for (const column of action.columns || []) list.append(columnReviewNode(column));
      wrapper.append(list);
      if (action.keys?.length) {
        const keys = document.createElement("p"); keys.className = "ai-proposal-review__keys";
        keys.textContent = action.keys.map(key => `${key.kind}: ${key.columns.join(", ")}`).join(" · "); wrapper.append(keys);
      }
    } else if (action.type === "add_column") {
      const table = design?.content?.tables?.find(item => item.id === action.table_id);
      const heading = document.createElement("small"); heading.textContent = `COLUMN FOR ${table?.name || action.table_id}`; wrapper.append(heading);
      const list = document.createElement("div"); list.className = "ai-proposal-review__columns";
      if (action.column) list.append(columnReviewNode(action.column));
      wrapper.append(list);
    } else if (action.type === "put_table_member" || action.type === "put_top_level_object") {
      const object = action.object || {};
      const table = design?.content?.tables?.find(item => item.id === action.table_id);
      const label = document.createElement("strong"); label.textContent = object.name || object.id || action.collection; wrapper.append(label);
      const target = document.createElement("p"); target.textContent = `${action.collection}${action.table_id ? ` · table ${table?.name || action.table_id}` : ""}`; wrapper.append(target);
      const fields = document.createElement("dl"); fields.className = "ai-proposal-review__metadata";
      for (const [key, value] of Object.entries(object)) {
        const term = document.createElement("dt"); term.textContent = key;
        const description = document.createElement("dd");
        description.textContent = ["columns", "columnIds", "includeColumnIds"].includes(key) && Array.isArray(value)
          ? value.map(id => table?.columns?.find(column => column.id === id)?.name || id).join(", ")
          : typeof value === "object" ? JSON.stringify(value) : String(value);
        fields.append(term, description);
      }
      wrapper.append(fields);
    } else if (Object.keys(action).length) {
      const label = document.createElement("small"); label.textContent = "SERVER-VALIDATED ACTION";
      const pre = document.createElement("pre"); const code = document.createElement("code"); code.textContent = JSON.stringify(action, null, 2); pre.append(code); wrapper.append(label, pre);
    }
  }
  return wrapper;
}

function columnReviewNode(column) {
  const row = document.createElement("div"); row.className = "ai-proposal-review__column";
  const summary = document.createElement("div"); summary.className = "ai-proposal-review__column-summary";
  const name = document.createElement("strong"); name.textContent = column.name;
  const type = document.createElement("code"); type.textContent = column.data_type ?? column.dataType ?? "";
  const state = document.createElement("span"); state.textContent = column.nullable === false ? "required" : "nullable";
  summary.append(name, type, state);
  const details = document.createElement("dl"); details.className = "ai-proposal-review__column-properties";
  for (const [label, value] of [
    ["Identity", column.identity ? column.identity.replaceAll("_", " ") : "none"],
    ["Default", column.default_expression ?? column.defaultExpression ?? "none"],
    ["Generated", column.generated_expression ?? column.generatedExpression ?? "none"],
  ]) {
    const term = document.createElement("dt"); term.textContent = label;
    const description = document.createElement("dd"); description.textContent = value;
    details.append(term, description);
  }
  const sources = column.generated_source_column_ids ?? column.generatedSourceColumnIds;
  if (sources?.length) {
    const term = document.createElement("dt"); term.textContent = "Source columns";
    const description = document.createElement("dd"); description.textContent = sources.join(", ");
    details.append(term, description);
  }
  row.append(summary, details);
  return row;
}

const decisionSelector = "[data-apply], [data-dismiss], [data-review-batch]";

function approval(proposal, revision) {
  return {
    expectedChatRevision: revision, expectedProposalRevision: proposal.revision,
    proposalDigest: proposal.digest, confirmed: true,
  };
}

// Recheck current visibility, but execute only the reviewed digest, order and revisions.
function stillValid(review, proposals) {
  const pending = proposals.filter(item => item.status === "pending"
    && (review.proposal ? item.id === review.proposal.id : item.turnId === review.turnId));
  return pending.length === review.items.length && pending.every((item, index) => {
    const approved = review.items[index];
    return hasProposalDetails(item) && item.id === approved.proposalId
      && item.revision === approved.expectedProposalRevision && item.digest === approved.proposalDigest;
  });
}

export function bindAssistantDecisions({
  messages, status, getChat, getDesign, getSettings, timeline, unavailable, setNotice,
  onDecision, consoleActions, signal,
}) {
  const dialog = document.querySelector("#ai-proposal-dialog");
  const content = document.querySelector("#ai-proposal-review");
  const confirm = document.querySelector("#ai-proposal-confirm");
  let review = null;
  let armTimer = null;
  let submitting = null;

  function close() {
    globalThis.clearTimeout(armTimer);
    review = null;
    confirm.disabled = true;
    if (dialog.open) dialog.close();
    content.replaceChildren();
  }

  function reviewActions(proposals, invoker) {
    const chat = getChat();
    const batch = proposals.length > 1;
    const first = proposals[0];
    const destructive = proposals.some(item => item.destructive);
    const settings = getSettings();
    const nodes = proposals.map(item => proposalDetailsNode(item, getDesign(), settings));
    if (batch) {
      const note = document.createElement("p");
      note.className = "ai-warning";
      note.textContent = "One approval covers exactly the actions below. They execute in order and stop on failure. Separate service actions are not one transaction: completed actions remain applied if a later action fails. Each design batch is saved atomically.";
      nodes.unshift(note);
    }
    const pending = {
      chatId: chat.id, turnId: first.turnId, openedAt: Date.now(),
      proposal: batch ? null : { ...first, chatId: chat.id },
      items: proposals.map(item => ({ proposalId: item.id, ...approval(item, chat.revision) })),
    };
    review = pending;
    content.replaceChildren(...nodes);
    confirm.textContent = batch ? `Approve ${proposals.length} actions`
      : first.details.operation === "working_apply" ? "Rebuild working table"
      : actionPresentation(first.actionType, settings).confirm || "Confirm action";
    confirm.classList.toggle("danger", destructive);
    confirm.classList.toggle("primary", !destructive);
    confirm.disabled = true;
    invoker.disabled = false;
    invoker.focus({ preventScroll: true });
    dialog.showModal();
    armTimer = globalThis.setTimeout(() => {
      if (dialog.open && review === pending) confirm.disabled = false;
    }, 350);
  }

  function canAct() {
    return !signal.aborted && getChat() && !submitting && !unavailable() && timeline.approvalState() !== "executing";
  }

  async function submit() {
    if (!review || confirm.disabled || !dialog.open || Date.now() - review.openedAt < 350) return;
    if (!canAct() || review.chatId !== getChat().id || !stillValid(review, timeline.proposals)) return close();
    const current = review;
    const { chatId, proposal, items } = current;
    const script = proposal?.actionType === "console_script";
    const link = script && consoleActions.beginConsoleLink();
    if (script && !link) return close();
    try { trackApproval(proposal, "sending"); }
    catch (error) { close(); return setNotice(error.message || "Enable browser storage before approving.", "error"); }
    confirm.disabled = true;
    setAssistantStatus(status, "Approving");
    submitting = current;
    const root = `/api/v1/schemii/ai/chats/${chatId}`;
    let result, error;
    try {
      if (proposal) {
        const { proposalId, ...body } = items[0];
        result = await requestJson(`${root}/proposals/${proposalId}/executions`, { method: "POST", body, signal });
      } else {
        result = await requestJson(`${root}/proposal-batch/executions`, { method: "POST", body: { items }, signal });
      }
    } catch (failure) { error = failure; }
    if (submitting !== current || signal.aborted) return;
    submitting = null;
    if (review === current) {
      close();
      if (link && result) consoleActions.openConsole(link, result, proposal);
    }
    if (!proposal && result) {
      const completed = result.status === "completed";
      setNotice(result.message || (completed ? "Approved batch completed." : "Batch stopped. Review completed and unattempted actions."), completed ? "" : "error");
    }
    await onDecision(chatId, { error, recovery: workingRecovery(proposal, result, trackApproval) });
    if (!signal.aborted && getChat()?.id === chatId && !unavailable() && result?.kind === "data_read") {
      await consoleActions.showQueryResult(result.id);
    }
  }

  async function select(button) {
    if (!canAct() || button.disabled || !button.isConnected) return;
    const chat = getChat();
    const pending = timeline.proposals.filter(item => item.status === "pending");
    if (button.hasAttribute("data-review-batch")) {
      const batch = pending.filter(item => item.turnId === button.dataset.reviewBatch);
      if (batch.length < 2) return onDecision(chat.id);
      if (batch.every(hasProposalDetails)) reviewActions(batch, button);
      return;
    }
    const id = button.closest("[data-proposal-id]").dataset.proposalId;
    const proposal = pending.find(item => item.id === id);
    if (!proposal) return;
    const dismiss = button.hasAttribute("data-dismiss");
    if (!dismiss && !hasProposalDetails(proposal)) return;
    if (!dismiss && proposal.actionType !== "data_read") return reviewActions([proposal], button);

    const path = `/api/v1/schemii/ai/chats/${chat.id}/proposals/${proposal.id}`;
    submitting = button;
    for (const control of messages.querySelectorAll(decisionSelector)) control.disabled = true;
    setAssistantStatus(status, dismiss ? "Dismissing" : "Approving");
    let error;
    try {
      if (dismiss) await requestJson(path, { method: "DELETE", signal });
      else await requestJson(`${path}/executions`, { method: "POST", body: approval(proposal, chat.revision), signal });
    } catch (failure) { error = failure; }
    if (submitting !== button || signal.aborted) return;
    submitting = null;
    await onDecision(chat.id, { error });
  }

  for (const control of dialog.querySelectorAll("[data-ai-proposal-cancel]")) control.addEventListener("click", close, { signal });
  dialog.addEventListener("cancel", close, { signal });
  confirm.addEventListener("click", submit, { signal });
  messages.addEventListener("click", event => {
    const button = event.target.closest(decisionSelector);
    if (button) void select(button);
  }, { signal });

  function reset() {
    submitting = null;
    close();
  }

  signal.addEventListener("abort", reset, { once: true });
  return {
    reset,
    revalidate(proposals) {
      if (review && !stillValid(review, proposals)) close();
    },
  };
}
