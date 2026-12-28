import { bindAssistantPanel } from "#common/ai-panel.js";
import { trackApproval } from "./working-changes.js";
import { bindWorkingAssistant, workingRecovery, workingReview } from "./ai-working.js";
import { populateScopedReasoningOptions, reasoningForSelection } from "#common/ai-reasoning.js";
import { MAX_LINKED_SQL_LENGTH } from "./workspace-navigation.js";
import { createIconElement } from "#common/ui.js";
import { element } from "#common/dom.js";
import { requestJson } from "#common/http.js";
import { assistantEmpty, modelIssue, setAssistantStatus, formatDate, modelValue, availableModels, populateModelOptions, aiStatusPath } from "#common/ai-presentation.js";
import { nearBottom } from "#common/ai-timeline.js";
import { permissionMode, permissionSummary } from "#common/ai-permissions.js";
import { bindAssistantProviders, defaultCapabilities } from "./assistant-providers.js";
import { bindAssistantHistory, listConversations } from "./assistant-history.js";
import { bindAssistantProgress } from "./assistant-progress.js";
import { createAssistantTimeline, hasProposalDetails } from "./assistant-timeline.js";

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
  proposalDialog: document.querySelector("#ai-proposal-dialog"),
  proposalReview: document.querySelector("#ai-proposal-review"),
  proposalConfirm: document.querySelector("#ai-proposal-confirm"),
};

elements.status.setAttribute("role", "status");
elements.permissions.prepend(createIconElement("administration"));
elements.form.querySelector("label").classList.add("sr-only");

let chat = null;
let design = null;
let designSavedHandler = null;
const observedDesignOperations = new Map();

async function refreshChangedDesign(current, operations, signal) {
  const chatId = current.id;
  const completed = operations.filter(operation => operation.status === "succeeded" && ["design_change", "design_history", "migration_apply", "migration_resolve", "migration_reconcile"].includes(operation.kind)).map(operation => operation.id);
  const previous = observedDesignOperations.get(chatId);
  if (previous && completed.some(id => !previous.has(id))) {
    const workspace = current.workspaceId;
    await designSavedHandler?.(workspace);
    if (signal.aborted || chat !== current) return;
    const updated = await requestJson(`/api/v1/schemii/workspaces/${workspace}/design`, { signal });
    if (signal.aborted || chat !== current) return;
    design = updated;
  }
  observedDesignOperations.set(chatId, new Set(completed));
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
let loading = false;
let loadFailed = false;
let sending = false;
let draftRevision = 0;
let changingModel = false;
let pendingProposal = null;
let pendingProposalBatch = null;
let proposalArmTimer = null;
let proposalReviewOpenedAt = 0;

const bindings = new AbortController();
const { signal } = bindings;
const getChat = () => chat;
const timeline = createAssistantTimeline({
  panel: elements.panel, body: elements.body, messages: elements.messages, activity: elements.activity,
  getChat, emptyTranscript, setNotice, renderProposalCards, renderOperationCards,
  onProposalsChanged(proposals) {
    if ((pendingProposal || pendingProposalBatch) && !reviewStillValid(proposals)) closeProposalReview();
  },
});
const providers = bindAssistantProviders({
  panel: elements.panel, model: elements.model, settingsButton: elements.settingsButton, permissions: elements.permissions,
  context: () => ({ chat, settings, runtime, models }), selectedModel, workspaceId, loadAssistant,
  onStatus(status) {
    runtime = status;
    models = availableModels(status);
    updateContextControls();
    const empty = elements.messages.querySelector(".ai-empty-state");
    if (empty && !loadFailed) {
      const next = emptyTranscript();
      // Preserve the settings launcher the dialog will restore on dismissal.
      if (!empty.isEqualNode(next)) empty.replaceWith(next);
    }
  },
  async onSave({ model, capabilities, reasoningEffort }) {
    if (!chat) await createConversation({ model, capabilities, reasoningEffort });
    const modelChanged = model.providerId !== chat.providerId || model.id !== chat.modelId;
    await savePreferences(model, reasoningEffort, capabilities);
    updateContextControls();
    setNotice(modelChanged ? `Switched to ${model.name}. Conversation retained; permissions saved.` : "Assistant permissions saved.");
    void progress.check();
  },
  showError, signal,
});
const progress = bindAssistantProgress({
  panel: elements.panel, getChat, timeline, canResume: () => !loadFailed,
  refreshChangedDesign, refreshProviders: providers.refreshProviderStatus, signal,
  publish(page, changes) {
    if (changes.reconnected) { setNotice(""); updateStatus(); }
    const previous = chat;
    chat = { ...(page.chat || chat), status: page.status, approvalInFlight: page.approvalInFlight };
    timeline.renderPage(page, changes);
    if (page.messages || previous.revision !== chat.revision) updateContextControls();
  },
  onFailure(denied) {
    if (denied) resetConversation();
    showRefreshFailure("Couldn’t refresh this conversation.");
  },
  onReconnect() {
    setAssistantStatus(elements.status, "Reconnecting");
    setNotice("Connection interrupted. Checking progress again…", "error");
  },
});
const chatHistory = bindAssistantHistory({
  panel: elements.panel, button: elements.historyButton, getChat, workspaceId, showError, signal,
  async onRename(updated) {
    chat = updated;
    await progress.check();
  },
  async onSelect(next) {
    resetConversation();
    chat = next;
    updateContextControls();
    setNotice(`Opened “${chat.title}”.`);
    await progress.check();
  },
  async onDelete(next) {
    resetConversation();
    chat = next;
    if (!chat && !modelIssue(runtime, models, defaultModel())) await createConversation();
    if (chat) await progress.check();
    else timeline.renderTimeline([], [], []);
    updateContextControls();
  },
});
const attachment = bindWorkingAssistant(elements, openAssistant, () => !loading && !sending && !changingModel, setNotice);
const assistant = bindAssistantPanel(elements.panel, elements.button, elements.close, () => {
  attachment.clear();
  progress.pause();
  providers.close();
  chatHistory.close();
});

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

function updateStatus() {
  const active = chat?.status === "working" ? "Working"
    : { executing: "Running action", pending: "Awaiting approval", resolved: "Paused" }[timeline.approvalState()];
  const label = loading ? "Loading" : loadFailed ? "Unavailable" : sending ? "Working"
    : active || modelProblem()?.status || (chat?.status === "failed" ? "Needs attention" : "Ready");
  setAssistantStatus(elements.status, label);
  updateSend();
}

function selectedModel(select = elements.model) {
  return models.find(item => modelValue(item.providerId, item.id) === select.value) || null;
}

function updateContextControls() {
  const provider = chat?.providerId || settings?.defaultProviderId;
  const model = chat?.modelId || settings?.defaultModelId;
  populateModelOptions(elements.model, models, provider, model);
  elements.permissionsCopy.textContent = permissionSummary(chat?.capabilities || settings?.defaultCapabilities, settings?.permissionActions || []);
  // A catalog refresh may make the first model available after opening
  // without a chat. Require a selection before creating that conversation.
  if (!chat && models.length) elements.model.selectedIndex = -1;
  const busy = loading || sending || changingModel || loadFailed;
  const working = timeline.needsProgress() || busy;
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
    onSettings: providers.openSettings, onRetry: openAssistant,
  });
}

