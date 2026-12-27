import { createIconButton } from "./ui.js";

let handoff;

export function canAttachWorking() {
  return handoff && new URL(location.href).searchParams.has("workspace");
}

export function askWorking({ connectionId, name }, plan) {
  const source = { connectionId };
  if (plan) {
    const { workspaceId, revision, reviewId, digest } = plan;
    source.review = { workspaceId, revision, reviewId, digest };
  }
  const label = plan ? `Reviewed rebuild of ${plan.table} on ${name}` : `Readable schema of ${name}`;
  return handoff(source, label);
}

export function bindWorkingAssistant(elements, open, available, notice) {
  const scope = "Use a personal OpenAI or Codex model. Only the attached copy is in scope. A rebuild requires your approval.";
  let source;
  const clear = () => {
    if (source && elements.notice.textContent === scope) notice("");
    source = undefined;
    elements.attachment.hidden = true;
    elements.attachment.replaceChildren();
  };
  handoff = async (next, label) => {
    if (!available()) {
      if (elements.notice.hidden) notice("Finish the current request, then attach the working copy again.");
      return;
    }
    clear();
    const opened = await open();
    if (!opened || !available() || !elements.panel.classList.contains("open")) return;
    source = next;
    const copy = document.createElement("span");
    copy.textContent = `${label} · Next message only`;
    const remove = createIconButton({ icon: "close", label: "Remove working copy", className: "compact" });
    remove.addEventListener("click", () => { clear(); elements.input.focus(); });
    elements.attachment.replaceChildren(copy, remove);
    elements.attachment.hidden = false;
    notice(scope);
  };
  window.addEventListener("schemii:sessionchange", clear);
  window.addEventListener("schemii:logout", clear);
  return { clear, get source() { return source; } };
}

export function workingReview(details, add, wrapper) {
  const { args, reviewContext } = details;
  add("Working copy", args.connectionId);
  add("Saved diagram", `${args.review.workspaceId} · Revision ${args.review.revision}`);
  add("Reviewed change", args.review.reviewId);
  add("Copy by name", JSON.stringify(reviewContext.columns));
  if (reviewContext.additions.length) add("Add with NULL", JSON.stringify(reviewContext.additions));
  add("Existing rows", reviewContext.existingRows);
  add("Required bytes", reviewContext.requiredBytes);
  const warning = document.createElement("p");
  warning.className = "ai-warning";
  warning.textContent = "This drops and replaces the original table with the saved definition. Confirm only if you reviewed this exact revision and its constraints.";
  wrapper.append(warning);
}

// A returned operation can be just as inconclusive as a lost response.
// Retry only reads the conversation. Never infer a result from a stale timeline.
export function workingRecovery(proposal, operation, track) {
  if (proposal?.details?.operation !== "working_apply") return;
  const { reviewId } = proposal.details.args.review;
  const unknown = `Do not submit again. Open the saved diagram and choose Check outcome for ${reviewId}.`;
  let confirmed;

  function inspect(receipt) {
    let status;
    try { status = track(proposal, receipt); }
    catch { return { message: `Do not submit again. Enable storage and check the outcome for ${reviewId}.`, tone: "error" }; }
    if (status === "not_applied") return { message: `This approval did not start the rebuild. ${unknown}`, tone: "error" };
    if (status === "succeeded") {
      confirmed = { message: "Working table rebuilt. Inspect the updated copy to save a separate diagram." };
    } else if (status === "failed") {
      confirmed = { message: "The rebuild did not complete. Check access and review the working copy again.", tone: "error" };
    }
    return confirmed ?? { message: unknown, tone: "error" };
  }

  const initial = inspect(operation);
  let retained;
  return {
    initial,
    report(operations, newerNotice) {
      // Preserve a notice posted by another action while the read was in flight.
      if (newerNotice) retained = newerNotice;
      const result = operations
        ? confirmed ?? inspect(operations.find(item => item.proposalId === proposal.id))
        : { message: `${(confirmed ?? initial).message} Retry only refreshes the conversation.`, tone: "error" };
      return retained ? { ...result, message: `${result.message} ${retained}` } : result;
    },
  };
}
