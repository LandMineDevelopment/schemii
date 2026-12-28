import { bindAssistantPanel } from "#common/ai-panel.js";
import { bindWorkingAssistant } from "./ai-working.js";
import { populateScopedReasoningOptions, reasoningForSelection } from "#common/ai-reasoning.js";
import { createIconElement } from "#common/ui.js";
import { element } from "#common/dom.js";
import { requestJson } from "#common/http.js";
import { assistantEmpty, modelIssue, setAssistantStatus, modelValue, availableModels, populateModelOptions, aiStatusPath } from "#common/ai-presentation.js";
import { nearBottom } from "#common/ai-timeline.js";
import { permissionMode, permissionSummary } from "#common/ai-permissions.js";
import { bindAssistantProviders, defaultCapabilities } from "./assistant-providers.js";
import { bindAssistantHistory, listConversations } from "./assistant-history.js";
import { bindAssistantProgress } from "./assistant-progress.js";
import { createAssistantTimeline } from "./assistant-timeline.js";
import { bindAssistantConsole } from "./assistant-console.js";
import { bindAssistantDecisions } from "./assistant-decisions.js";

export function mountAssistant({ onDesignSaved } = {}) {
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
  };

  elements.status.setAttribute("role", "status");
  const icon = createIconElement("administration");
  elements.permissions.prepend(icon);
  elements.form.querySelector("label").classList.add("sr-only");

  let chat = null;
  let design = null;
  const observedDesignOperations = new Map();

  async function refreshChangedDesign(current, operations, signal) {
    const chatId = current.id;
    const completed = operations.filter(operation => operation.status === "succeeded" && ["design_change", "design_history", "migration_apply", "migration_resolve", "migration_reconcile"].includes(operation.kind)).map(operation => operation.id);
    const previous = observedDesignOperations.get(chatId);
    if (previous && completed.some(id => !previous.has(id))) {
      const workspace = current.workspaceId;
      await onDesignSaved?.(workspace);
      if (signal.aborted || chat !== current) return;
      const updated = await requestJson(`/api/v1/schemii/workspaces/${workspace}/design`, { signal });
      if (signal.aborted || chat !== current) return;
      design = updated;
    }
    observedDesignOperations.set(chatId, new Set(completed));
  }

  let settings = null;
  let runtime = null;
  let models = [];
  let loading = false;
  let loadFailed = false;
  let sending = false;
  let draftRevision = 0;
  let changingModel = false;

  const bindings = new AbortController();
  const { signal } = bindings;
  const getChat = () => chat;
  const timeline = createAssistantTimeline({
    panel: elements.panel, body: elements.body, messages: elements.messages, activity: elements.activity,
    getChat, getSettings: () => settings, emptyTranscript, setNotice, signal,
    onProposalsChanged: proposals => decisions.revalidate(proposals),
  });
  const consoleActions = bindAssistantConsole({
    messages: elements.messages, notice: elements.notice, getChat, timeline, workspaceId, setNotice, showError, signal,
  });
  const decisions = bindAssistantDecisions({
    messages: elements.messages, status: elements.status, getChat, getDesign: () => design,
    getSettings: () => settings, timeline, unavailable: () => loadFailed, setNotice,
    onDecision: refreshAfterDecision, consoleActions, signal,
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
  const attachment = bindWorkingAssistant({
    attachment: elements.attachment, input: elements.input, notice: elements.notice, panel: elements.panel,
    open: openAssistant, available: () => !loading && !sending && !changingModel, workspaceId, setNotice, signal,
  });
  const assistant = bindAssistantPanel(elements.panel, elements.button, elements.close, () => {
    attachment.clear();
    progress.pause();
    providers.close();
    chatHistory.close();
    consoleActions.reset();
  }, { signal });

  async function request(path, options) {
    const value = await requestJson(path, { ...options, signal });
    signal.throwIfAborted();
    return value;
  }

  function workspaceId() {
    return new URL(location.href).searchParams.get("workspace");
  }

  function setNotice(message, tone = "info") {
    if (signal.aborted) return;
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
    if (signal.aborted) return;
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
    decisions.reset();
    consoleActions.reset();
    progress.reset();
    if (attachment.source) attachment.clear();
  }

  function defaultModel() {
    return models.find(item => item.providerId === settings?.defaultProviderId && item.id === settings?.defaultModelId) || models[0] || null;
  }

  async function createConversation({ model = defaultModel(), capabilities = defaultCapabilities(settings), reasoningEffort = chat?.reasoningEffort || settings?.defaultReasoningEffort || "default", title = "New conversation" } = {}) {
    if (!model) throw new Error("No AI model is configured for this deployment.");
    chat = await request(`/api/v1/schemii/workspaces/${workspaceId()}/ai/chats`, { method: "POST", body: { providerId: model.providerId, modelId: model.id, title, capabilities, reasoningEffort: reasoningForSelection(runtime, model, reasoningEffort) } });
    resetConversation();
    updateContextControls(); timeline.renderTimeline([], [], []); return chat;
  }

  async function loadAssistant() {
    const workspace = workspaceId(); if (!workspace) throw new Error("Open a workspace first.");
    let list;
    [design, settings, runtime, list] = await Promise.all([
      request(`/api/v1/schemii/workspaces/${workspace}/design`), request("/api/v1/schemii/ai/settings"), request(aiStatusPath("schemii", workspace)),
      listConversations(workspace, signal),
    ]);
    signal.throwIfAborted();
    models = availableModels(runtime);
    const next = list.find(item => item.id === chat?.id) || list[0] || null;
    if (next?.id !== chat?.id) resetConversation();
    chat = next;
    if (signal.aborted || workspaceId() !== workspace) return;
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
    if (signal.aborted || chat?.id !== chatId) return;
    if (recovery && !loadFailed) setNotice(recovery.initial.message, recovery.initial.tone);
    else if (error) setNotice(error.message || "Check the current action status.", "error");
    // Only a fresh transcript can offer another decision.
    for (const control of elements.messages.querySelectorAll(".ai-proposal footer, [data-review-batch]")) control.remove();
    const previous = elements.notice.firstChild;
    const operations = await progress.refresh().catch(() => null);
    if (signal.aborted || chat?.id !== chatId) return;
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
    if (signal.aborted) return;
    setNotice(error.message || "The assistant request failed.", "error");
    setAssistantStatus(elements.status, "Error");
  }

  async function openAssistant() {
    if (signal.aborted) return;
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
      if (signal.aborted) return;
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
      if (!signal.aborted && elements.panel.open) {
        const action = elements.panel.querySelector(".ai-assistant__notice button, .ai-empty-state .primary");
        (action || elements.input).focus({ preventScroll: true });
      }
    }
  }

  elements.button.addEventListener("click", openAssistant, { signal });
  elements.input.addEventListener("input", () => { draftRevision++; updateSend(); }, { signal });
  elements.newButton?.addEventListener("click", async () => {
    try { await createConversation({ model: selectedModel() || defaultModel(), capabilities: chat?.capabilities || defaultCapabilities(settings) }); setNotice("Started a new conversation. Your previous conversation remains in history."); await progress.refresh(); if (!signal.aborted) elements.input.focus(); } catch (error) { showError(error); }
  }, { signal });

  async function savePreferences(model, reasoningEffort, capabilities) {
    const result = await request(`/api/v1/schemii/ai/chats/${chat.id}/preferences`, {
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
      if (!signal.aborted) elements.input.focus();
    } catch (error) { showError(error); }
    finally { changingModel = false; updateContextControls(); }
  }

  elements.model?.addEventListener("change", () => {
    const model = selectedModel();
    if (!model || (model.providerId === chat?.providerId && model.id === chat?.modelId)) return;
    const effort = reasoningForSelection(runtime, model, chat?.reasoningEffort || settings?.defaultReasoningEffort);
    void changePreference(model, effort, `Switched to ${model.name}. Conversation retained.`);
  }, { signal });
  elements.reasoning?.addEventListener("change", () => {
    void changePreference(selectedModel(), elements.reasoning.value, "Reasoning level saved for your next message.");
  }, { signal });

  elements.input?.addEventListener("keydown", event => {
    if (event.key === "Enter" && !event.shiftKey && !event.isComposing) { event.preventDefault(); elements.form.requestSubmit(); }
  }, { signal });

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
      if (chat.workspaceId !== workspaceId()) throw new Error("Reopen the assistant in the current workspace.");
      design = await request(`/api/v1/schemii/workspaces/${chat.workspaceId}/design`);
      if (chat.workspaceId !== workspaceId() || workingSource !== attachment.source) {
        throw new Error("The assistant context changed. Review the message before sending.");
      }
      const turn = await request(`/api/v1/schemii/ai/chats/${chat.id}/messages`, { method: "POST", body: { text, expectedChatRevision: chat.revision, expectedDesignRevision: design.revision, workingSource, ...(requiresAcknowledgment ? { acknowledgeProviderDataPolicy: true } : {}) } });
      sent = true;
      timeline.acceptTurn(turn.id);
      attachment.clear(); await progress.refresh();
    } catch (error) {
      if (signal.aborted) return;
      if (sent) {
        showRefreshFailure("Message sent. Refresh to check the current turn.");
      } else {
        if (revision === draftRevision && !elements.input.value) elements.input.value = draft;
        timeline.clearActivity(); showError(error);
      }
    }
    finally { sending = false; updateContextControls(); }
  }, { signal });

  elements.body?.addEventListener("click", async event => {
    const pause = event.target.closest(".ai-operation footer");
    if (pause && event.target.closest("[data-continue-turn], [data-cancel-turn]")) {
      for (const button of pause.querySelectorAll("button")) button.disabled = true;
    }
    const continueTurn = event.target.closest("[data-continue-turn]");
    if (continueTurn) {
      const chatId = chat.id;
      continueTurn.disabled = true;
      setAssistantStatus(elements.status, "Resuming");
      try {
        const result = await request(`/api/v1/schemii/ai/chats/${chatId}/continue`, { method: "POST" });
        if (!signal.aborted && chat?.id === chatId && result.resumed) setNotice("");
        await refreshAfterDecision(chatId);
        if (!signal.aborted && chat?.id === chatId && !loadFailed && !result.resumed && chat.status === "waiting_approval") setNotice("The answer has not resumed. Check its current status and try again.");
      } catch (error) { await refreshAfterDecision(chatId, { error }); }
      return;
    }
    const cancelTurn = event.target.closest("[data-cancel-turn]");
    if (cancelTurn) {
      const chatId = chat.id;
      progress.stop();
      cancelTurn.disabled = true;
      setAssistantStatus(elements.status, "Stopping");
      try {
        await request(`/api/v1/schemii/ai/chats/${chatId}/turns/${cancelTurn.dataset.cancelTurn}/cancel`, { method: "POST" });
        if (pause && !signal.aborted && chat?.id === chatId) setNotice("");
      } catch (error) {
        if (!signal.aborted && chat?.id === chatId) { setNotice(error.message, "error"); cancelTurn.disabled = false; }
      }
      if (!signal.aborted && chat?.id === chatId) await progress.check();
      return;
    }
  }, { signal });

  function destroy() {
    if (signal.aborted) return;
    if (elements.panel.open) assistant.close();
    bindings.abort();
    timeline.reset();
    icon.remove();
    elements.notice.replaceChildren();
    elements.notice.hidden = true;
  }

  return {
    destroy, setWorkspace: consoleActions.setWorkspace,
    working: { ask: attachment.ask, canAttach: attachment.canAttach },
  };
}
