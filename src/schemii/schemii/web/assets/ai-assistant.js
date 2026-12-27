import { trackApproval } from "./working-changes.js";
import { bindWorkingAssistant, workingRecovery, workingReview } from "./ai-working.js";
import { populateScopedReasoningOptions, reasoningForSelection } from "#common/ai-reasoning.js";
import { designExportReceipt, workspaceReceiptUrl } from "./ai-app-receipts.js";
import { MAX_LINKED_SQL_LENGTH } from "./workspace-navigation.js";
import { downloadContent, createIconElement } from "#common/ui.js";
import { validateCopyHandoff, openCopyHandoff } from "./ai-copy-handoff.js";
import { element } from "#common/dom.js";
import { requestJson } from "#common/http.js";
import { assistantEmpty, modelIssue, setAssistantStatus, createMessageNode, formatDate, modelValue, availableModels, populateModelOptions, apiKeyProviderDetails, providerConnectionState, zenConnectionNotice, sharedCodexConnectionNotice, sharedCodexPolicy, aiStatusPath } from "#common/ai-presentation.js";
import { renderAiActivity, updateElapsed } from "#common/ai-activity.js";
import { enhanceModelPicker } from "#common/ai-model-picker.js";
import { nearBottom, placeTurnActivity } from "#common/ai-timeline.js";
import { createIconButton } from "./ui.js";
import { permissionMode, permissionValues, permissionSummary, renderPermissionBundles, bindContextSelection } from "#common/ai-permissions.js";

const elements = {
  button: document.querySelector("#ai-assistant-button"),
  panel: document.querySelector("#ai-assistant"),
  close: document.querySelector("#ai-assistant-close"),
  historyButton: document.querySelector("#ai-assistant-history"),
  newButton: document.querySelector("#ai-assistant-new"),
  settingsButton: document.querySelector("#ai-assistant-settings"),
  status: document.querySelector("#ai-assistant-status"),
  model: document.querySelector("#ai-assistant-model"),
  reasoning: document.querySelector("#ai-assistant-reasoning"),
  settingsReasoning: document.querySelector("#ai-settings-reasoning"),
  permissions: document.querySelector("#ai-assistant-permissions"),
  permissionsCopy: document.querySelector("#ai-assistant-permissions-copy"),
  disclosure: document.querySelector("#ai-assistant-disclosure"),
  notice: document.querySelector("#ai-assistant-notice"),
  body: document.querySelector("#ai-assistant-body"),
  messages: document.querySelector("#ai-assistant-messages"),
  activity: document.querySelector("#ai-assistant-activity"),
  form: document.querySelector("#ai-assistant-form"),
  input: document.querySelector("#ai-assistant-input"),
  send: document.querySelector("#ai-assistant-form button[type='submit']"),
  attachment: document.querySelector("#ai-assistant-attachment"),
  settingsDialog: document.querySelector("#ai-settings-dialog"),
  settingsForm: document.querySelector("#ai-settings-form"),
  permissionActions: document.querySelector("#ai-permission-actions"),
  settingsModel: document.querySelector("#ai-settings-model"),
  settingsStatus: document.querySelector("#ai-settings-status"),
  providerList: document.querySelector("#ai-provider-list"),
  historyDialog: document.querySelector("#ai-history-dialog"),
  historyList: document.querySelector("#ai-history-list"),
  deleteDialog: document.querySelector("#ai-delete-chat-dialog"),
  deleteCopy: document.querySelector("#ai-delete-chat-copy"),
  deleteConfirm: document.querySelector("#ai-delete-chat-confirm"),
  proposalDialog: document.querySelector("#ai-proposal-dialog"),
  proposalReview: document.querySelector("#ai-proposal-review"),
  proposalConfirm: document.querySelector("#ai-proposal-confirm"),
};

elements.status.setAttribute("role", "status");
elements.permissions.prepend(createIconElement("administration"));
elements.form.querySelector("label").classList.add("sr-only");

let chat = null;
let chats = [];
let design = null;
let designSavedHandler = null;
const observedDesignOperations = new Map();

async function refreshChangedDesign(chatId, operations) {
  const completed = operations.filter(operation => operation.status === "succeeded" && ["design_change", "design_history", "migration_apply", "migration_resolve", "migration_reconcile"].includes(operation.kind)).map(operation => operation.id);
  const previous = observedDesignOperations.get(chatId);
  observedDesignOperations.set(chatId, new Set(completed));
  if (previous && completed.some(id => !previous.has(id))) {
    const workspace = chat.workspaceId;
    await designSavedHandler?.(workspace);
    const currentDesign = await requestJson(`/api/v1/schemii/workspaces/${workspace}/design`);
    if (chat?.id === chatId) design = currentDesign;
  }
}

export function setAssistantDesignSavedHandler(handler) {
  designSavedHandler = handler;
}

export function setAssistantConsoleWorkspace(id) {
  if (id !== consoleWorkspaceId) invalidateConsoleLink();
  consoleWorkspaceId = id;
}

let consoleWorkspaceId = null;
let pendingConsoleLink = null;
let settings = null;
let runtime = null;
let models = [];
let pollTimer = null;
let elapsedTimer = null;
let activitySequence = 0;
let activityRun = null;
const attachment = bindWorkingAssistant(elements, openAssistant, () => !loading && !sending && !changingModel, setNotice);
let timelineTurnId = null;
let timelineMessages = [];
let timelineProposals = [];
let timelineOperations = [];
const turns = new Map();
let loading = false;
let loadFailed = false;
let sending = false;
let draftRevision = 0;
let changingModel = false;
let pendingDeleteChatId = null;
let providerLogin = null;
let loginTimer = null;
let streamingResponse = null;
let pendingProposal = null;
let pendingProposalBatch = null;
let proposalArmTimer = null;
let proposalReviewOpenedAt = 0;
[elements.model, elements.settingsModel].filter(Boolean).forEach(select =>
  enhanceModelPicker(select, { refresh: () => refreshProviderStatus({ refresh: true }) }));

function workspaceId() {
  return new URL(location.href).searchParams.get("workspace");
}

function setNotice(message, tone = "info") {
  if (pendingConsoleLink) pendingConsoleLink.showingRecovery = false;
  elements.notice.textContent = message;
  elements.notice.dataset.tone = tone;
  elements.notice.hidden = !message;
}

function modelProblem() {
  return modelIssue(runtime, models, selectedModel());
}

function updateSend() {
  elements.send.disabled = loading || loadFailed || sending || changingModel || !chat || Boolean(modelProblem())
    || ["working", "waiting_approval"].includes(chat.status) || !elements.input.value.trim();
}

function activeApproval() {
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
  if (chat?.status !== "waiting_approval") return null;
  // A request still owns the decision between batch items and while handing
  // the turn back to the runner, even if every visible receipt is terminal.
  return chat.approvalInFlight ? "executing" : activeApproval()?.status ?? "resolved";
}