function resetConversation() {
  if (pendingProposal || pendingProposalBatch) closeProposalReview();
  invalidateConsoleLink();
  progress.reset();
  attachment.clear();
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

async function createConversation({ model = defaultModel(), capabilities = defaultCapabilities(settings), reasoningEffort = chat?.reasoningEffort || settings?.defaultReasoningEffort || "default", title = "New conversation" } = {}) {
  if (!model) throw new Error("No AI model is configured for this deployment.");
  chat = await requestJson(`/api/v1/schemii/workspaces/${workspaceId()}/ai/chats`, { method: "POST", body: { providerId: model.providerId, modelId: model.id, title, capabilities, reasoningEffort: reasoningForSelection(runtime, model, reasoningEffort) } });
  resetConversation();
  updateContextControls(); timeline.renderTimeline([], [], []); return chat;
}

async function loadAssistant() {
  const workspace = workspaceId(); if (!workspace) throw new Error("Open a workspace first.");
  let list;
  [design, settings, runtime, list] = await Promise.all([
    requestJson(`/api/v1/schemii/workspaces/${workspace}/design`), requestJson("/api/v1/schemii/ai/settings"), requestJson(aiStatusPath("schemii", workspace)),
    listConversations(workspace),
  ]);
  models = availableModels(runtime);
  const next = list.find(item => item.id === chat?.id) || list[0] || null;
  if (next?.id !== chat?.id) resetConversation();
  chat = next;
  if (!chat && !modelIssue(runtime, models, defaultModel())) await createConversation();
  else if (!chat) timeline.renderTimeline([], [], []);
  updateContextControls();
}

function showRefreshFailure(message, onRetry = openAssistant) {
  loadFailed = true;
  timeline.stopClock();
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
  const operations = await progress.refresh().catch(() => null);
  if (chat?.id !== chatId) return;
  const unchanged = previous === elements.notice.firstChild;
  const result = recovery?.report(operations, unchanged ? null : elements.notice.textContent);
  if (!operations) {
    const warning = result?.message ?? "Couldn’t refresh the conversation.";
    return showRefreshFailure(warning, () => refreshAfterDecision(chatId, { recovery }));
  }
  if (result) setNotice(result.message, result.tone);
  else if (unchanged && (loadFailed || (error && timeline.approvalState() === "executing"))) setNotice("");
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
  assistant.open();
  if (loading || sending || changingModel) return;
  elements.messages.querySelector(".ai-empty-state")?.remove();
  loading = true; loadFailed = false;
  updateContextControls(); setNotice("Loading the current workspace context…");
  try {
    await loadAssistant();
    await progress.refresh();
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
    if (elements.panel.open) {
      const action = elements.panel.querySelector(".ai-assistant__notice button, .ai-empty-state .primary");
      (action || elements.input).focus({ preventScroll: true });
    }
  }
}

function openDialog(dialog) { if (!dialog.open) dialog.showModal(); }
function closeDialog(dialog) { if (dialog.open) dialog.close(); }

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
elements.input?.addEventListener("input", () => { draftRevision++; updateSend(); });
elements.newButton?.addEventListener("click", async () => {
  try { await createConversation({ model: selectedModel() || defaultModel(), capabilities: chat?.capabilities || defaultCapabilities(settings) }); setNotice("Started a new conversation. Your previous conversation remains in history."); await progress.refresh(); elements.input.focus(); } catch (error) { showError(error); }
});

async function savePreferences(model, reasoningEffort, capabilities) {
  const result = await requestJson(`/api/v1/schemii/ai/chats/${chat.id}/preferences`, {
    method: "PUT",
    body: {
      expectedSettingsRevision: settings.revision, expectedChatRevision: chat.revision,
      providerId: model.providerId, modelId: model.id, capabilities, reasoningEffort,
    },
  });
  settings = result.settings;
  chat = result.chat;
}

async function changePreference(model, reasoningEffort, message) {
  if (!model || changingModel) return;
  changingModel = true;
  const controls = [elements.model, elements.reasoning, elements.send, elements.settingsButton,
    elements.permissions, elements.newButton, elements.historyButton];
  controls.forEach(control => { control.disabled = true; });
  try {
    if (!chat) await createConversation({ model, reasoningEffort });
    else await savePreferences(model, reasoningEffort, chat.capabilities);
    setNotice(message);
    await progress.refresh();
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
  sending = true; elements.input.value = ""; updateContextControls(); timeline.beginActivity(); setNotice("");
  if (follow) elements.body.scrollTop = elements.body.scrollHeight;
  try {
    design = await requestJson(`/api/v1/schemii/workspaces/${workspaceId()}/design`);
    const turn = await requestJson(`/api/v1/schemii/ai/chats/${chat.id}/messages`, { method: "POST", body: { text, expectedChatRevision: chat.revision, expectedDesignRevision: design.revision, workingSource, ...(requiresAcknowledgment ? { acknowledgeProviderDataPolicy: true } : {}) } });
    sent = true;
    timeline.acceptTurn(turn.id);
    attachment.clear(); await progress.refresh();
  } catch (error) {
    if (sent) {
      showRefreshFailure("Message sent. Refresh to check the current turn.");
    } else {
      if (revision === draftRevision && !elements.input.value) elements.input.value = draft;
      timeline.clearActivity(); showError(error);
    }
  }
  finally { sending = false; updateContextControls(); }
});

for (const control of document.querySelectorAll("[data-ai-proposal-cancel]")) control.addEventListener("click", closeProposalReview);

elements.proposalConfirm?.addEventListener("click", async () => {
  const proposal = pendingProposal; const batch = pendingProposalBatch;
  if (!chat || (batch || proposal)?.chatId !== chat.id || elements.proposalConfirm.disabled) return;
  if (loadFailed || timeline.approvalState() === "executing" || !reviewStillValid(timeline.proposals)) return closeProposalReview();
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

const decisionSelector = "[data-apply], [data-dismiss], [data-review-batch]";

async function handleProposalAction(button) {
  if (!chat || loadFailed || button.disabled || button.isConnected === false || timeline.approvalState() === "executing") return;
  const chatId = chat.id;
  // Submit exactly what was rendered. The server checks the digest, revisions,
  // expiry and authority before execution. Never substitute a newer proposal.
  const controls = elements.messages.querySelectorAll(decisionSelector);
  for (const control of controls) control.disabled = true;
  try {
    const pending = timeline.proposals.filter(item => item.status === "pending");
    if (button.hasAttribute("data-review-batch")) {
      const batch = pending.filter(item => item.turnId === button.dataset.reviewBatch);
      if (batch.length < 2) await progress.refresh();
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
    progress.stop();
    cancelTurn.disabled = true;
    setAssistantStatus(elements.status, "Stopping");
    try {
      await requestJson(`/api/v1/schemii/ai/chats/${chatId}/turns/${cancelTurn.dataset.cancelTurn}/cancel`, { method: "POST" });
    } catch (error) {
      if (chat?.id === chatId) { setNotice(error.message, "error"); cancelTurn.disabled = false; }
    }
    if (chat?.id === chatId) await progress.check();
    return;
  }
  if (operationCard && event.target.closest("[data-show-result]")) { await showQueryResult(operationCard.dataset.operationId); return; }
  if (operationCard && event.target.closest("[data-open-console]")) {
    const operation = timeline.operations.find(item => item.id === operationCard.dataset.operationId);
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

window.addEventListener("pagehide", event => {
  invalidateConsoleLink();
  if (!event.persisted) bindings.abort();
}, { signal });
