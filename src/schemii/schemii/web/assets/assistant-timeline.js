import { designExportReceipt, workspaceReceiptUrl } from "./ai-app-receipts.js";
import { downloadContent, createIconElement, createIconButton } from "#common/ui.js";
import { validateCopyHandoff, openCopyHandoff } from "./ai-copy-handoff.js";
import { element } from "#common/dom.js";
import { createMessageNode, formatDate } from "#common/ai-presentation.js";
import { renderAiActivity, updateElapsed } from "#common/ai-activity.js";
import { nearBottom, placeTurnActivity } from "#common/ai-timeline.js";
import { usesOwnerRouting } from "#common/placement.js";

export function canBatchProposals(pending) {
  return pending.length > 1 && pending.every(item => hasProposalDetails(item)
    && item.details.operation !== "working_apply"
    && !(usesOwnerRouting() && item.details.operation === "working_catalog"));
}

export function hasProposalDetails({ actionType, details }) {
  const record = value => value !== null && typeof value === "object" && !Array.isArray(value);
  if (!record(details) || !Object.keys(details).length) return false;
  const complete = (items, check) => Array.isArray(items) && items.length > 0 && items.every(check);
  const text = value => typeof value === "string" && value.trim() !== "";
  if (actionType === "app_action") return text(details.operation) && record(details.args);
  if (actionType === "data_read") {
    if (details.structuredQueries) return complete(details.structuredQueries, query => text(query?.relation_ref ?? query?.relationRef));
    return details.queries ? complete(details.queries, query => text(query?.sql)) : text(details.sql);
  }
  if (actionType === "sql_write") return complete(details.statements, text);
  if (actionType === "console_script") return text(details.sql);
  if (details.type === "batch") return complete(details.actions, action => text(action?.type));
  return true;
}

function escapeHtml(value) {
  return String(value ?? "").replace(/[&<>"']/g, character => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", "\"": "&quot;", "'": "&#39;" })[character]);
}

function displayCell(value) {
  if (value === null) return "NULL";
  if (typeof value !== "object") return String(value);
  try { return JSON.stringify(value); } catch { return String(value); }
}

const ACTION_PRESENTATION = {
  console_script: { review: "Review draft", confirm: "Open Console", completed: "DRAFT READY", scope: "This prepares SQL in the Console. No SQL is executed and no database objects are changed." },
  design_change: { review: "Review design changes", confirm: "Save to design", completed: "SAVED TO DESIGN", scope: "This saves the workspace design only. A separate migration review and approval are required to change the live database." },
  migration_review: { review: "Review migration", confirm: "Prepare review", completed: "REVIEW READY", scope: "This prepares a migration review. It does not apply a migration or change the live database." },
  data_read: { review: "Approve reads", confirm: "Approve reads", completed: "SUCCEEDED", scope: "" },
  design_history: { review: "Review history change", confirm: "Change design history", completed: "DESIGN HISTORY UPDATED" },
  migration_apply: { review: "Review migration", confirm: "Apply migration", completed: "APPLIED TO DATABASE" },
  migration_resolve: { review: "Review conflict choices", confirm: "Resolve conflicts", completed: "CONFLICTS RESOLVED", scope: "This updates the workspace baseline and design with the choices below. A fresh migration review is required before changing PostgreSQL." },
  migration_reconcile: { review: "Review outcome check", confirm: "Check migration outcome", completed: "OUTCOME CHECKED", scope: "This checks the recorded commit evidence for an uncertain migration. It does not rerun migration SQL. The result may still be uncertain." },
  sql_write: { review: "Review SQL batch", confirm: "Execute and commit", completed: "COMMITTED TO DATABASE" },
};

export function actionPresentation(kind, settings) {
  const contract = settings?.actionPolicies?.find(policy => policy.kind === kind);
  return { ...(ACTION_PRESENTATION[kind] || {}), ...(contract || {}) };
}

