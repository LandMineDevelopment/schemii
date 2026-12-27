import { requestJson } from "#common/http.js";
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

export async function approvalStatus(attempt, signal, actorId, workspaceId, reviewId) {
  const [chatId, proposalId] = attempt.split("/");
  const { proposals } = await requestJson(`/api/v1/schemii/ai/chats/${chatId}/proposals`, { signal });
  const proposal = proposals.find(item => item.id === proposalId);
  const details = proposal?.details;
  if (proposal?.chatId !== chatId || details?.operation !== "working_apply" || details.reviewContext?.actorId !== actorId
      || details.args?.review?.workspaceId !== workspaceId || details.args.review.reviewId !== reviewId) return {};
  if (["expired", "dismissed"].includes(proposal.status)) return { refused: "The approval was dismissed or expired." };
  if (proposal?.status === "pending") return { guidance: "Approval is still pending. Do not retry. Dismiss it in the conversation, then check again." };
  return {};
}

export function reportWorking(proposal, operation, notice, track) {
  if (proposal?.details?.operation !== "working_apply") return;
  const { review } = proposal.details.args;
  let status;
  try { status = track(proposal, operation); }
  catch {
    notice(`Do not retry. Enable storage and check the outcome for ${review.reviewId}.`, "error");
    return;
  }
  if (status === "succeeded") {
    notice("Working table rebuilt. Inspect the updated copy to save a separate diagram.");
  } else if (["failed", "cancelled"].includes(status)) {
    notice("The rebuild did not complete. Check access and review the working copy again.", "error");
  } else {
    notice(`Do not retry. Open the saved diagram and choose Check outcome for ${review.reviewId}.`, "error");
  }
}