function hasProposalDetails({ actionType, details }) {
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

function reviewStillValid(proposals) {
  if (pendingProposalBatch) {
    const { items, turnId } = pendingProposalBatch;
    const pending = proposals.filter(item => item.status === "pending" && item.turnId === turnId);
    return items.length > 1 && pending.length === items.length && pending.every((item, index) => hasProposalDetails(item)
      && item.id === items[index].proposalId && item.revision === items[index].expectedProposalRevision
      && item.digest === items[index].proposalDigest);
  }
  return pendingProposal && proposals.some(item => item.status === "pending" && item.id === pendingProposal.id
    && item.revision === pendingProposal.revision && item.digest === pendingProposal.digest && hasProposalDetails(item));
}

function needsProgress() {
  // Stop ends the turn before an interrupted operation finishes unwinding.
  // Older servers only report individual proposal states.
  return chat?.status === "working" || (chat?.approvalInFlight ?? activeApproval()?.status === "executing");
}

function updateStatus() {
  const active = chat?.status === "working" ? "Working"
    : { executing: "Running action", pending: "Awaiting approval", resolved: "Paused" }[approvalState()];
  const label = loading ? "Loading" : loadFailed ? "Unavailable" : sending ? "Working"
    : active || modelProblem()?.status || (chat?.status === "failed" ? "Needs attention" : "Ready");
  setAssistantStatus(elements.status, label);
  updateSend();
}

function selectedModel(select = elements.model) {
  return models.find(item => modelValue(item.providerId, item.id) === select.value) || null;
}

function loadModelOptions(select, selectedProvider, selectedId) {
  populateModelOptions(select, models, selectedProvider, selectedId);
}

function updateContextControls() {
  const provider = chat?.providerId || settings?.defaultProviderId;
  const model = chat?.modelId || settings?.defaultModelId;
  loadModelOptions(elements.model, provider, model);
  elements.permissionsCopy.textContent = permissionSummary(chat?.capabilities || settings?.defaultCapabilities, settings?.permissionActions || []);
  // A catalog refresh may make the first model available after opening
  // without a chat. Require a selection before creating that conversation.
  if (!chat && models.length) elements.model.selectedIndex = -1;
  const busy = loading || sending || changingModel || loadFailed;
  const working = needsProgress() || busy;
  const problem = modelProblem();
  elements.model.disabled = working;
  populateScopedReasoningOptions(elements.reasoning, runtime, selectedModel(), chat?.reasoningEffort || settings?.defaultReasoningEffort || "default", working);
  elements.newButton.disabled = !models.length || working || runtime?.healthy === false || runtime?.enabled === false;
  elements.settingsButton.disabled = busy;
  elements.permissions.disabled = busy;
  elements.historyButton.disabled = busy;
  updateStatus();
  const capabilities = chat?.capabilities || settings?.defaultCapabilities || {};
  const automatic = (settings?.permissionActions || []).some(({ id }) => permissionMode(capabilities, id) === "automatic");
  elements.disclosure.textContent = problem && chat ? problem.description
    : automatic ? "Automatic actions enabled. Other actions need approval. Query rows are temporary."
    : "Review action batches before they run. Query rows are temporary.";
  const providerStatus = runtime?.providers?.find(item => item.id === provider);
  const privacyNotice = providerStatus?.privacy || providerStatus?.privacyNotice;
  if (privacyNotice) elements.disclosure.textContent += ` ${privacyNotice}`;
}

function emptyTranscript() {
  return assistantEmpty({
    title: "Ask about the current workspace",
    description: "Start with the saved design or prepare a change for review.",
    prompts: ["Explain this schema", "Trace table relationships", "Review the migration plan"],
    onPrompt: prompt => { elements.input.value = prompt; draftRevision++; updateSend(); elements.input.focus(); },
    issue: modelProblem(),
    onSettings: openSettings, onRetry: openAssistant,
  });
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
    elements.messages.querySelector(".ai-empty-state")?.remove();
    elements.messages.append(section);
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

function renderTimeline(messages, proposals, operations, turnId = proposals.at(-1)?.turnId) {
  timelineTurnId = turnId;
  timelineMessages = messages;
  timelineProposals = proposals;
  timelineOperations = operations;
  const approval = approvalState();
  const previous = new Map([...elements.messages.querySelectorAll("[data-message-id]")].map(node => [node.dataset.messageId, node]));
  const messageNode = message => createMessageNode(message, {
    assistantName: "Schemii AI", onError: text => setNotice(text, "error"), existing: previous.get(message.id),
  });
  const loadedResults = new Map([...elements.messages.querySelectorAll("[data-operation-id]")].map(card => [card.dataset.operationId, card.querySelector(".ai-operation__result")]));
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
    if (pending.length > 1 && pending.every(item => hasProposalDetails(item) && item.details.operation !== "working_apply")) {
      const batch = document.createElement("button"); batch.type = "button"; batch.className = "ui-button compact primary";
      batch.dataset.reviewBatch = group.key; batch.textContent = `Review pending batch (${pending.length})`;
      section.append(batch);
    }
    const entries = responseMessages.map(message => ({ createdAt: message.createdAt, node: messageNode(message) }));
    for (const proposal of pending) {
      const actions = document.createElement("div"); actions.className = "ai-turn__actions";
      actions.innerHTML = renderProposalCards([proposal]); entries.push({ createdAt: proposal.createdAt, node: actions });
    }
    for (const operation of group.operations) {
      const actions = document.createElement("div"); actions.className = "ai-turn__actions";
      actions.innerHTML = renderOperationCards([operation], group.proposals); entries.push({ createdAt: operation.createdAt, node: actions });
    }
    entries.sort((a, b) => String(a.createdAt).localeCompare(String(b.createdAt)));
    section.append(...entries.map(entry => entry.node));
    section.replaceChildren(...placeTurnActivity([...section.children], activitySlot, { turnId: group.key }));
    return section;
  });
  if (approval === "resolved") {
    const recovery = document.createElement("div"); recovery.className = "ai-operation";
    const copy = document.createElement("p"); copy.textContent = "No approvals are pending. Continue to resume the answer.";
    const button = document.createElement("button"); button.type = "button"; button.className = "ui-button compact primary"; button.dataset.continueTurn = ""; button.textContent = "Continue answer";
    recovery.append(copy, button);
    if (nodes.length) nodes.at(-1).append(recovery); else nodes.push(recovery);
  }
  elements.messages.replaceChildren(...(nodes.length ? nodes : [emptyTranscript()]));
  for (const card of elements.messages.querySelectorAll("[data-operation-id]")) {
    const operation = operations.find(item => item.id === card.dataset.operationId);
    if (operation?.kind === "app_action" && operation.status === "succeeded") {
      const exported = designExportReceipt(operation.resultSummary);
      if (exported) {
        const download = createIconButton({ icon: "download", label: `Download ${exported.fileName}`, className: "compact" });
        download.addEventListener("click", () => downloadContent(exported.content, exported.fileName, exported.mediaType));
        card.append(download);
      }
      const proposal = proposals.find(item => item.id === operation.proposalId);
      const url = workspaceReceiptUrl(operation.resultSummary, proposal?.details?.operation);
      if (url) {
        const link = document.createElement("a"); link.href = url; link.className = "ui-icon-button compact";
        link.title = "Open workspace"; link.setAttribute("aria-label", "Open workspace"); link.append(createIconElement("workspaces")); card.append(link);
      }
    }
    const handoff = operation?.status === "succeeded" && validateCopyHandoff(operation.resultSummary, chat?.workspaceId);
    if (handoff) {
      const button = createIconButton({ icon: handoff.direction === "upload" ? "upload" : "download", label: handoff.direction === "upload" ? "Upload COPY file" : "Download COPY file", className: "compact" });
      button.addEventListener("click", () => openCopyHandoff(handoff, chat.workspaceId));
      const footer = document.createElement("footer"); footer.append(button); card.insertBefore(footer, card.querySelector(".ai-operation__result"));
    }
    const retained = loadedResults.get(card.dataset.operationId);
    if (retained?.childNodes.length) card.querySelector(".ai-operation__result").replaceWith(retained);
  }
  placeActivity();
}

function placeActivity() {
  if (!elements.activity || !elements.messages) return;
  // Until the accepted turn appears in the transcript, progress belongs below it.
  const group = turns.get(activityRun?.turnId)?.section;
  const destination = group?.querySelector(".ai-turn__activity") || elements.body;
  if (elements.activity.parentElement !== destination) destination.append(elements.activity);
}

function beginActivity(turnId = null) {
  globalThis.clearInterval(elapsedTimer); elapsedTimer = null;
  activityRun = { turnId, startedAt: Date.now(), state: "working", stages: new Map() };
  elements.activity.replaceChildren();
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
  globalThis.clearInterval(elapsedTimer); elapsedTimer = null;
}

function renderActivity() {
  if (!activityRun) { elements.activity.replaceChildren(); return; }
  const existing = elements.activity.querySelector(".ai-run");
  const approval = approvalState();
  const card = renderAiActivity(activityRun, { existing,
    workingLabel: approval === "executing" ? "Running approved action" : undefined });
  if (approval === "resolved") card.querySelector(".ai-run-title").textContent = "Answer paused";
  if (!existing) elements.activity.replaceChildren(card);
  if (!elapsedTimer && activityRun.state === "working" && progressVisible()) {
    elapsedTimer = globalThis.setInterval(() => updateElapsed(card, activityRun), 1000);
  }
}

function clearActivity() {
  globalThis.clearInterval(elapsedTimer); elapsedTimer = null;
  activityRun = null;
  renderActivity();
}