export function proposalWarning(kind) {
  return kind === "migration_resolve"
    ? "Pulling live changes may discard conflicting saved design edits; no live data is deleted."
    : "This action can remove data or database objects. Review every target before applying it.";
}

function proposalCard(proposal, settings) {
  const presentation = actionPresentation(proposal.actionType, settings);
  const reviewable = hasProposalDetails(proposal);
  const reads = reviewable && proposal.actionType === "data_read"
    ? proposal.details.structuredQueries || proposal.details.queries || [proposal.details] : [];
  return `
  <article class="ai-proposal${proposal.destructive ? " destructive" : ""}" data-proposal-id="${escapeHtml(proposal.id)}">
    <small>PROPOSED ${escapeHtml(proposal.actionType.replaceAll("_", " "))}</small><strong>${escapeHtml(proposal.summary)}</strong>
    ${proposal.destructive ? `<p class="ai-warning">${escapeHtml(proposalWarning(proposal.actionType))}</p>` : ""}
    ${presentation.scope ? `<p>${escapeHtml(presentation.scope)}</p>` : ""}
    ${reads.length ? `<details class="ai-read-sql"><summary>Read queries</summary>${reads.map(query => `<pre><code>${escapeHtml(query.sql ?? JSON.stringify(query, null, 2))}</code></pre>`).join("")}</details>` : ""}
    <footer><button class="ui-button compact" type="button" data-dismiss>Dismiss</button>${reviewable ? `<button class="ui-button compact primary" type="button" data-apply>${escapeHtml(presentation.review || "Review action")}</button>` : ""}</footer>
  </article>`;
}

function operationCard(operation, proposal, settings) {
  const summary = proposal?.summary || operation.kind.replaceAll("_", " "); let action = "";
  if (operation.kind === "data_read" && operation.status === "succeeded") action = `<button class="ui-button compact" type="button" data-show-result>Show rows</button>`;
  else if (operation.kind === "console_script" && operation.status === "succeeded") action = "<button class=\"ui-button compact\" type=\"button\" data-open-console>Open Console</button>";
  const presentation = actionPresentation(operation.kind, settings);
  const status = operation.status === "succeeded" ? presentation?.completed || "SUCCEEDED" : operation.status.toUpperCase();
  const scope = operation.status === "succeeded" ? presentation?.scope : "";
  const receipt = operation.resultSummary;
  const recovery = operation.kind === "migration_reconcile" && receipt ? `<dl class="ai-proposal-review__metadata"><dt>Database transaction</dt><dd>${escapeHtml((receipt.commitOutcome || "not confirmed").replaceAll("_", " "))}</dd><dt>Workspace synchronization</dt><dd>${escapeHtml(receipt.syncStatus || "not confirmed")}</dd></dl>${receipt.reconcileRequired ? "<p class=\"ai-warning\">Further reconciliation is required; do not assume the migration committed.</p>" : ""}` : "";
  return `<article class="ai-operation${operation.status === "failed" ? " failed" : ""}" data-operation-id="${escapeHtml(operation.id)}" data-proposal-id="${escapeHtml(operation.proposalId)}"><small>${escapeHtml(status)}</small><strong>${escapeHtml(summary)}</strong>${scope ? `<p>${escapeHtml(scope)}</p>` : ""}${recovery}${operation.errorMessage ? `<p>${escapeHtml(operation.errorMessage)}</p>` : ""}${action ? `<footer>${action}</footer>` : ""}<div class="ai-operation__result"></div></article>`;
}

