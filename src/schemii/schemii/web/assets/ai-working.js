import { createIconButton } from "#common/ui.js";

export function bindWorkingAssistant({
  attachment, notice, input, panel, open, available, workspaceId, setNotice, updateSend, signal,
}) {
  let generation = 0;
  const scope = "Use a personal OpenAI or Codex model. Only the attached copy is in scope. A rebuild requires your approval.";
  let source, needsChoice = false;
  function clear() {
    generation++;
    if (source && notice.textContent === scope) setNotice("");
    source = undefined;
    needsChoice = false;
    attachment.hidden = true;
    attachment.replaceChildren();
  }

  // A lost acknowledgement cannot tell us whether this one-use attachment
  // was consumed. Never reuse it or silently send the draft without it.
  function requireChoice() {
    clear();
    needsChoice = true;
    const message = document.createElement("span");
    message.textContent = "Working copy detached. Reattach it from the diagram or use the workspace alone.";
    const detach = document.createElement("button");
    detach.type = "button";
    detach.className = "ui-button";
    detach.textContent = "Use workspace";
    detach.onclick = () => { clear(); updateSend(); input.focus(); };
    attachment.replaceChildren(message, detach);
    attachment.hidden = false;
    updateSend();
  }

  function canAttach() {
    return !signal.aborted && Boolean(workspaceId());
  }

  async function ask({ connectionId, name }, plan) {
    if (!canAttach()) return;
    const workspace = workspaceId();
    const next = { connectionId };
    if (plan) {
      const { workspaceId, revision, reviewId, digest } = plan;
      next.review = { workspaceId, revision, reviewId, digest };
    }
    const label = plan ? `Reviewed rebuild of ${plan.table} on ${name}` : `Readable schema of ${name}`;
    if (!available()) {
      if (notice.hidden) setNotice("Finish the current request, then attach the working copy again.");
      return;
    }
    if (!needsChoice) clear();
    const current = ++generation;
    const opened = await open();
    if (generation !== current || workspace !== workspaceId()) return;
    if (!opened || !available() || !panel.classList.contains("open")) return;
    source = next;
    needsChoice = false;
    updateSend?.();
    const copy = document.createElement("span");
    copy.textContent = `${label} · Next message only`;
    const remove = createIconButton({ icon: "close", label: "Remove working copy", className: "compact" });
    remove.addEventListener("click", () => { clear(); input.focus(); });
    attachment.replaceChildren(copy, remove);
    attachment.hidden = false;
    setNotice(scope);
  }

  window.addEventListener("schemii:sessionchange", clear, { signal });
  window.addEventListener("schemii:logout", clear, { signal });
  signal.addEventListener("abort", clear, { once: true });
  return { ask, canAttach, clear, requireChoice, get needsChoice() { return needsChoice; }, get source() { return source; } };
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