function resetConversation() {
  if (pendingProposal || pendingProposalBatch) closeProposalReview();
  invalidateConsoleLink();
  stopProgress();
  interruptedRefresh = false;
  clearActivity();
  progressPollFailures = 0;
  activitySequence = 0; streamingResponse = null;
  attachment.clear();
  turns.clear(); timelineTurnId = null; timelineMessages = []; timelineProposals = []; timelineOperations = [];
  elements.messages.replaceChildren();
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

function actionPresentation(kind) {
  const contract = settings?.actionPolicies?.find(policy => policy.kind === kind);
  return { ...(ACTION_PRESENTATION[kind] || {}), ...(contract || {}) };
}

function proposalWarning(kind) {
  return kind === "migration_resolve"
    ? "Pulling live changes may discard conflicting saved design edits; no live data is deleted."
    : "This action can remove data or database objects. Review every target before applying it.";
}

function renderProposalCards(items) {
  return items.filter(item => item.status === "pending").map(proposal => {
    const reviewable = hasProposalDetails(proposal);
    const reads = reviewable && proposal.actionType === "data_read"
      ? proposal.details.structuredQueries || proposal.details.queries || [proposal.details] : [];
    return `
    <article class="ai-proposal${proposal.destructive ? " destructive" : ""}" data-proposal-id="${escapeHtml(proposal.id)}">
      <small>PROPOSED ${escapeHtml(proposal.actionType.replaceAll("_", " "))}</small><strong>${escapeHtml(proposal.summary)}</strong>
      ${proposal.destructive ? `<p class="ai-warning">${escapeHtml(proposalWarning(proposal.actionType))}</p>` : ""}
      ${actionPresentation(proposal.actionType).scope ? `<p>${escapeHtml(actionPresentation(proposal.actionType).scope)}</p>` : ""}
      ${reads.length ? `<details class="ai-read-sql"><summary>Read queries</summary>${reads.map(query => `<pre><code>${escapeHtml(query.sql ?? JSON.stringify(query, null, 2))}</code></pre>`).join("")}</details>` : ""}
      <footer><button class="ui-button compact" type="button" data-dismiss>Dismiss</button>${reviewable ? `<button class="ui-button compact primary" type="button" data-apply>${escapeHtml(actionPresentation(proposal.actionType).review || "Review action")}</button>` : ""}</footer>
    </article>`;
  }).join("");
}

function proposalDetailsNode(proposal) {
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
  const scope = document.createElement("p"); scope.textContent = actionPresentation(proposal.actionType).scope || ""; wrapper.append(scope);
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

function showProposalDialog(invoker) {
  // The lookup disabled the button. Let showModal remember it for focus restoration.
  invoker.disabled = false;
  invoker.focus({ preventScroll: true });
  openDialog(elements.proposalDialog);
}

function openProposalReview(proposal, invoker) {
  pendingProposalBatch = null;
  pendingProposal = { ...proposal, chatId: chat.id, expectedChatRevision: chat.revision };
  proposalReviewOpenedAt = Date.now();
  globalThis.clearTimeout(proposalArmTimer);
  elements.proposalReview.replaceChildren(proposalDetailsNode(proposal));
  elements.proposalConfirm.textContent = proposal.details?.operation === "working_apply"
    ? "Rebuild working table" : actionPresentation(proposal.actionType).confirm || "Confirm action";
  elements.proposalConfirm.classList.toggle("danger", Boolean(proposal.destructive));
  elements.proposalConfirm.classList.toggle("primary", !proposal.destructive);
  elements.proposalConfirm.disabled = true;
  showProposalDialog(invoker);
  proposalArmTimer = globalThis.setTimeout(() => {
    if (elements.proposalDialog.open && pendingProposal?.id === proposal.id) elements.proposalConfirm.disabled = false;
  }, 350);
}

function openProposalBatchReview(proposals, invoker) {
  closeProposalReview();
  pendingProposalBatch = { chatId: chat.id, turnId: proposals[0].turnId, items: proposals.map(proposal => ({
    proposalId: proposal.id, expectedChatRevision: chat.revision,
    expectedProposalRevision: proposal.revision, proposalDigest: proposal.digest, confirmed: true,
  })) };
  const note = document.createElement("p"); note.className = "ai-warning";
  note.textContent = "One approval covers exactly the actions below. They execute in order and stop on failure. Separate service actions are not one transaction: completed actions remain applied if a later action fails. Each design batch is saved atomically.";
  elements.proposalReview.replaceChildren(note, ...proposals.map(proposalDetailsNode));
  elements.proposalConfirm.textContent = `Approve ${proposals.length} actions`;
  elements.proposalConfirm.classList.toggle("danger", proposals.some(proposal => proposal.destructive));
  elements.proposalConfirm.classList.toggle("primary", !proposals.some(proposal => proposal.destructive));
  elements.proposalConfirm.disabled = true;
  proposalReviewOpenedAt = Date.now();
  showProposalDialog(invoker);
  proposalArmTimer = globalThis.setTimeout(() => {
    if (elements.proposalDialog.open && pendingProposalBatch) elements.proposalConfirm.disabled = false;
  }, 350);
}

function closeProposalReview() {
  globalThis.clearTimeout(proposalArmTimer);
  proposalArmTimer = null;
  proposalReviewOpenedAt = 0;
  pendingProposal = null;
  pendingProposalBatch = null;
  elements.proposalConfirm.disabled = true;
  closeDialog(elements.proposalDialog);
  elements.proposalReview.replaceChildren();
}

function renderOperationCards(items, proposalItems) {
  const summaries = new Map(proposalItems.map(item => [item.id, item.summary]));
  return [...items].sort((left, right) => String(left.createdAt).localeCompare(String(right.createdAt))).map(operation => {
    const summary = summaries.get(operation.proposalId) || operation.kind.replaceAll("_", " "); let action = "";
    if (operation.kind === "data_read" && operation.status === "succeeded") action = `<button class="ui-button compact" type="button" data-show-result>Show rows</button>`;
    else if (operation.kind === "console_script" && operation.status === "succeeded") action = "<button class=\"ui-button compact\" type=\"button\" data-open-console>Open Console</button>";
    const presentation = actionPresentation(operation.kind);
    const status = operation.status === "succeeded" ? presentation?.completed || "SUCCEEDED" : operation.status.toUpperCase();
    const scope = operation.status === "succeeded" ? presentation?.scope : "";
    const receipt = operation.resultSummary;
    const recovery = operation.kind === "migration_reconcile" && receipt ? `<dl class="ai-proposal-review__metadata"><dt>Database transaction</dt><dd>${escapeHtml((receipt.commitOutcome || "not confirmed").replaceAll("_", " "))}</dd><dt>Workspace synchronization</dt><dd>${escapeHtml(receipt.syncStatus || "not confirmed")}</dd></dl>${receipt.reconcileRequired ? "<p class=\"ai-warning\">Further reconciliation is required; do not assume the migration committed.</p>" : ""}` : "";
    return `<article class="ai-operation${operation.status === "failed" ? " failed" : ""}" data-operation-id="${escapeHtml(operation.id)}" data-proposal-id="${escapeHtml(operation.proposalId)}"><small>${escapeHtml(status)}</small><strong>${escapeHtml(summary)}</strong>${scope ? `<p>${escapeHtml(scope)}</p>` : ""}${recovery}${operation.errorMessage ? `<p>${escapeHtml(operation.errorMessage)}</p>` : ""}${action ? `<footer>${action}</footer>` : ""}<div class="ai-operation__result"></div></article>`;
  }).join("");
}

function defaultModel() {
  return models.find(item => item.providerId === settings?.defaultProviderId && item.id === settings?.defaultModelId) || models[0] || null;
}

function defaultCapabilities() {
  return { liveCatalog: false, structuredDataRead: false, monitorQueries: false, ...permissionValues({}, settings?.permissionActions || []), ...(settings?.defaultCapabilities || {}) };
}

function safeExternalUrl(value) {
  try {
    const url = new URL(value);
    return ["http:", "https:"].includes(url.protocol) ? url.href : "";
  } catch {
    return "";
  }
}

function clearProviderLogin() {
  globalThis.clearTimeout(loginTimer);
  providerLogin = null;
}

async function pollProviderLogin(login) {
  try {
    const state = await requestJson(`/api/v1/ai/prototype/logins/${encodeURIComponent(login.id)}`);
    if (providerLogin !== login) return;
    if (state.status === "succeeded") {
      clearProviderLogin(); await refreshProviderStatus();
      elements.settingsStatus.textContent = "Codex connected to your account."; return;
    }
    if (state.status !== "pending") throw new Error(state.message || "Sign-in expired. Connect again.");
    Object.assign(login, { userCode: state.userCode, verificationUrl: state.verificationUrl });
    renderProviders();
    loginTimer = globalThis.setTimeout(() => void pollProviderLogin(login), 2000);
  } catch (error) {
    if (providerLogin !== login) return;
    clearProviderLogin(); renderProviders(); elements.settingsStatus.textContent = error.message;
  }
}

function codexConnection() {
  const section = document.createElement("div"); section.className = "ai-auth-form";
  if (providerLogin) {
    const login = providerLogin;
    const copy = document.createElement("p");
    copy.textContent = login.userCode ? "Enter this code at OpenAI to connect your account:" : "Preparing device sign-in…";
    section.append(copy);
    if (login.userCode) {
      const code = document.createElement("strong"); code.textContent = login.userCode; section.append(code);
      const url = safeExternalUrl(login.verificationUrl);
      if (url) { const link = document.createElement("a"); link.href = url; link.target = "_blank"; link.rel = "noopener noreferrer"; link.textContent = "Continue at OpenAI"; section.append(link); }
    }
    const cancel = document.createElement("button"); cancel.type = "button"; cancel.className = "ui-button compact"; cancel.textContent = "Cancel sign-in";
    cancel.disabled = !login.id;
    cancel.addEventListener("click", async () => {
      cancel.disabled = true;
      try {
        await requestJson(`/api/v1/ai/prototype/logins/${encodeURIComponent(login.id)}`, { method: "DELETE" });
        if (providerLogin === login) { clearProviderLogin(); renderProviders(); elements.settingsStatus.textContent = "Sign-in cancelled."; }
      } catch (error) { elements.settingsStatus.textContent = error.message; cancel.disabled = false; }
    });
    section.append(cancel);
  } else {
    const connect = document.createElement("button"); connect.type = "button"; connect.className = "ui-button compact primary"; connect.textContent = "Connect Codex";
    connect.addEventListener("click", async () => {
      const login = {}; providerLogin = login; renderProviders(); elements.settingsStatus.textContent = "Preparing device sign-in…";
      try {
        const result = await requestJson("/api/v1/ai/prototype/login", { method: "POST" });
        if (providerLogin !== login) return;
        login.id = result.id; renderProviders(); void pollProviderLogin(login);
      } catch (error) { clearProviderLogin(); renderProviders(); elements.settingsStatus.textContent = error.message; }
    });
    section.append(connect);
  }
  return section;
}

function apiKeyConnection(provider) {
  const form = document.createElement("form"); form.className = "ai-auth-form";
  const details = apiKeyProviderDetails[provider.id];
  const label = document.createElement("label"); const copy = document.createElement("span"); copy.textContent = details.label;
  const key = document.createElement("input"); key.type = "password"; key.required = true; key.autocomplete = "off"; label.append(copy, key);
  const submit = document.createElement("button"); submit.type = "submit"; submit.className = "ui-button compact primary"; submit.textContent = "Connect";
  form.append(label, submit);
  form.addEventListener("submit", async event => {
    event.preventDefault(); submit.disabled = true;
    try {
      await requestJson(`/api/v1/ai/credentials/${encodeURIComponent(provider.id)}`, { method: "POST", body: { apiKey: key.value } });
      key.value = ""; await refreshProviderStatus(); elements.settingsStatus.textContent = `${provider.name} connected.`;
    } catch (error) { elements.settingsStatus.textContent = error.message; submit.disabled = false; }
  });
  return form;
}

function renderProviders() {
  if (!elements.providerList) return;
  const providers = runtime?.providers || [];
  if (!providers.length) {
    const empty = document.createElement("p"); empty.className = "ai-provider-empty"; empty.textContent = runtime?.message || "No model providers are available."; elements.providerList.replaceChildren(empty); return;
  }
  elements.providerList.replaceChildren(...providers.map(provider => {
    const card = document.createElement("details"); card.className = "ai-provider-card";
    card.open = (!models.length && providers.length === 1) || (providerLogin && provider.id === "openai-codex") || provider.id === (chat?.providerId || settings?.defaultProviderId);
    const heading = document.createElement("summary"); heading.className = "ai-provider-heading";
    const name = document.createElement("strong"); name.textContent = provider.name;
    const state = document.createElement("span"); state.className = `ai-provider-state${provider.available ? " connected" : ""}`;
    state.textContent = providerConnectionState(provider);
    const caret = document.createElement("span"); caret.className = "ai-provider-caret"; caret.textContent = "⌄";
    heading.append(name, state, caret); card.append(heading);
    if (provider.privacy || provider.privacyNotice) {
      const privacy = document.createElement("p"); privacy.className = "ai-provider-empty"; privacy.textContent = provider.privacy || provider.privacyNotice; card.append(privacy);
    }
    if (provider.id === "opencode") {
      const notice = document.createElement("p"); notice.className = "ai-provider-empty"; notice.textContent = zenConnectionNotice; card.append(notice);
    } else if (provider.id === "instance-codex") {
      const notice = document.createElement("p"); notice.className = "ai-provider-empty"; notice.textContent = `${sharedCodexConnectionNotice} ${sharedCodexPolicy(provider)}`; card.append(notice);
    } else if (provider.authenticated && ["openai-codex", "openai"].includes(provider.id)) {
      const disconnect = document.createElement("button"); disconnect.type = "button"; disconnect.className = "ui-button compact"; disconnect.textContent = "Disconnect";
      disconnect.addEventListener("click", async () => {
        disconnect.disabled = true;
        try {
          await requestJson(`/api/v1/ai/credentials/${encodeURIComponent(provider.id)}`, { method: "DELETE" });
          await refreshProviderStatus(); elements.settingsStatus.textContent = `${provider.name} disconnected.`;
        } catch (error) { elements.settingsStatus.textContent = error.message; disconnect.disabled = false; }
      }); card.append(disconnect);
    } else if (provider.id === "openai-codex") card.append(codexConnection());
    else if (apiKeyProviderDetails[provider.id]) card.append(apiKeyConnection(provider));
    return card;
  }));
}

async function refreshProviderStatus({ refresh = false } = {}) {
  const settingsSelection = elements.settingsModel.value.split("\u0000");
  runtime = await requestJson(aiStatusPath("schemii", workspaceId(), refresh), { timeoutMs: refresh ? 20_000 : 10_000 }); models = availableModels(runtime);
  loadModelOptions(elements.settingsModel, settingsSelection[0] || chat?.providerId || settings?.defaultProviderId, settingsSelection[1] || chat?.modelId || settings?.defaultModelId);
  populateScopedReasoningOptions(elements.settingsReasoning, runtime, selectedModel(elements.settingsModel), elements.settingsReasoning.value || chat?.reasoningEffort || settings?.defaultReasoningEffort || "default", chat?.status === "working");
  renderProviders(); updateContextControls();
  const empty = elements.messages.querySelector(".ai-empty-state");
  if (empty && !loadFailed) empty.replaceWith(emptyTranscript());
  if (refresh && (runtime.healthy === false || runtime.providers?.some(provider => provider.catalogError))) {
    throw new Error(runtime.message || "Could not check available models. Try again.");
  }
}

async function createConversation({ model = defaultModel(), capabilities = defaultCapabilities(), reasoningEffort = chat?.reasoningEffort || settings?.defaultReasoningEffort || "default", title = "New conversation" } = {}) {
  if (!model) throw new Error("No AI model is configured for this deployment.");
  chat = await requestJson(`/api/v1/schemii/workspaces/${workspaceId()}/ai/chats`, { method: "POST", body: { providerId: model.providerId, modelId: model.id, title, capabilities, reasoningEffort: reasoningForSelection(runtime, model, reasoningEffort) } });
  chats = [chat, ...chats.filter(item => item.id !== chat.id)];
  resetConversation();
  updateContextControls(); renderTimeline([], [], []); return chat;
}

async function loadAssistant() {
  const workspace = workspaceId(); if (!workspace) throw new Error("Open a workspace first.");
  let list;
  [design, settings, runtime, list] = await Promise.all([
    requestJson(`/api/v1/schemii/workspaces/${workspace}/design`), requestJson("/api/v1/schemii/ai/settings"), requestJson(aiStatusPath("schemii", workspace)),
    requestJson(`/api/v1/schemii/ai/chats?workspaceId=${encodeURIComponent(workspace)}`),
  ]);
  models = availableModels(runtime);
  chats = list.chats;
  const next = chats.find(item => item.id === chat?.id) || chats[0] || null;
  if (next?.id !== chat?.id) resetConversation();
  chat = next;
  if (!chat && !modelIssue(runtime, models, defaultModel())) await createConversation();
  else if (!chat) renderTimeline([], [], []);
  updateContextControls();
}

function applyActivityPage(page, initial) {
  activitySequence = page.nextSequence;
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
  if (approval !== "resolved" && !chat?.approvalInFlight) activityRun?.stages.delete("capacity");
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

let progressPollFailures = 0;
let progressRead = null;
let interruptedRefresh = false;

function progressVisible() {
  return !document.hidden && elements.panel.classList.contains("open");
}

function stopProgress() {
  globalThis.clearTimeout(pollTimer); pollTimer = null;
  progressRead?.abort();
  progressRead = null;
}

function pauseProgress() {
  interruptedRefresh ||= Boolean(progressRead);
  stopProgress();
  globalThis.clearInterval(elapsedTimer); elapsedTimer = null;
}

function resumeProgress() {
  if (!progressVisible() || !chat || progressRead || pollTimer || loadFailed) return;
  if (interruptedRefresh || needsProgress()) void checkProgress(true);
}

function scheduleProgressPoll(first) {
  if (!progressVisible() || !needsProgress()) return;
  // One early check for the first token, then the normal active-turn cadence.
  const delay = progressPollFailures ? Math.min(10000, 1000 * 2 ** progressPollFailures) : first ? 200 : 700;
  pollTimer = globalThis.setTimeout(() => void checkProgress(false), delay);
}

async function checkProgress(snapshot) {
  const chatId = chat.id;
  try {
    await refresh({ snapshot });
  } catch (error) {
    if (chat?.id !== chatId || !progressVisible()) return;
    if (!needsProgress() || [401, 403, 404].includes(error.status)) {
      if ([401, 403, 404].includes(error.status)) resetConversation();
      showRefreshFailure("Couldn’t refresh this conversation.");
      return;
    }
    progressPollFailures += 1;
    setAssistantStatus(elements.status, "Reconnecting");
    setNotice("Connection interrupted. Checking progress again…", "error");
    scheduleProgressPoll(false);
  }
}

async function readProgress(current, snapshot, signal) {
  const chatId = current.id;
  const cursor = streamingResponse?.streamId
    ? `&streamId=${encodeURIComponent(streamingResponse.streamId)}&offset=${streamingResponse.offset}` : "";
  // Ask for the receipt even if the action finished and the turn resumed
  // without a new event. An unchanged execution can omit the whole timeline.
  const approval = snapshot ? null : activeApproval();
  const execution = approval?.status === "executing" ? `&executingProposalId=${encodeURIComponent(approval.id)}` : "";
  const view = snapshot || execution || current.approvalInFlight ? "snapshot" : "progress";
  const page = await requestJson(`/api/v1/schemii/ai/chats/${chatId}/activity?after=${activitySequence}&view=${view}&revision=${current.revision}${cursor}${execution}`, { signal });
  if (page.status) return page;

  // Older servers return the original events-only page for an unknown view.
  // Observe status before requesting that server's committed transcript.
  const root = `/api/v1/schemii/ai/chats/${chatId}`;
  page.chat = await requestJson(root, { signal });
  page.status = page.chat.status;
  const full = view === "snapshot" || page.status !== "working";
  const actions = full || page.events.some(event => ["query", "analysis"].includes(event.payload?.stage));
  const [history, proposals, operations, transient, stream] = await Promise.all([
    full && requestJson(`${root}/messages`, { signal }),
    actions && requestJson(`${root}/proposals`, { signal }),
    actions && requestJson(`${root}/operations`, { signal }),
    full && requestJson(`${root}/transient-responses`, { signal }),
    page.status === "working" && requestJson(`/api/v1/schemii/ai/chats/${chatId}/stream`, { signal }),
  ]);
  return { ...page, messages: history?.messages, responses: transient?.responses,
    proposals: proposals?.proposals, operations: operations?.operations, stream };
}

function sameActions(before, after) {
  return before.length === after.length && before.every((item, index) =>
    item.id === after[index].id && item.revision === after[index].revision && item.status === after[index].status
    && item.digest === after[index].digest && hasProposalDetails(item) === hasProposalDetails(after[index]));
}

async function refresh({ snapshot = true } = {}) {
  stopProgress();
  if (!chat) return;
  if (!progressVisible()) { interruptedRefresh = true; return; }
  const current = chat;
  const controller = new AbortController();
  progressRead = controller;
  interruptedRefresh = false;
  try {
    const page = await readProgress(current, snapshot, controller.signal);
    if (controller.signal.aborted || chat !== current) return;
    // Access can change without a revision bump. Retire stale decisions before
    // waiting for a design refresh, including a dialog which is already armed.
    const proposalsChanged = page.proposals && !sameActions(timelineProposals, page.proposals);
    if (proposalsChanged && (pendingProposal || pendingProposalBatch) && !reviewStillValid(page.proposals)) closeProposalReview();
    if (proposalsChanged && timelineProposals.some(item => item.status === "pending")) {
      timelineProposals = timelineProposals.filter(item => item.status !== "pending");
      for (const node of elements.messages.querySelectorAll(".ai-proposal, [data-review-batch]")) node.remove();
    }
    // Another tab may have completed one turn and begun the next between ticks.
    if (!page.messages && activityRun?.turnId && page.turnId && page.turnId !== activityRun.turnId) {
      return refresh();
    }
    if (page.messages) {
      await refreshChangedDesign(current.id, page.operations);
      if (controller.signal.aborted || chat !== current) return;
    }
    if (progressPollFailures) { setNotice(""); updateStatus(); }
    progressPollFailures = 0;
    const regroup = page.messages || proposalsChanged || (page.proposals && !sameActions(timelineOperations, page.operations));
    const activityChanged = page.events.length || page.messages || !activityRun
      || (page.turnId && activityRun.turnId !== page.turnId) || (!activityRun.turnId && page.stream?.turnId);
    const streamChanged = page.stream?.text || (streamingResponse && streamingResponse.streamId !== page.stream?.streamId);
    const follow = (regroup || activityChanged || streamChanged) && nearBottom(elements.body);
    chat = { ...(page.chat || current), status: page.status, approvalInFlight: page.approvalInFlight };
    if (regroup) {
      const transient = new Map((page.responses || []).map(item => [item.turnId, item]));
      const messages = page.messages?.map(message => {
        const response = message.role === "assistant" && transient.get(message.turnId);
        return response ? { ...message, text: response.text, transient: true } : message;
      });
      renderTimeline(messages || timelineMessages, page.proposals, page.operations, page.turnId);
    }
    if (activityChanged) applyActivityPage(page, activitySequence === 0);
    else activitySequence = page.nextSequence;
    if (regroup || streamChanged) renderStream(page.stream);
    if (page.messages || current.revision !== chat.revision) updateContextControls();
    if (follow) elements.body.scrollTop = elements.body.scrollHeight;
    if (needsProgress()) scheduleProgressPoll(chat.status === "working" && snapshot && !streamingResponse);
    else if (!snapshot && chat.status === "failed") await refreshProviderStatus();
    return page.operations ?? [];
  } catch (error) {
    if (!controller.signal.aborted) throw error;
  } finally {
    if (progressRead === controller) progressRead = null;
  }
}

function showRefreshFailure(message, onRetry = openAssistant) {
  loadFailed = true;
  globalThis.clearInterval(elapsedTimer); elapsedTimer = null;
  setNotice(message, "error");
  const retry = element("button", { className: "ui-button", type: "button", text: "Retry" });
  retry.onclick = () => { retry.disabled = true; return onRetry(); };
  elements.notice.append(retry);
  updateContextControls();
}

async function refreshAfterDecision(chatId, { recovery, error } = {}) {
  if (chat?.id !== chatId) return;
  if (recovery && !loadFailed) setNotice(recovery.initial.message, recovery.initial.tone);
  else if (error) setNotice(error.message || "Check the current action status.", "error");
  // Only a fresh transcript can offer another decision.
  for (const control of elements.messages.querySelectorAll(".ai-proposal footer, [data-review-batch]")) control.remove();
  const previous = elements.notice.firstChild;
  const operations = await refresh().catch(() => null);
  if (chat?.id !== chatId) return;
  const unchanged = previous === elements.notice.firstChild;
  const result = recovery?.report(operations, unchanged ? null : elements.notice.textContent);
  if (!operations) {
    const warning = result?.message ?? "Couldn’t refresh the conversation.";
    return showRefreshFailure(warning, () => refreshAfterDecision(chatId, { recovery }));
  }
  if (result) setNotice(result.message, result.tone);
  else if (unchanged && (loadFailed || (error && approvalState() === "executing"))) setNotice("");
  if (loadFailed) {
    loadFailed = false;
    updateContextControls();
    elements.input.focus({ preventScroll: true });
  }
}

function showError(error) {
  setNotice(error.message || "The assistant request failed.", "error");
  setAssistantStatus(elements.status, "Error");
}

async function openAssistant() {
  elements.panel.classList.add("open"); elements.panel.removeAttribute("inert"); elements.panel.setAttribute("aria-hidden", "false"); elements.button.setAttribute("aria-expanded", "true");
  if (loading || sending || changingModel) return;
  elements.messages.querySelector(".ai-empty-state")?.remove();
  loading = true; loadFailed = false;
  updateContextControls(); setNotice("Loading the current workspace context…");
  try {
    await loadAssistant();
    await refresh();
    setNotice("");
    return true;
  } catch (error) {
    loadFailed = true;
    setNotice("");
    if (elements.messages.querySelector(".ai-turn")) {
      showRefreshFailure("Couldn’t refresh this conversation.");
    } else {
      elements.messages.replaceChildren(assistantEmpty({
        issue: { title: "Couldn’t load the assistant", description: error.message || "Check the connection and try again.", retry: true },
        onRetry: openAssistant,
      }));
    }
  } finally {
    loading = false;
    updateContextControls();
    if (elements.panel.classList.contains("open")) {
      const action = elements.panel.querySelector(".ai-assistant__notice button, .ai-empty-state .primary");
      (action || elements.input).focus({ preventScroll: true });
    }
  }
}

function closeAssistant() {
  attachment.clear();
  if (elements.panel.contains(document.activeElement)) elements.button.focus({ preventScroll: true });
  elements.panel.classList.remove("open"); elements.panel.setAttribute("aria-hidden", "true"); elements.panel.setAttribute("inert", ""); elements.button.setAttribute("aria-expanded", "false");
  pauseProgress();
}

function openDialog(dialog) { if (!dialog.open) dialog.showModal(); }
function closeDialog(dialog) { if (dialog.open) dialog.close(); }

let permissionEditor = null;
let settingsSaving = false;
const refreshContextSelection = bindContextSelection(elements.settingsForm.querySelector("[data-context-permissions]"));

function fillSettings() {
  loadModelOptions(elements.settingsModel, chat?.providerId || settings?.defaultProviderId, chat?.modelId || settings?.defaultModelId);
  elements.settingsModel.disabled = chat?.status === "working";
  populateScopedReasoningOptions(elements.settingsReasoning, runtime, selectedModel(elements.settingsModel), chat?.reasoningEffort || settings?.defaultReasoningEffort || "default", chat?.status === "working");
  const capabilities = chat?.capabilities || defaultCapabilities();
  permissionEditor = renderPermissionBundles(elements.permissionActions, settings?.permissionActions || [], capabilities.actionModes);
  for (const name of ["liveCatalog", "structuredDataRead", "monitorQueries"]) elements.settingsForm.elements[name].checked = Boolean(capabilities[name]);
  refreshContextSelection();
  elements.settingsStatus.textContent = chat?.status === "working" || chat?.status === "waiting_approval"
    ? "Saving settings stops the current turn and clears pending approvals."
    : "Permission changes apply to this conversation and become the default for new ones.";
  renderProviders();
}

async function openSettings() {
  let providerError = null;
  try {
    if (!settings || !runtime) await loadAssistant();
    else await refreshProviderStatus();
  } catch (error) {
    if (!settings || !runtime) { showError(error); return; }
    providerError = error;
  }
  fillSettings();
  const providers = elements.providerList.closest(".ai-provider-settings");
  if (models.length) elements.settingsForm.after(providers);
  else elements.settingsForm.before(providers);
  openDialog(elements.settingsDialog);
  if (providerError) elements.settingsStatus.textContent = `Provider status could not be refreshed: ${providerError.message}`;
}

function renderHistory() {
  if (!chats.length) {
    const empty = document.createElement("p"); empty.className = "ai-history-empty"; empty.textContent = "No saved conversations yet."; elements.historyList.replaceChildren(empty); return;
  }
  elements.historyList.replaceChildren(...chats.map(item => {
    const row = document.createElement("article"); row.className = `ai-history-item${item.id === chat?.id ? " current" : ""}`; row.dataset.chatId = item.id;
    const open = document.createElement("button"); open.type = "button"; open.className = "ai-history-open";
    const title = document.createElement("strong"); title.textContent = item.title;
    const meta = document.createElement("span"); meta.textContent = `${item.modelId} · ${formatDate(item.updatedAt)}`; open.append(title, meta);
    const current = document.createElement("span"); current.className = "ai-history-current"; current.textContent = item.id === chat?.id ? "CURRENT" : "";
    const rename = createIconButton({ icon: "edit", label: `Rename ${item.title}`, className: "compact" }); rename.dataset.rename = "";
    const remove = createIconButton({ icon: "delete", label: `Delete ${item.title}`, className: "compact danger" }); remove.dataset.delete = "";
    row.append(open, current, rename, remove); return row;
  }));
}

function beginHistoryRename(row, item) {
  const form = document.createElement("form"); form.className = "ai-history-rename-form";
  const input = document.createElement("input"); input.type = "text"; input.value = item.title; input.maxLength = 80; input.required = true; input.setAttribute("aria-label", "Conversation name");
  const save = createIconButton({ icon: "check", label: "Save conversation name", className: "compact primary" }); save.type = "submit";
  const cancel = createIconButton({ icon: "close", label: "Cancel rename", className: "compact" });
  form.append(input, save, cancel); row.replaceChildren(form); input.focus(); input.select();
  cancel.addEventListener("click", renderHistory);
  form.addEventListener("submit", async event => {
    event.preventDefault(); const title = input.value.trim(); if (!title || title === item.title) { renderHistory(); return; }
    save.disabled = true;
    let updated;
    try {
      updated = await requestJson(`/api/v1/schemii/ai/chats/${item.id}`, { method: "PATCH", body: { expectedRevision: item.revision, title } });
    } catch (error) {
      save.disabled = false; input.setCustomValidity(error.message); input.reportValidity(); return;
    }
    chats = chats.map(value => value.id === item.id ? updated : value);
    renderHistory();
    if (chat?.id === item.id) { chat = updated; await checkProgress(true); }
  });
}

function requestConversationDelete(item) {
  pendingDeleteChatId = item.id;
  elements.deleteCopy.textContent = `“${item.title}” and its saved messages will be removed. This cannot be undone.`;
  closeDialog(elements.historyDialog);
  openDialog(elements.deleteDialog);
}

async function openHistory() {
  try {
    const list = await requestJson(`/api/v1/schemii/ai/chats?workspaceId=${encodeURIComponent(workspaceId())}`); chats = list.chats; renderHistory(); openDialog(elements.historyDialog);
  } catch (error) { showError(error); }
}

async function switchConversation(id) {
  if (id === chat?.id) { closeDialog(elements.historyDialog); return; }
  chat = chats.find(item => item.id === id) || await requestJson(`/api/v1/schemii/ai/chats/${id}`);
  resetConversation(); updateContextControls(); closeDialog(elements.historyDialog); setNotice(`Opened “${chat.title}”.`); await refresh();
}

async function showQueryResult(operationId) {
  const card = elements.messages.querySelector(`[data-operation-id="${operationId}"]`); const target = card?.querySelector(".ai-operation__result"); if (!target) return;
  const chatId = chat.id;
  target.innerHTML = "<p>Loading temporary rows…</p>";
  try {
    const page = await requestJson(`/api/v1/schemii/ai/chats/${chatId}/operations/${operationId}/query-result`);
    if (chat?.id !== chatId) return;
    target.innerHTML = (page.results || [page]).map((result, index) => {
      const rows = result.rows || []; const columns = result.columns || [];
      const title = `<strong>${escapeHtml(result.label || `Query ${index + 1}`)}</strong>${result.executedAt ? `<time>${escapeHtml(formatDate(result.executedAt))}</time>` : ""}`;
      if (result.released) return `<section class="ai-result-set">${title}<p class="ai-freshness">${escapeHtml(result.message || "These temporary rows have been released.")}</p><p class="ai-result-note">Ask the assistant to rerun this query. The new result may differ.</p></section>`;
      if (result.errorMessage) return `<section class="ai-result-set">${title}<p class="ai-warning">${escapeHtml(result.errorMessage)}</p></section>`;
      const table = rows.length ? `<div class="ai-query-result" tabindex="0" aria-label="Scrollable query results"><table><thead><tr>${columns.map(column => `<th scope="col">${escapeHtml(column.name)}</th>`).join("")}</tr></thead><tbody>${rows.map(row => `<tr>${row.map(value => `<td>${escapeHtml(displayCell(value))}</td>`).join("")}</tr>`).join("")}</tbody></table></div>` : "<p class=\"ai-result-note\">Query returned no rows.</p>";
      return `<section class="ai-result-set">${title}${result.freshnessNotice ? `<p class="ai-freshness">${escapeHtml(result.freshnessNotice)}</p>` : ""}${table}<p class="ai-result-note">${rows.length} temporary row${rows.length === 1 ? "" : "s"} shown${result.sampled || result.truncated ? " · partial result" : ""}. Rows are not saved by Schemii.</p></section>`;
    }).join("") || "<p class=\"ai-result-note\">No query results are available.</p>";
  } catch (error) { target.innerHTML = `<p class="ai-warning">${escapeHtml(error.message)}</p>`; }
}

// Progress updates replace the chat object. Pin its identity and invalidate
// outstanding requests even if the user leaves and then returns to this chat.
function beginConsoleLink() {
  invalidateConsoleLink();
  if (!chat?.workspaceId || chat.workspaceId !== consoleWorkspaceId || chat.workspaceId !== workspaceId()) {
    setNotice("Reopen the assistant in the original workspace to open this SQL draft.", "error");
    return null;
  }
  pendingConsoleLink = { chatId: chat.id, workspaceId: chat.workspaceId };
  return pendingConsoleLink;
}

function currentConsoleLink(link) {
  return link === pendingConsoleLink && chat?.id === link.chatId
    && chat.workspaceId === link.workspaceId && workspaceId() === link.workspaceId;
}

function invalidateConsoleLink() {
  if (pendingConsoleLink?.showingRecovery) setNotice("");
  pendingConsoleLink = null;
}

function offerSqlCopy(link, sql) {
  const limit = MAX_LINKED_SQL_LENGTH.toLocaleString("en-US");
  const explain = message => {
    setNotice(message);
    link.showingRecovery = true;
  };
  explain(`This draft exceeds the ${limit}-character link limit. Copy the full SQL and paste it into a new query in this workspace. Nothing ran.`);
  const copy = document.createElement("button");
  copy.type = "button";
  copy.className = "ui-button compact";
  copy.textContent = "Copy full SQL";
  elements.notice.append(copy);
  const current = () => currentConsoleLink(link) && elements.notice.contains(copy);
  copy.onclick = async () => {
    if (!current()) return;
    copy.disabled = true;
    try {
      await navigator.clipboard.writeText(sql);
      if (current()) explain("Full SQL copied. Paste it into a new query in this workspace and review it before running.");
    } catch {
      if (!current()) return;
      explain("Clipboard access failed. Copy the selected SQL manually and paste it into a new query.");
      const text = document.createElement("textarea");
      text.setAttribute("aria-label", "Full SQL draft");
      text.readOnly = true;
      text.spellcheck = false;
      text.value = sql;
      elements.notice.append(text);
      text.focus();
      text.select();
    }
  };
}

function openConsole(link, operation, proposal) {
  if (!currentConsoleLink(link) || !proposal || proposal.actionType !== "console_script" || !proposal.details?.sql) return;
  if (operation.kind !== "console_script" || operation.status !== "succeeded"
    || operation.chatId !== link.chatId || proposal.chatId !== link.chatId || operation.proposalId !== proposal.id
    || (operation.resourceId != null && operation.resourceId !== link.workspaceId)) return;
  const sql = proposal.details.sql;
  if (sql.length > MAX_LINKED_SQL_LENGTH) return offerSqlCopy(link, sql);
  const url = new URL(location.href);
  url.searchParams.set("workspace", link.workspaceId);
  url.searchParams.set("layer", "sql");
  for (const key of ["table", "tableId", "view", "viewId", "viewKind"]) url.searchParams.delete(key);
  url.hash = new URLSearchParams({ sql }).toString();
  location.href = url.toString();
}

elements.button?.addEventListener("click", () => void openAssistant());
elements.close?.addEventListener("click", closeAssistant);
elements.panel?.addEventListener("keydown", event => {
  if (event.key === "Escape" && !event.defaultPrevented) { event.preventDefault(); closeAssistant(); }
});
elements.input?.addEventListener("input", () => { draftRevision++; updateSend(); });
elements.settingsButton?.addEventListener("click", () => void openSettings());
elements.permissions?.addEventListener("click", () => void openSettings());
elements.historyButton?.addEventListener("click", () => void openHistory());
elements.newButton?.addEventListener("click", async () => {
  try { await createConversation({ model: selectedModel() || defaultModel(), capabilities: chat?.capabilities || defaultCapabilities() }); setNotice("Started a new conversation. Your previous conversation remains in history."); await refresh(); elements.input.focus(); } catch (error) { showError(error); }
});

async function changePreference(model, reasoningEffort, message) {
  if (!model || changingModel) return;
  changingModel = true;
  const controls = [elements.model, elements.reasoning, elements.send, elements.settingsButton,
    elements.permissions, elements.newButton, elements.historyButton];
  controls.forEach(control => { control.disabled = true; });
  try {
    if (!chat) await createConversation({ model, reasoningEffort });
    else {
      const result = await requestJson(`/api/v1/schemii/ai/chats/${chat.id}/preferences`, {
        method: "PUT",
        body: {
          expectedSettingsRevision: settings.revision, expectedChatRevision: chat.revision,
          providerId: model.providerId, modelId: model.id, capabilities: chat.capabilities, reasoningEffort,
        },
      });
      settings = result.settings; chat = result.chat;
    }
    setNotice(message);
    await refresh();
    elements.input.focus();
  } catch (error) { showError(error); }
  finally { changingModel = false; updateContextControls(); }
}

elements.model?.addEventListener("change", () => {
  const model = selectedModel();
  if (!model || (model.providerId === chat?.providerId && model.id === chat?.modelId)) return;
  const effort = reasoningForSelection(runtime, model, chat?.reasoningEffort || settings?.defaultReasoningEffort);
  void changePreference(model, effort, `Switched to ${model.name}. Conversation retained.`);
});
elements.settingsModel?.addEventListener("change", () => {
  const model = selectedModel(elements.settingsModel);
  populateScopedReasoningOptions(elements.settingsReasoning, runtime, model, reasoningForSelection(runtime, model, elements.settingsReasoning.value));
});
elements.reasoning?.addEventListener("change", () => {
  void changePreference(selectedModel(), elements.reasoning.value, "Reasoning level saved for your next message.");
});

elements.input?.addEventListener("keydown", event => {
  if (event.key === "Enter" && !event.shiftKey && !event.isComposing) { event.preventDefault(); elements.form.requestSubmit(); }
});

elements.form?.addEventListener("submit", async event => {
  event.preventDefault(); const text = elements.input.value.trim(); if (!text || !chat || elements.send.disabled) return;
  const provider = runtime?.providers?.find(item => item.id === chat.providerId);
  const workingSource = attachment.source;
  if (workingSource && !["openai", "openai-codex"].includes(chat.providerId)) return setNotice("Select a personal OpenAI or Codex model for this working copy.", "error");
  const requiresAcknowledgment = chat.providerId === "opencode";
  if (requiresAcknowledgment && !window.confirm(`${provider?.privacy || provider?.privacyNotice || "OpenCode Zen free models may use prompts and responses for training. Do not send sensitive, private, or confidential data."}\n\nSend this message and the conversation context to this provider?`)) return;
  const draft = elements.input.value, revision = draftRevision;
  const follow = nearBottom(elements.body);
  let sent = false;
  sending = true; elements.input.value = ""; updateContextControls(); beginActivity(); setNotice("");
  if (follow) elements.body.scrollTop = elements.body.scrollHeight;
  try {
    design = await requestJson(`/api/v1/schemii/workspaces/${workspaceId()}/design`);
    const turn = await requestJson(`/api/v1/schemii/ai/chats/${chat.id}/messages`, { method: "POST", body: { text, expectedChatRevision: chat.revision, expectedDesignRevision: design.revision, workingSource, ...(requiresAcknowledgment ? { acknowledgeProviderDataPolicy: true } : {}) } });
    sent = true;
    if (activityRun) { activityRun.turnId = turn.id; renderActivity(); placeActivity(); }
    attachment.clear(); await refresh();
  } catch (error) {
    if (sent) {
      showRefreshFailure("Message sent. Refresh to check the current turn.");
    } else {
      if (revision === draftRevision && !elements.input.value) elements.input.value = draft;
      clearActivity(); showError(error);
    }
  }
  finally { sending = false; updateContextControls(); }
});

elements.settingsForm?.addEventListener("submit", async event => {
  event.preventDefault(); if (settingsSaving) return;
  const model = selectedModel(elements.settingsModel);
  if (!model) {
    elements.settingsStatus.textContent = "Choose an available model before saving.";
    elements.settingsDialog.querySelector(".ai-model-picker input").focus();
    return;
  }
  const capabilities = {
    ...Object.fromEntries(["liveCatalog", "structuredDataRead", "monitorQueries"].map(name => [name, elements.settingsForm.elements[name].checked])),
    ...permissionValues(Object.fromEntries([...elements.permissionActions.querySelectorAll("select[data-permission-action]")].map(control => [control.dataset.permissionAction, control.value])), settings?.permissionActions || []),
  };
  settingsSaving = true;
  const controls = [...elements.settingsDialog.querySelectorAll("input, select, button")];
  const disabled = controls.map(control => control.disabled);
  controls.forEach(control => { control.disabled = true; });
  permissionEditor?.setBusy(true);
  elements.settingsStatus.textContent = "Saving…";
  try {
    if (!chat) await createConversation({ model, capabilities, reasoningEffort: elements.settingsReasoning.value });
    const modelChanged = model.providerId !== chat.providerId || model.id !== chat.modelId;
    const result = await requestJson(`/api/v1/schemii/ai/chats/${chat.id}/preferences`, { method: "PUT", body: { expectedSettingsRevision: settings.revision, expectedChatRevision: chat.revision, providerId: model.providerId, modelId: model.id, capabilities, reasoningEffort: reasoningForSelection(runtime, model, elements.settingsReasoning.value) } });
    settings = result.settings; chat = result.chat;
    updateContextControls(); closeDialog(elements.settingsDialog); setNotice(modelChanged ? `Switched to ${model.name}. Conversation retained; permissions saved.` : "Assistant permissions saved."); await refresh();
  } catch (error) { elements.settingsStatus.textContent = error.message; }
  finally { settingsSaving = false; controls.forEach((control, index) => { control.disabled = disabled[index]; }); permissionEditor?.setBusy(false); }
});

for (const control of document.querySelectorAll("[data-ai-settings-close]")) control.addEventListener("click", () => closeDialog(elements.settingsDialog));
for (const control of document.querySelectorAll("[data-ai-history-close]")) control.addEventListener("click", () => closeDialog(elements.historyDialog));
for (const control of document.querySelectorAll("[data-ai-delete-cancel]")) control.addEventListener("click", () => { pendingDeleteChatId = null; closeDialog(elements.deleteDialog); renderHistory(); openDialog(elements.historyDialog); });
for (const control of document.querySelectorAll("[data-ai-proposal-cancel]")) control.addEventListener("click", closeProposalReview);

elements.proposalConfirm?.addEventListener("click", async () => {
  const proposal = pendingProposal; const batch = pendingProposalBatch;
  if (!chat || (batch || proposal)?.chatId !== chat.id || elements.proposalConfirm.disabled) return;
  if (loadFailed || approvalState() === "executing" || !reviewStillValid(timelineProposals)) return closeProposalReview();
  if (Date.now() - proposalReviewOpenedAt < 350) return;
  const chatId = chat.id;
  const script = proposal?.actionType === "console_script";
  const link = script ? beginConsoleLink() : null;
  if (script && !link) return closeProposalReview();
  elements.proposalConfirm.disabled = true;
  setAssistantStatus(elements.status, "Approving");
  try {
    if (batch) {
      const result = await requestJson(`/api/v1/schemii/ai/chats/${batch.chatId}/proposal-batch/executions`, { method: "POST", body: { items: batch.items } });
      closeProposalReview();
      setNotice(result.message || (result.status === "completed" ? "Approved batch completed." : "Batch stopped. Review completed and unattempted actions."), result.status === "completed" ? "" : "error");
      await refreshAfterDecision(batch.chatId);
      return;
    }
    try { trackApproval(proposal, "sending"); }
    catch (error) { closeProposalReview(); return setNotice(error.message || "Enable browser storage before approving.", "error"); }
    const operation = await requestJson(`/api/v1/schemii/ai/chats/${chatId}/proposals/${proposal.id}/executions`, { method: "POST", body: { expectedChatRevision: proposal.expectedChatRevision, expectedProposalRevision: proposal.revision, proposalDigest: proposal.digest, confirmed: true } });
    if (!link || proposal === pendingProposal) {
      closeProposalReview();
      if (link) openConsole(link, operation, proposal);
    }
    await refreshAfterDecision(chatId, { recovery: workingRecovery(proposal, operation, trackApproval) });
    if (chat?.id === chatId && !loadFailed && operation?.kind === "data_read") await showQueryResult(operation.id);
  } catch (error) {
    if (!link || proposal === pendingProposal) closeProposalReview();
    await refreshAfterDecision(chatId, { error, recovery: workingRecovery(proposal, undefined, trackApproval) });
  }
});

elements.deleteConfirm?.addEventListener("click", async () => {
  const item = chats.find(value => value.id === pendingDeleteChatId); if (!item) return;
  elements.deleteConfirm.disabled = true;
  try {
    await requestJson(`/api/v1/schemii/ai/chats/${item.id}`, { method: "DELETE" }); chats = chats.filter(value => value.id !== item.id);
    if (chat?.id === item.id) {
      resetConversation();
      chat = chats[0] || null;
      if (!chat && !modelIssue(runtime, models, defaultModel())) await createConversation();
      if (chat) await refresh(); else renderTimeline([], [], []);
    }
    pendingDeleteChatId = null; closeDialog(elements.deleteDialog); renderHistory(); openDialog(elements.historyDialog); updateContextControls();
  } catch (error) { showError(error); }
  finally { elements.deleteConfirm.disabled = false; }
});

elements.historyList?.addEventListener("click", async event => {
  const row = event.target.closest("[data-chat-id]"); if (!row) return;
  const item = chats.find(value => value.id === row.dataset.chatId); if (!item) return;
  try {
    if (event.target.closest("[data-delete]")) {
      requestConversationDelete(item); return;
    }
    if (event.target.closest("[data-rename]")) {
      beginHistoryRename(row, item); return;
    }
    if (event.target.closest(".ai-history-open")) await switchConversation(item.id);
  } catch (error) { showError(error); }
});

const decisionSelector = "[data-apply], [data-dismiss], [data-review-batch]";

async function handleProposalAction(button) {
  if (!chat || loadFailed || button.disabled || button.isConnected === false || approvalState() === "executing") return;
  const chatId = chat.id;
  // Submit exactly what was rendered. The server checks the digest, revisions,
  // expiry and authority before execution. Never substitute a newer proposal.
  const controls = elements.messages.querySelectorAll(decisionSelector);
  for (const control of controls) control.disabled = true;
  try {
    const pending = timelineProposals.filter(item => item.status === "pending");
    if (button.hasAttribute("data-review-batch")) {
      const batch = pending.filter(item => item.turnId === button.dataset.reviewBatch);
      if (batch.length < 2) await refresh();
      else if (batch.every(hasProposalDetails)) openProposalBatchReview(batch, button);
      return;
    }
    const id = button.closest("[data-proposal-id]").dataset.proposalId;
    const proposal = pending.find(item => item.id === id);
    if (!proposal) return;
    const path = `/api/v1/schemii/ai/chats/${chatId}/proposals/${proposal.id}`;
    if (button.hasAttribute("data-dismiss")) {
      setAssistantStatus(elements.status, "Dismissing");
      await requestJson(path, { method: "DELETE" });
    } else if (!hasProposalDetails(proposal)) {
      return;
    } else if (proposal.actionType === "data_read") {
      setAssistantStatus(elements.status, "Approving");
      await requestJson(`${path}/executions`, { method: "POST", body: { expectedChatRevision: chat.revision, expectedProposalRevision: proposal.revision, proposalDigest: proposal.digest, confirmed: true } });
    } else {
      openProposalReview(proposal, button);
      return;
    }
    await refreshAfterDecision(chatId);
  } catch (error) {
    await refreshAfterDecision(chatId, { error });
  } finally {
    for (const control of controls) control.disabled = false;
  }
}

elements.body?.addEventListener("click", async event => {
  const decision = event.target.closest(decisionSelector);
  if (decision) return handleProposalAction(decision);
  const continueTurn = event.target.closest("[data-continue-turn]");
  if (continueTurn) {
    const chatId = chat.id;
    continueTurn.disabled = true;
    setAssistantStatus(elements.status, "Resuming");
    try {
      const result = await requestJson(`/api/v1/schemii/ai/chats/${chatId}/continue`, { method: "POST" });
      if (chat?.id === chatId && result.resumed) setNotice("");
      await refreshAfterDecision(chatId);
      if (chat?.id === chatId && !loadFailed && !result.resumed && chat.status === "waiting_approval") setNotice("The answer has not resumed. Check its current status and try again.");
    } catch (error) { await refreshAfterDecision(chatId, { error }); }
    return;
  }
  const operationCard = event.target.closest("[data-operation-id]");
  const cancelTurn = event.target.closest("[data-cancel-turn]");
  if (cancelTurn) {
    const chatId = chat.id;
    stopProgress();
    cancelTurn.disabled = true;
    setAssistantStatus(elements.status, "Stopping");
    try {
      await requestJson(`/api/v1/schemii/ai/chats/${chatId}/turns/${cancelTurn.dataset.cancelTurn}/cancel`, { method: "POST" });
    } catch (error) {
      if (chat?.id === chatId) { setNotice(error.message, "error"); cancelTurn.disabled = false; }
    }
    if (chat?.id === chatId) await checkProgress(true);
    return;
  }
  if (operationCard && event.target.closest("[data-show-result]")) { await showQueryResult(operationCard.dataset.operationId); return; }
  if (operationCard && event.target.closest("[data-open-console]")) {
    const operation = timelineOperations.find(item => item.id === operationCard.dataset.operationId);
    if (!operation || operation.chatId !== chat?.id) return;
    const link = beginConsoleLink();
    if (!link) return;
    try {
      const list = await requestJson(`/api/v1/schemii/ai/chats/${link.chatId}/proposals`);
      openConsole(link, operation, list.proposals.find(item => item.id === operation.proposalId));
    } catch (error) {
      if (currentConsoleLink(link)) showError(error);
    }
  }
});

document.addEventListener("visibilitychange", () => document.hidden ? pauseProgress() : resumeProgress());
window.addEventListener("pagehide", () => {
  invalidateConsoleLink();
  pauseProgress();
});
window.addEventListener("pageshow", resumeProgress);
window.addEventListener("beforeunload", () => { pauseProgress(); globalThis.clearTimeout(loginTimer); });