export function queryResultHtml(page) {
  return (page.results || [page]).map((result, index) => {
    const rows = result.rows || []; const columns = result.columns || [];
    const title = `<strong>${escapeHtml(result.label || `Query ${index + 1}`)}</strong>${result.executedAt ? `<time>${escapeHtml(formatDate(result.executedAt))}</time>` : ""}`;
    if (result.released) return `<section class="ai-result-set">${title}<p class="ai-freshness">${escapeHtml(result.message || "These temporary rows have been released.")}</p><p class="ai-result-note">Ask the assistant to rerun this query. The new result may differ.</p></section>`;
    if (result.errorMessage) return `<section class="ai-result-set">${title}<p class="ai-warning">${escapeHtml(result.errorMessage)}</p></section>`;
    const table = rows.length ? `<div class="ai-query-result" tabindex="0" aria-label="Scrollable query results"><table><thead><tr>${columns.map(column => `<th scope="col">${escapeHtml(column.name)}</th>`).join("")}</tr></thead><tbody>${rows.map(row => `<tr>${row.map(value => `<td>${escapeHtml(displayCell(value))}</td>`).join("")}</tr>`).join("")}</tbody></table></div>` : "<p class=\"ai-result-note\">Query returned no rows.</p>";
    return `<section class="ai-result-set">${title}${result.freshnessNotice ? `<p class="ai-freshness">${escapeHtml(result.freshnessNotice)}</p>` : ""}${table}<p class="ai-result-note">${rows.length} temporary row${rows.length === 1 ? "" : "s"} shown${result.sampled || result.truncated ? " · partial result" : ""}. Rows are not saved by Schemii.</p></section>`;
  }).join("") || "<p class=\"ai-result-note\">No query results are available.</p>";
}

function sameActions(before, after) {
  return before.length === after.length && before.every((item, index) =>
    item.id === after[index].id && item.revision === after[index].revision && item.status === after[index].status
    && item.digest === after[index].digest && hasProposalDetails(item) === hasProposalDetails(after[index]));
}

export function createAssistantTimeline({
  panel, body, messages: transcript, activity, getChat, emptyTranscript, setNotice,
  getSettings, onProposalsChanged, signal,
}) {
  let timelineTurnId = null;
  let timelineMessages = [];
  let timelineProposals = [];
  let timelineOperations = [];
  const turns = new Map();
  let streamingResponse = null;
  let elapsedTimer = null;
  let activityRun = null;

  function activeApproval() {
    const chat = getChat();
    if (!chat || chat.status === "working") return null;
    // A batch can have one action running while later actions are still pending.
    // An older, cancelled turn's receipts must never keep this turn polling.
    let pending = null;
    for (const proposal of timelineProposals) {
      if (timelineTurnId && proposal.turnId !== timelineTurnId) continue;
      if (proposal.status === "executing") return proposal;
      if (proposal.status === "pending") pending = proposal;
    }
    return pending;
  }

  function approvalState() {
    const chat = getChat();
    if (chat?.status !== "waiting_approval") return null;
    // A request still owns the decision between batch items and while handing
    // the turn back to the runner, even if every visible receipt is terminal.
    return chat.approvalInFlight ? "executing" : activeApproval()?.status ?? "resolved";
  }

  function needsProgress() {
    // Stop ends the turn before an interrupted operation finishes unwinding.
    // Older servers only report individual proposal states.
    const chat = getChat();
    return chat?.status === "working" || (chat?.approvalInFlight ?? activeApproval()?.status === "executing");
  }

  // Partial Markdown can change meaning at every token. Append inert text once
  // per delta and let the normal message renderer format the committed answer.
  function streamView(turnId, streamId) {
    const content = element("div", { className: "ai-message__content" });
    content.style.whiteSpace = "pre-wrap";
    const copy = createIconButton({ icon: "copy", label: "Copy message", placement: "left", className: "ai-message__copy" });
    copy.onclick = async () => {
      try {
        await navigator.clipboard.writeText(content.textContent);
        copy.classList.add("copied"); copy.setAttribute("aria-label", "Copied");
        globalThis.setTimeout(() => { copy.classList.remove("copied"); copy.setAttribute("aria-label", "Copy message"); }, 1200);
      } catch { setNotice("Could not copy the message. Select its text and copy it manually.", "error"); }
    };
    const now = new Date().toISOString();
    const node = element("article", { className: "ai-message assistant",
      dataset: { messageId: `stream:${turnId}`, messageRole: "assistant", messageTurnId: turnId } }, [
      element("div", { className: "ai-message__meta" }, [
        element("strong", { text: "Schemii AI" }), element("time", { text: formatDate(now), attrs: { datetime: now } }), copy,
      ]),
      element("div", { className: "ai-message__surface" }, [content]),
      element("span", { className: "ai-message__privacy", text: "Temporary · not saved" }),
    ]);
    return { node, content, turnId, streamId, offset: 0 };
  }

  function renderStream(stream) {
    const turnId = stream?.turnId;
    if (!turnId || turns.get(turnId)?.answered || (!stream.text && !stream.offset)) {
      streamingResponse?.node.remove();
      streamingResponse = null;
      return;
    }
    // A pruned prompt can leave no saved group for this turn yet.
    if (!turns.has(turnId)) {
      const section = element("section", { className: "ai-turn", dataset: { turnId } },
        [element("div", { className: "ai-turn__activity" })]);
      turns.set(turnId, { section, answered: false });
      transcript.querySelector(".ai-empty-state")?.remove();
      transcript.append(section);
      placeActivity();
    }
    if (streamingResponse?.turnId !== turnId || streamingResponse.streamId !== stream.streamId) {
      streamingResponse?.node.remove();
      streamingResponse = streamView(turnId, stream.streamId);
    }
    const view = streamingResponse;
    if (!stream.start) view.content.replaceChildren();
    if (stream.text) view.content.append(stream.text);
    view.offset = stream.offset;
    const { section } = turns.get(turnId);
    if (view.node.parentElement !== section) section.append(view.node);
  }

  function turnKey(item, fallback) {
    return item.turnId || fallback;
  }

  function showWorkspacePrompt(open) {
    const browse = element("button", {
      type: "button", className: "ui-button primary", text: "Browse workspaces", attrs: { "aria-haspopup": "dialog" },
    });
    browse.onclick = open;
    transcript.replaceChildren(element("section", { className: "ai-empty-state" }, [
      createIconElement("workspaces"), element("h3", { text: "Choose a workspace" }),
      element("p", { text: "Open a saved design or start a new one to ask about its tables and relationships." }),
      browse,
    ]));
    browse.focus();
  }

  function renderTimeline(messages, proposals, operations, turnId = proposals.at(-1)?.turnId) {
    timelineTurnId = turnId;
    timelineMessages = messages;
    timelineProposals = proposals;
    timelineOperations = operations;
    const workspace = getChat()?.workspaceId;
    const settings = getSettings();
    const approval = approvalState();
    const previous = new Map([...transcript.querySelectorAll("[data-message-id]")].map(node => [node.dataset.messageId, node]));
    const messageNode = message => createMessageNode(message, {
      assistantName: "Schemii AI", onError: text => setNotice(text, "error"), existing: previous.get(message.id),
    });
    const loadedResults = new Map([...transcript.querySelectorAll("[data-operation-id]")].map(card => [card.dataset.operationId, card.querySelector(".ai-operation__result")]));
    turns.clear();

    const groups = new Map();
    const ensureGroup = (key, createdAt = "") => {
      if (!groups.has(key)) groups.set(key, { key, createdAt, messages: [], proposals: [], operations: [] });
      const group = groups.get(key);
      if (!group.createdAt || (createdAt && createdAt < group.createdAt)) group.createdAt = createdAt;
      return group;
    };
    for (const message of messages) ensureGroup(turnKey(message, `message:${message.id}`), message.createdAt).messages.push(message);
    for (const proposal of proposals) ensureGroup(turnKey(proposal, `proposal:${proposal.id}`), proposal.createdAt).proposals.push(proposal);
    const proposalsById = new Map(proposals.map(item => [item.id, item]));
    for (const operation of operations.slice(-20)) {
      const proposal = proposalsById.get(operation.proposalId);
      ensureGroup(turnKey(proposal || {}, `operation:${operation.id}`), operation.createdAt).operations.push(operation);
    }
    const orderedGroups = [...groups.values()].sort((left, right) => {
      const leftSequence = Math.min(...left.messages.map(item => item.sequence), Number.MAX_SAFE_INTEGER);
      const rightSequence = Math.min(...right.messages.map(item => item.sequence), Number.MAX_SAFE_INTEGER);
      if (leftSequence !== rightSequence) return leftSequence - rightSequence;
      return String(left.createdAt).localeCompare(String(right.createdAt));
    });
    const nodes = orderedGroups.map(group => {
      const section = document.createElement("section"); section.className = "ai-turn"; section.dataset.turnId = group.key;
      const userMessages = group.messages.filter(item => item.role === "user").sort((a, b) => a.sequence - b.sequence);
      const responseMessages = group.messages.filter(item => item.role !== "user").sort((a, b) => a.sequence - b.sequence);
      turns.set(group.key, { section, answered: responseMessages.some(item => item.role === "assistant") });
      section.append(...userMessages.map(messageNode));
      const activitySlot = document.createElement("div"); activitySlot.className = "ai-turn__activity";
      const pending = approval === "executing" ? [] : group.proposals.filter(item => item.status === "pending");
      if (canBatchProposals(pending)) {
        const batch = document.createElement("button"); batch.type = "button"; batch.className = "ui-button compact primary";
        batch.dataset.reviewBatch = group.key; batch.textContent = `Review pending batch (${pending.length})`;
        section.append(batch);
      }
      const entries = responseMessages.map(message => ({ createdAt: message.createdAt, node: messageNode(message) }));
      for (const proposal of pending) {
        const actions = document.createElement("div"); actions.className = "ai-turn__actions";
        actions.innerHTML = proposalCard(proposal, settings); entries.push({ createdAt: proposal.createdAt, node: actions });
      }
      for (const operation of group.operations) {
        const actions = document.createElement("div"); actions.className = "ai-turn__actions";
        actions.innerHTML = operationCard(operation, proposalsById.get(operation.proposalId), settings); entries.push({ createdAt: operation.createdAt, node: actions });
      }
      entries.sort((a, b) => String(a.createdAt).localeCompare(String(b.createdAt)));
      section.append(...entries.map(entry => entry.node));
      section.replaceChildren(...placeTurnActivity([...section.children], activitySlot, { turnId: group.key }));
      return section;
    });
    if (approval === "resolved") {
      const actions = element("footer");
      if (turnId) actions.append(element("button", { type: "button", className: "ui-button compact",
        text: "End turn", dataset: { cancelTurn: turnId } }));
      actions.append(element("button", { type: "button", className: "ui-button compact primary",
        text: "Continue answer", dataset: { continueTurn: "" } }));
      const recovery = element("div", { className: "ai-operation" }, [
        element("p", { text: turnId ? "Resume this answer or end the turn to ask a new question." : "No approvals are pending." }),
        actions,
      ]);
      if (nodes.length) nodes.at(-1).append(recovery); else nodes.push(recovery);
    }
    transcript.replaceChildren(...(nodes.length ? nodes : [emptyTranscript()]));
    for (const card of transcript.querySelectorAll("[data-operation-id]")) {
      const operation = operations.find(item => item.id === card.dataset.operationId);
      if (operation?.kind === "app_action" && operation.status === "succeeded") {
        const exported = designExportReceipt(operation.resultSummary);
        if (exported) {
          const download = createIconButton({ icon: "download", label: `Download ${exported.fileName}`, className: "compact" });
          download.addEventListener("click", () => downloadContent(exported.content, exported.fileName, exported.mediaType));
          card.append(download);
        }
        const proposal = proposalsById.get(operation.proposalId);
        const url = workspaceReceiptUrl(operation.resultSummary, proposal?.details?.operation);
        if (url) {
          const link = document.createElement("a"); link.href = url; link.className = "ui-icon-button compact";
          link.title = "Open workspace"; link.setAttribute("aria-label", "Open workspace"); link.append(createIconElement("workspaces")); card.append(link);
        }
      }
      const handoff = operation?.status === "succeeded" && validateCopyHandoff(operation.resultSummary, workspace);
      if (handoff) {
        const button = createIconButton({ icon: handoff.direction === "upload" ? "upload" : "download", label: handoff.direction === "upload" ? "Upload COPY file" : "Download COPY file", className: "compact" });
        button.addEventListener("click", () => openCopyHandoff(handoff, workspace, signal));
        const footer = document.createElement("footer"); footer.append(button); card.insertBefore(footer, card.querySelector(".ai-operation__result"));
      }
      const retained = loadedResults.get(card.dataset.operationId);
      if (retained?.childNodes.length) card.querySelector(".ai-operation__result").replaceWith(retained);
    }
    placeActivity();
  }

  function placeActivity() {
    if (!activity || !transcript) return;
    // Until the accepted turn appears in the transcript, progress belongs below it.
    const group = turns.get(activityRun?.turnId)?.section;
    const destination = group?.querySelector(".ai-turn__activity") || body;
    if (activity.parentElement !== destination) destination.append(activity);
  }

  function beginActivity(turnId = null) {
    stopClock();
    activityRun = { turnId, startedAt: Date.now(), state: "working", stages: new Map() };
    activity.replaceChildren();
    renderActivity(); placeActivity();
  }

  function applyActivityEvent(event) {
    if (event.kind === "status" && event.payload?.stage) {
      if (!activityRun) beginActivity(event.payload?.turnId);
      if (event.payload?.turnId) activityRun.turnId = event.payload.turnId;
      activityRun.stages.set(event.payload.stage, { label: event.payload.label || event.payload.stage, state: event.payload.state || "running" });
      if (event.payload.state === "cancelled") activityRun.state = "cancelled";
    }
    if (event.kind === "error" && event.payload?.code === "ai_capacity_reached") {
      if (!activityRun) beginActivity(event.payload.turnId);
      activityRun.stages.set("capacity", { label: event.payload.message, state: "waiting_approval" });
    } else if (event.kind === "error" && event.payload?.tool) {
      if (!activityRun) beginActivity(event.payload?.turnId);
      activityRun.stages.set("actionError", { label: "An action failed; the assistant is continuing", state: "failed" });
    } else if (event.kind === "error") {
      if (!activityRun) beginActivity(event.payload?.turnId);
      if (event.payload?.turnId) activityRun.turnId = event.payload.turnId;
      activityRun.state = "failed";
      activityRun.error = event.payload?.message || "The assistant could not finish this turn.";
    }
  }

  function finishActivity(state = "completed") {
    if (!activityRun) return;
    activityRun.state = state;
    activityRun.finishedAt = Date.now();
    for (const [key, stage] of activityRun.stages) if (stage.state === "running") activityRun.stages.set(key, { ...stage, state });
    renderActivity();
    stopClock();
  }

  function renderActivity() {
    if (!activityRun) { activity.replaceChildren(); return; }
    const existing = activity.querySelector(".ai-run");
    const approval = approvalState();
    const card = renderAiActivity(activityRun, { existing,
      workingLabel: approval === "executing" ? "Running approved action" : undefined });
    if (approval === "resolved") card.querySelector(".ai-run-title").textContent = "Answer paused";
    if (!existing) activity.replaceChildren(card);
    if (!elapsedTimer && activityRun.state === "working" && panel.open && !document.hidden) {
      elapsedTimer = globalThis.setInterval(() => updateElapsed(card, activityRun), 1000);
    }
  }

  function clearActivity() {
    stopClock();
    activityRun = null;
    renderActivity();
  }

  function stopClock() {
    globalThis.clearInterval(elapsedTimer);
    elapsedTimer = null;
  }

  function acceptTurn(turnId) {
    if (!activityRun) return;
    activityRun.turnId = turnId;
    renderActivity();
    placeActivity();
  }

  function applyActivityPage(page, initial) {
    if (page.turnId && page.turnId !== activityRun?.turnId) {
      if (["working", "waiting_approval", "failed"].includes(page.status)) beginActivity(page.turnId);
      else clearActivity();
    }
    let events = page.events;
    if (initial && page.status === "idle" && !activityRun) events = [];
    else if (initial) {
      const start = events.findLastIndex(event => event.payload?.stage === "context" && event.payload.state === "running");
      if (start >= 0) events = events.slice(start);
    }
    for (const event of events) applyActivityEvent(event);
    const approval = approvalState();
    if (approval !== "pending") activityRun?.stages.delete("approval");
    if (approval !== "resolved" && !getChat()?.approvalInFlight) activityRun?.stages.delete("capacity");
    if (page.status === "working" || approval === "executing") {
      const turnId = page.turnId || page.stream?.turnId;
      if (!activityRun) beginActivity(turnId);
      if (!activityRun.turnId && turnId) activityRun.turnId = turnId;
      activityRun.state = "working";
      delete activityRun.finishedAt;
      renderActivity(); placeActivity();
    } else if (activityRun) {
      if (page.errorMessage) activityRun.error = page.errorMessage;
      finishActivity(page.status === "waiting_approval" || page.status === "failed" ? page.status
        : page.turnStatus === "cancelled" || activityRun.state === "cancelled" ? "cancelled" : "completed");
    }
  }

  // Access can change without a revision bump. Retire stale decisions before
  // the caller waits for a saved design or publishes a replacement transcript.
  function retireStaleApprovals(proposals) {
    if (!proposals || sameActions(timelineProposals, proposals)) return false;
    onProposalsChanged(proposals);
    if (timelineProposals.some(item => item.status === "pending")) {
      timelineProposals = timelineProposals.filter(item => item.status !== "pending");
      for (const node of transcript.querySelectorAll(".ai-proposal, [data-review-batch]")) node.remove();
    }
    return true;
  }

  function renderPage(page, { initial, proposalsChanged }) {
    const regroup = page.messages || proposalsChanged || (page.proposals && !sameActions(timelineOperations, page.operations));
    const activityChanged = page.events.length || page.messages || !activityRun
      || (page.turnId && activityRun.turnId !== page.turnId) || (!activityRun.turnId && page.stream?.turnId);
    const streamChanged = page.stream?.text || (streamingResponse && streamingResponse.streamId !== page.stream?.streamId);
    const follow = (regroup || activityChanged || streamChanged) && nearBottom(body);
    if (regroup) {
      const transient = new Map((page.responses || []).map(item => [item.turnId, item]));
      const messages = page.messages?.map(message => {
        const response = message.role === "assistant" && transient.get(message.turnId);
        return response ? { ...message, text: response.text, transient: true } : message;
      });
      renderTimeline(messages || timelineMessages, page.proposals, page.operations, page.turnId);
    }
    if (activityChanged) applyActivityPage(page, initial);
    if (regroup || streamChanged) renderStream(page.stream);
    if (follow) body.scrollTop = body.scrollHeight;
  }

  function reset() {
    clearActivity();
    streamingResponse = null;
    turns.clear();
    placeActivity();
    timelineTurnId = null;
    timelineMessages = [];
    timelineProposals = [];
    timelineOperations = [];
    transcript.replaceChildren();
  }

  return {
    activeApproval, approvalState, needsProgress, retireStaleApprovals,
    beginActivity, acceptTurn, clearActivity, stopClock, reset, renderPage, renderTimeline, showWorkspacePrompt,
    get proposals() { return timelineProposals; },
    get operations() { return timelineOperations; },
    get turnId() { return activityRun?.turnId; },
    get stream() { return streamingResponse; },
  };
}
