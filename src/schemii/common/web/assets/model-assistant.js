import { populateScopedReasoningOptions, reasoningForSelection } from "./ai-reasoning.js";
import { assistantDownloadLink } from "./ai-download.js";
import { requestJson } from "./http.js";
import { element } from "./dom.js";
import { createIconButton, createIconElement } from "./ui.js";
import { assistantEmpty, modelIssue, setAssistantStatus, updateStream, createMessageNode, availableModels, populateModelOptions, modelValue, apiKeyProviderDetails, providerConnectionState, zenConnectionNotice, sharedCodexConnectionNotice, sharedCodexPolicy, aiStatusPath } from "./ai-presentation.js";
import { actionMode, permissionSummary, renderPermissionBundles } from "./ai-permissions.js";
import { renderAiActivity, updateElapsed } from "./ai-activity.js";
import { enhanceModelPicker } from "./ai-model-picker.js";
import { nearBottom, placeTurnActivity } from "./ai-timeline.js";


const active = chat => ["working", "waiting_approval"].includes(chat?.status);
function reviewableAction(action) {
  const args = action?.args ?? action?.arguments;
  return typeof action?.operation === "string" && action.operation.trim() !== ""
    && args !== null && typeof args === "object" && !Array.isArray(args);
}

const el = (tag, text, className) => element(tag, { text, className });
function button(label, action, icon) {
  const node = icon ? createIconButton({ icon, label }) : element("button", { type: "button", text: label, className: "ui-button" });
  node.onclick = action;
  return node;
}
function dialog(title) {
  const node = element("dialog", { className: "ui-dialog model-ai-dialog", attrs: { "aria-label": title } });
  node.append(element("header", { className: "ui-dialog__head" }, [el("h2", title), button("Close", () => node.close(), "close")]));
  document.body.append(node);
  return node;
}

/** Shared product assistant shell. Product APIs own tools and permissions. */
export function createProductAssistant({
  trigger, getSubjectId, onSubjectChanged, api, productLabel, subjectLabel,
  subjectKey, subjectQueryKey, revisionKey, title, emptyTitle, emptyDescription,
  examplePrompts, resultOperations = [], resultPrompt, getAvailableActions, permissionScopeNote,
  allowEmptySubject = false,
}) {
  let chat = null, settings = null, runtime = null, available = [], pollTimer, loginTimer, login = null;
  let busy = false, opened = false, contextId = null, generation = 0, loadFailed = false, draftRevision = 0;
  let pendingWrite = null, draftTarget = null, streamNode = null;
  let elapsedTimer = null, activityCard = null, activityRun = null, activityChatId = null;
  let modelState = null, operationViews = new Map(), pollRequest = null, providerRequest = 0;
  let snapshotOrder = 0, appliedOrder = 0;
  const revisions = new Map(), observedMutations = new Map();
  const panel = element("aside", { className: "model-ai", attrs: { id: "model-ai", "aria-label": title, "aria-hidden": "true", inert: "" } });
  const status = element("span", { className: "model-ai-status", text: "Ready", attrs: { role: "status" } });
  const modelSelect = element("select", { attrs: { "aria-label": "Assistant model" } });
  const sourceSelect = element("select", { attrs: { "aria-label": "Source connection for the first model" } });
  const sourceField = element("label", {}, [el("span", "Source connection"), sourceSelect]);
  const reasoningSelect = element("select", { attrs: { "aria-label": "Assistant reasoning level" } });
  const settingsReasoning = element("select", { attrs: { "aria-label": "Reasoning level" } });
  const notice = element("p", { className: "model-ai-notice", hidden: true, attrs: { role: "status" } });
  const disclosure = el("p", "", "model-ai-disclosure");
  const messages = element("div", { className: "model-ai-messages", attrs: { role: "log", "aria-label": "Conversation", "aria-live": "polite" } });
  const scroll = element("div", { className: "model-ai-scroll" }, [messages]);
  const input = element("textarea", { attrs: { rows: 3, placeholder: `Ask about this ${subjectLabel} or describe a change…`, "aria-label": `Message to ${title.toLowerCase()}` } });
  const send = createIconButton({ icon: "later", label: "Send", className: "primary" });
  send.type = "submit";
  const cancel = button("Stop", () => void act("cancel", { pendingId: chat?.pending?.id }), "stop");
  const settingsButton = button("Assistant settings", () => void showSettings(), "settings");
  const permissionsCopy = el("strong", "No actions enabled");
  const permissions = element("button", { type: "button", className: "model-ai-permissions-summary", attrs: { "aria-label": "Assistant permissions" } }, [createIconElement("administration"), el("span", "Permissions"), permissionsCopy]);
  permissions.onclick = () => void showSettings();
  const history = button("Conversation history", () => void showHistory(), "history");
  const fresh = button("New conversation", () => void guard(async () => {
    if (busy) return;
    if (needsSource()) {
      clearSelection(); input.value = "";
      sourceSelect.value = sourceSelect.options.length === 2 ? sourceSelect.options[1].value : "";
      tell("Choose a source connection, then send a message to start a new conversation.");
      render(); sourceSelect.focus();
      return;
    }
    const ticket = beginChange({ write: true }), id = subject(), draft = draftRevision;
    try {
      if (await newChat(ticket, id)) {
        if (draft === draftRevision) input.value = "";
        draftTarget = null;
        input.focus();
      }
    } catch (error) { if (ownsContext(ticket, id)) { clearDenied(error); tell(error.message, true); } }
    finally { finishChange(ticket); }
  }), "new-chat");
  const retry = button("Refresh", () => void loadCurrentContext());
  const form = element("form", { className: "model-ai-composer" }, [input, element("div", {}, [el("small", "Enter to send · Shift + Enter for a new line"), cancel, send])]);
  panel.append(element("header", { className: "model-ai-head" }, [element("div", {}, [el("small", `${productLabel.toUpperCase()} / AI`), el("h2", title)]), status, history, fresh, settingsButton, button("Close assistant", close, "close")]), element("div", { className: "model-ai-context" }, [sourceField, element("label", {}, [el("span", "Model"), modelSelect]), element("label", {}, [el("span", "Reasoning"), reasoningSelect]), permissions, disclosure]), notice, scroll, form);
  document.body.append(panel);
  enhanceModelPicker(modelSelect, { refresh: () => refreshProviders({ refresh: true }) });
  const settingsDialog = dialog("Assistant settings"), historyDialog = dialog("Conversation history");
  const settingsBody = el("div", "", "model-ai-settings"), settingsStatus = element("p", { attrs: { role: "status" } });
  const providers = el("div", "", "model-ai-providers"), permissionList = el("div", "", "model-ai-permissions");
  const saveSettings = button("Save settings", () => void persistSettings());
  saveSettings.classList.add("primary");
  settingsBody.append(element("label", { className: "model-ai-reasoning" }, [el("span", "Reasoning level"), settingsReasoning]), el("p", "Higher levels can take longer. Model default keeps the provider’s default behavior.", "model-ai-muted"), el("h3", "Providers"), providers, el("h3", "Action permissions"), el("p", "Permissions apply to this conversation and become defaults for new conversations.", "model-ai-muted"), permissionList, settingsStatus, saveSettings);
  settingsDialog.append(settingsBody);
  const historyBody = el("div", "", "model-ai-history"); historyDialog.append(historyBody);
  trigger.setAttribute("aria-controls", "model-ai"); trigger.setAttribute("aria-expanded", "false");
  trigger.onclick = () => opened ? close() : void open();

  function tell(text = "", error = false) { notice.replaceChildren(document.createTextNode(text)); notice.hidden = !text; notice.dataset.error = String(error); if (error) notice.append(retry); }
  async function guard(fn) {
    try { return await fn(); } catch (error) { tell(error.message, true); return null; }
  }
  function selected() { return available.find(item => modelValue(item.providerId, item.id) === modelSelect.value); }
  function hasContext() { return allowEmptySubject || Boolean(getSubjectId()); }
  function subject() { return getSubjectId() || ""; }
  function ownsContext(ticket, id) { return generation === ticket && subject() === id; }
  function needsSource() { return allowEmptySubject && !subject(); }
  function sourceReady() { return !needsSource() || Boolean(sourceSelect.value); }
  async function loadSources(current) {
    if (!needsSource()) return;
    const { connections } = await requestJson("/api/v1/connections?product=schemoo");
    if (!current()) return;
    const previous = sourceSelect.value;
    sourceSelect.replaceChildren(element("option", { text: "Choose connection", attrs: { value: "" } }),
      ...connections.map(item => element("option", { text: `${item.name} · ${item.database}`, attrs: { value: item.id } })));
    sourceSelect.value = connections.some(item => item.id === previous) ? previous : !draftTarget && connections.length === 1 ? connections[0].id : "";
  }
  sourceSelect.onchange = controls;
  function populateModels() {
    const selectedProvider = chat?.providerId || settings?.providerId;
    const selectedId = chat?.aiModelId || settings?.aiModelId || settings?.modelId;
    const choice = modelValue(selectedProvider, selectedId);
    const effort = chat?.reasoningEffort || settings?.reasoningEffort || "default";
    const changed = !modelState || modelState.runtime !== runtime;
    let rebuild = !modelState || modelState.choice !== choice || modelState.value !== modelSelect.value;
    if (changed) {
      const models = availableModels(runtime);
      rebuild ||= models.length !== available.length || models.some((model, i) =>
        model.id !== available[i].id || model.name !== available[i].name ||
        model.providerId !== available[i].providerId || model.providerName !== available[i].providerName);
      available = models;
    }
    if (rebuild) {
      populateModelOptions(modelSelect, available, selectedProvider, selectedId);
      // A model change from another session needs an explicit choice here.
      if (draftTarget && draftTarget.chatId === chat?.id && modelSelect.value !== draftTarget.model) modelSelect.value = "";
    }
    if (rebuild || changed || modelState.effort !== effort || reasoningSelect.value !== modelState.reasoning) {
      populateScopedReasoningOptions(reasoningSelect, runtime, selected(), effort, busy || active(chat));
      modelState = { runtime, choice, effort, value: modelSelect.value, reasoning: reasoningSelect.value };
    }
  }
  let permissionEditor = null, editorRequest = 0, resourcesReady = false;
  function modelProblem() { return modelIssue(runtime, available, selected()); }
  function updateSend() {
    if (!input.value.trim()) draftTarget = null;
    else if (!busy && !loadFailed && !draftTarget) draftTarget = { chatId: chat?.id, model: modelSelect.value };
    send.disabled = busy || loadFailed || active(chat) || !hasContext() || !sourceReady() ||
      Boolean(modelProblem()) || !draftTarget || draftTarget.chatId !== chat?.id || draftTarget.model !== modelSelect.value;
  }
  function controls() {
    const running = active(chat);
    const state = { working: "Working", waiting_approval: "Review batch", failed: "Needs attention" }[chat?.status];
    setAssistantStatus(status, busy ? "Loading" : loadFailed ? "Unavailable" : state || modelProblem()?.status || "Ready");
    sourceField.hidden = !needsSource();
    sourceSelect.disabled = busy || Boolean(chat);
    updateSend();
    send.hidden = running;
    cancel.hidden = !running; cancel.disabled = busy;
    if (modelSelect.disabled !== (busy || loadFailed)) modelSelect.disabled = busy || loadFailed;
    settingsButton.disabled = permissions.disabled = busy;
    reasoningSelect.disabled = busy || loadFailed || running || reasoningSelect.options.length <= 1;
    settingsReasoning.disabled = busy || loadFailed || running || settingsReasoning.options.length <= 1;
    fresh.disabled = busy || running || !hasContext() || (!chat && !sourceReady()) || loadFailed || Boolean(modelProblem()); history.disabled = busy || !hasContext();
    saveSettings.disabled = busy || loadFailed || !permissionEditor;
    if (settingsDialog.open) permissionEditor?.setBusy(busy);
    if (chat?.pending) messages.querySelectorAll(".model-ai-approval button").forEach(control => { control.disabled = busy; });
    const permitted = new Set(chat?.availableActions || getAvailableActions?.(settings?.actions || []) || (settings?.actions || []).map(action => action.id));
    const actions = (settings?.actions || []).filter(action => permitted.has(action.id));
    const modes = chat?.modes || settings?.modes || {};
    permissionsCopy.textContent = permissionSummary({ actionModes: modes }, actions);
    const automatic = actions.some(action => actionMode(modes, action.id) === "automatic");
    const provider = runtime?.providers?.find(item => item.id === (chat?.providerId || selected()?.providerId));
    const policy = automatic ? "Automatic actions enabled. Other actions need approval." : "Review action batches before they run.";
    disclosure.textContent = [chat && modelProblem()?.description || policy, provider?.privacy || provider?.privacyNotice].filter(Boolean).join(" ");
  }
  function details(title, value) {
    return element("details", {}, [el("summary", title), element("pre", {}, [el("code", typeof value === "string" ? value : JSON.stringify(value, null, 2))])]);
  }
  function updateActivity() {
    if (activityChatId !== chat?.id || activityRun?.turnId !== (chat?.progress?.turnId || chat?.turnId)) {
      activityChatId = chat?.id; activityRun = null; activityCard = null; streamNode = null;
    }
    const progress = chat?.progress;
    if (progress) activityRun = progress;
    else if (chat?.status === "working") {
      if (!activityRun || activityRun.state !== "working") activityRun = { turnId: chat.turnId, startedAt: Date.now(), state: "working" };
      activityRun.stages = [{ label: chat?.stream ? "Writing response" : "Waiting for model response", state: "running" }];
    } else activityRun = null;
    if (activityRun) activityCard = renderAiActivity(activityRun, {
      existing: activityCard, workingLabel: `Working with this ${subjectLabel}`,
      showStop: false, // The composer owns Stop, even when the tracker is collapsed.
    });
    if (opened && !document.hidden && activityRun?.state === "working") {
      if (!elapsedTimer) elapsedTimer = setInterval(() => updateElapsed(activityCard, activityRun), 1000);
    } else { clearInterval(elapsedTimer); elapsedTimer = null; }
  }
  function renderStream() {
    const text = typeof chat?.stream === "string" ? chat.stream : chat?.stream?.text;
    streamNode = updateStream(messages, streamNode, {
      text: chat?.status === "working" && text, turnId: activityRun?.turnId,
      assistantName: `${productLabel} AI · writing`, onError: message => tell(message, true),
    });
    if (streamNode) {
      streamNode.classList.add("model-ai-message", "model-ai-stream");
      streamNode.querySelector(".ai-message__content").classList.add("model-ai-markdown");
    }
  }
  function render() {
    const follow = nearBottom(scroll);
    controls();
    updateActivity();
    const previousMessages = new Map([...messages.querySelectorAll("[data-message-id]")].map(node => [node.dataset.messageId, node]));
    const expanded = new Map([...messages.querySelectorAll("details[data-detail-key]")].map(node => [node.dataset.detailKey, node.open]));
    let content = [];
    for (const message of chat?.messages || []) {
      const article = createMessageNode(message, { assistantName: `${productLabel} AI`, onError: message => tell(message, true), existing: previousMessages.get(message.id) });
      article.classList.add("model-ai-message", `model-ai-message--${message.role}`);
      article.querySelector(".ai-message__content").classList.add("model-ai-markdown");
      content.push(article);
    }
    const previousOperations = operationViews;
    operationViews = new Map();
    for (const activity of chat?.activity || []) {
      const payload = activity.payload || activity;
      const operation = payload.operation || activity.operation || activity.kind || "";
      const title = payload.label || settings?.actions?.find(action => action.id === operation)?.label || operation || "Action";
      const state = payload.status || activity.status || "";
      const result = payload.result || activity.receipt?.result || payload.receipt?.result || activity.result || payload.summary;
      const timestamp = activity.createdAt || payload.createdAt || "";
      const signature = JSON.stringify([operation, title, state, timestamp, payload.message, payload.error, result]);
      const existing = activity.id && previousOperations.get(activity.id);
      if (existing && existing.chatId === chat.id && existing.signature === signature) {
        existing.activity = activity;
        operationViews.set(activity.id, existing);
        content.push(existing.card);
        continue;
      }
      const card = element("article", { className: "model-ai-operation", dataset: { state } }, [el("small", state.replaceAll("_", " ")), el("strong", title)]);
      const view = { card, chatId: chat.id, activity, signature };
      if (activity.id) operationViews.set(activity.id, view);
      card.dataset.timestamp = timestamp;
      if (payload.message && payload.message !== title) card.append(el("p", payload.message));
      if (result) {
        card.append(details("Result summary", result));
        if (["succeeded", "completed"].includes(payload.status || activity.status)) { const download = assistantDownloadLink(result); if (download) card.append(download); }
      }
      if (resultOperations.includes(operation) && ["succeeded", "completed"].includes(payload.status || activity.status)) card.append(button("Ask about this result", () => {
        const activity = view.activity, payload = activity.payload || activity;
        const executionId = payload.executionId || payload.action?.args?.executionId;
        input.value = resultPrompt?.({ activity, payload, title, executionId }) || `Explain the result of ${title} (action ${activity.id}${executionId ? `, execution ${executionId}` : ""}). Use its result tools; if expired, rerun the saved read and tell me the data may have changed.`;
        input.focus(); controls();
      }, "assistant"));
      if (payload.error) card.append(el("p", typeof payload.error === "string" ? payload.error : payload.error.message));
      content.push(card);
    }
    const times = new Map(content.map(node => [node, Date.parse(node.dataset.timestamp)]));
    if (content.every(node => Number.isFinite(times.get(node)))) content.sort((left, right) => times.get(left) - times.get(right));
    if (activityRun) content = placeTurnActivity(content, activityCard, activityRun);
    if (chat?.pending) {
      const pending = chat.pending;
      const actions = Array.isArray(pending.actions) ? pending.actions : [];
      const complete = actions.length > 0 && actions.every(reviewableAction);
      const summary = pending.summary || (complete ? "Approve this batch to continue. Only the listed actions are authorized." : "Action details are unavailable. You can cancel this review.");
      const card = element("section", { className: "model-ai-approval", attrs: { "aria-label": "Action batch awaiting approval" } }, [el("h3", "Review action batch"), el("p", summary)]);
      const decisions = element("div", { className: "model-ai-actions" });
      const decision = (label, endpoint, body) => {
        const control = button(label, () => {
          // A refresh can withdraw details without changing the pending ID or revision.
          if (chat?.pending === pending) void act(endpoint, body);
        });
        control.disabled = busy;
        decisions.append(control);
        return control;
      };
      if (complete) {
        for (const [index, action] of actions.entries()) {
          const label = action.label || settings?.actions?.find(item => item.id === action.operation)?.label || action.operation;
          const proposal = details(label, action.args ?? action.arguments);
          proposal.dataset.detailKey = `${pending.id}:${index}`;
          proposal.open = expanded.get(proposal.dataset.detailKey) ?? false;
          card.append(proposal);
        }
        decision("Reject batch", "approval", { pendingId: pending.id, approved: false });
        decision("Approve batch", "approval", { pendingId: pending.id, approved: true }).classList.add("primary");
      } else {
        // Even rejection resumes the provider. Stop the turn without resuming it.
        decision("Cancel review", "cancel", { pendingId: pending.id });
      }
      card.append(decisions); content.push(card);
    }
    if (chat?.error && !activityRun?.error) content.push(element("section", { className: "model-ai-failure", attrs: { role: "alert" } }, [el("strong", "The assistant could not finish"), el("p", typeof chat.error === "string" ? chat.error : chat.error.message)]));
    if (!content.length) {
      const empty = assistantEmpty({
        title: emptyTitle, description: emptyDescription, prompts: examplePrompts,
        onPrompt: prompt => { input.value = prompt; draftRevision++; input.focus(); updateSend(); },
        issue: loadFailed ? { title: "Couldn’t load the assistant", description: "Check your connection and try again.", retry: true } : modelProblem(),
        onSettings: showSettings, onRetry: () => loadCurrentContext(),
      });
      empty.classList.add("model-ai-empty");
      content.push(empty);
    }
    if (streamNode && chat?.status === "working") content.push(streamNode);
    const retained = new Set(content);
    for (const child of [...messages.children]) if (!retained.has(child)) child.remove();
    content.forEach((node, index) => { if (messages.children[index] !== node) messages.insertBefore(node, messages.children[index] || null); });
    renderStream();
    if (follow) scroll.scrollTop = scroll.scrollHeight;
  }
  // Navigation and writes supersede reads of the previous state. Within a
  // generation, settings and polling can independently request fresh data.
  function clearSelection() {
    generation++;
    stopPolling();
    chat = null; busy = false; pendingWrite = null;
  }
  function beginChange({ write = false } = {}) {
    const ticket = ++generation;
    stopPolling();
    pendingWrite = write ? { ticket, id: subject() } : null;
    busy = true; controls();
    return ticket;
  }
  function finishChange(ticket, update = controls) {
    if (ticket !== generation) return;
    pendingWrite = null; busy = false; update();
    schedule();
  }
  async function requestSnapshot(path, options) {
    const ticket = generation, order = ++snapshotOrder;
    return { ticket, order, data: await requestJson(path, options) };
  }
  async function accept({ data: next, ticket, order }, { checkingProviders = false } = {}) {
    const adopted = allowEmptySubject && !contextId && next?.[subjectKey] && next.id === chat?.id;
    if (ticket !== generation || !next || (next[subjectKey] !== contextId && !adopted)) return;
    // Expiry, permissions and progress can change without a persisted revision.
    // Break ties by request order. Denials are handled separately on receipt.
    if (next.id === chat?.id && (next.revision < chat.revision ||
        (next.revision === chat.revision && order < appliedOrder))) return;
    appliedOrder = order;
    if (adopted) contextId = next[subjectKey];
    // Check temporary message text before reusing the transcript.
    if (!adopted && chat?.id === next.id && chat.status === "working" && next.status === "working"
        && chat.revision === next.revision && chat.turnId === next.turnId && chat.progress?.turnId === next.progress?.turnId
        && chat.messages.length === next.messages.length
        && next.messages.every((message, i) => message.id === chat.messages[i].id && message.text === chat.messages[i].text)) {
      const follow = nearBottom(scroll);
      const permissionsChanged = JSON.stringify(chat.availableActions) !== JSON.stringify(next.availableActions);
      chat = next;
      if (modelState?.runtime !== runtime || permissionsChanged) { populateModels(); controls(); }
      updateActivity(); renderStream();
      if (follow) scroll.scrollTop = scroll.scrollHeight;
      return;
    }
    const newlyFailed = next.status === "failed" && (chat?.id !== next.id || chat?.status !== "failed");
    const previous = revisions.get(next.id);
    const mutating = new Set(settings?.actions?.filter(action => action.mutates && action.group !== "Results").map(action => action.id));
    const mutations = (next.activity || []).filter(item => item.status === "succeeded" && (!item[subjectKey] || item[subjectKey] === contextId || adopted && item.operation === "create_model") && mutating.has(item.operation));
    const observed = observedMutations.get(next.id);
    const newlySaved = observed ? mutations.filter(item => !observed.has(item.id)) : [];
    observedMutations.set(next.id, new Set(mutations.map(item => item.id)));
    chat = next;
    if (needsSource() && next.sourceConnectionId) sourceSelect.value = next.sourceConnectionId;
    populateModels();
    if (next[revisionKey] !== undefined) {
      revisions.set(next.id, next[revisionKey]);
    }
    render();
    if (adopted || (previous !== undefined && next[revisionKey] !== undefined && previous !== next[revisionKey]) || newlySaved.length) {
      const message = await onSubjectChanged?.(contextId, next[revisionKey], newlySaved);
      if (ticket !== generation || chat !== next) return;
      if (message) tell(message);
    }
    if (newlyFailed && !checkingProviders) await guard(refreshProviders);
  }
  function stopPolling() {
    clearTimeout(pollTimer); pollTimer = null;
    pollRequest?.abort(); pollRequest = null;
    clearInterval(elapsedTimer); elapsedTimer = null;
  }
  function canPoll() { return opened && !document.hidden && !busy && chat?.status === "working"; }
  function schedule(delay = 900) {
    if (!canPoll()) {
      clearTimeout(pollTimer); pollTimer = null;
      return;
    }
    // The in-flight poll owns its follow-up, even if its result is superseded.
    if (pollRequest || (pollTimer != null && delay > 0)) return;
    clearTimeout(pollTimer);
    pollTimer = setTimeout(async () => {
      pollTimer = null;
      if (!canPoll() || pollRequest) return;
      const previous = appliedOrder;
      const request = pollRequest = new AbortController();
      try { await refresh({ signal: request.signal }); }
      catch {
        if (pollRequest !== request || chat?.status !== "working") return;
        if (previous === appliedOrder) {
          setAssistantStatus(status, "Disconnected");
          tell("Lost connection. Refresh to check the current turn.", true);
          return;
        }
      } finally { if (pollRequest === request) pollRequest = null; }
      if (!request.signal.aborted) schedule();
    }, delay);
  }
  document.addEventListener("visibilitychange", () => {
    if (document.hidden) stopPolling();
    else if (opened && chat?.status === "working") schedule(0);
  });
  function invalidateEditor(message) {
    editorRequest++;
    permissionEditor = null;
    permissionList.replaceChildren();
    providers.replaceChildren();
    saveSettings.disabled = true;
    settingsStatus.textContent = message;
  }
  function clearDenied(error) {
    if (![401, 403, 404, 410].includes(error.status) &&
        !["report_access_ambiguous", "report_connection_changed", "report_source_mismatch", "model_source_changed"].includes(error.code)) return;
    stopPolling();
    invalidateEditor(error.message);
    if (historyDialog.open && error.status !== 404) {
      historyRequest++;
      historyBody.replaceChildren(el("p", error.message, "model-ai-failure"));
    }
    providerRequest++;
    chat = null; loadFailed = true;
    render();
  }
  // Each read owns its denial, even if a sibling already failed or is still pending.
  async function readResource(pending, current) {
    try { return await pending; }
    catch (error) {
      if (!current()) return;
      clearDenied(error);
      throw error;
    }
  }
  async function refresh({ signal, editor } = {}) {
    if (!chat) return;
    const id = chat.id, ticket = generation;
    const current = () => !signal?.aborted && generation === ticket && chat?.id === id && (!editor || editor());
    const snapshot = await readResource(requestSnapshot(`${api}/chats/${encodeURIComponent(id)}`, { signal }), current);
    if (!current()) return;
    await accept(snapshot, { checkingProviders: Boolean(editor) });
    if (editor && current()) schedule();
  }
  async function newChat(ticket, id) {
    const choice = selected(); if (!choice || !hasContext()) throw new Error(`Choose a saved ${subjectLabel} and connect an AI provider first.`);
    const snapshot = await requestSnapshot(`${api}/chats`, { method: "POST", body: { [subjectKey]: id, ...(needsSource() ? { sourceConnectionId: sourceSelect.value } : {}), providerId: choice.providerId, aiModelId: choice.id, modes: chat?.modes || settings?.modes || {}, reasoningEffort: reasoningForSelection(runtime, choice, chat?.reasoningEffort || settings?.reasoningEffort) } });
    if (!ownsContext(ticket, id)) return null;
    await accept(snapshot);
    const next = snapshot.data;
    if (!ownsContext(ticket, id) || chat?.id !== next.id) return null;
    tell("Started a new conversation. Previous conversations remain in history.");
    return next;
  }
  async function load(ticket, id, owner) {
    if (!hasContext()) { tell(`Open or create a saved ${subjectLabel} to start a conversation.`); return; }
    contextId = id;
    const current = () => ownsContext(ticket, id) && owner();
    resourcesReady = false;
    if (chat?.[subjectKey] !== id) chat = null;
    async function readChat() {
      // Revocation clears the transcript, but must not redirect a retained
      // draft to the latest chat. An unsent first draft has no chat yet.
      let chatId = chat?.id || draftTarget?.chatId;
      if (!chatId && !draftTarget) {
        const list = await requestJson(`${api}/chats?${subjectQueryKey}=${encodeURIComponent(id)}`);
        if (!current()) return;
        chatId = list.chats?.[0]?.id;
      }
      if (chatId) return requestSnapshot(`${api}/chats/${encodeURIComponent(chatId)}`);
    }
    // Keep successful setup reads for history recovery after a missing chat.
    const [prefs, status, snapshot, sources] = await Promise.allSettled([
      requestJson(`${api}/settings`), requestJson(aiStatusPath(productLabel.toLowerCase(), id)),
      readChat(), loadSources(current),
    ].map(pending => readResource(pending, current)));
    if (!current()) return;
    settings = prefs.value; runtime = status.value;
    const failure = [prefs, status, sources].find(result => result.status === "rejected");
    resourcesReady = !failure;
    if (loadFailed) return;
    if (snapshot.status === "rejected") throw snapshot.reason;
    if (snapshot.value) await accept(snapshot.value, { checkingProviders: true });
    else populateModels();
    if (failure) throw failure.reason;
  }
  async function open() {
    opened = true; panel.classList.add("open"); panel.inert = false; panel.setAttribute("aria-hidden", "false"); trigger.setAttribute("aria-expanded", "true");
    await loadCurrentContext();
    if (opened) (messages.querySelector(".model-ai-empty .primary") || input).focus();
  }
  async function loadCurrentContext(owner = () => true) {
    // Reopening or refreshing during a write must not replace its result
    // with a read of the state that preceded it.
    if (pendingWrite && ownsContext(pendingWrite.ticket, pendingWrite.id)) { render(); return; }
    const id = subject();
    messages.querySelector(".model-ai-empty")?.remove();
    loadFailed = false; tell();
    const ticket = beginChange();
    try { await load(ticket, id, owner); }
    catch (error) {
      if (ownsContext(ticket, id) && owner()) {
        loadFailed = true;
        if (chat) tell(error.message, true);
      }
    }
    finally {
      if (ticket === generation && !owner()) loadFailed = true;
      finishChange(ticket, chat ? controls : render);
    }
  }
  function close() {
    opened = false; stopPolling(); trigger.focus(); panel.inert = true; panel.classList.remove("open"); panel.setAttribute("aria-hidden", "true"); trigger.setAttribute("aria-expanded", "false");
  }
  async function act(action, body) {
    if (!chat || busy) return;
    const id = chat.id, ticket = beginChange({ write: true });
    tell();
    try {
      const snapshot = await requestSnapshot(`${api}/chats/${encodeURIComponent(id)}/${action}`, { method: "POST", body: { ...body, expectedRevision: chat.revision } });
      if (ticket === generation && chat?.id === id) await accept(snapshot);
    } catch (error) { if (ticket === generation && chat?.id === id) { clearDenied(error); tell(error.message, true); await guard(refresh); } }
    finally { finishChange(ticket); }
  }
  input.addEventListener("input", () => { draftRevision++; updateSend(); });
  input.addEventListener("keydown", event => { if (event.key === "Enter" && !event.shiftKey && !event.isComposing) { event.preventDefault(); form.requestSubmit(); } });
  panel.addEventListener("keydown", event => { if (event.key === "Escape") { event.preventDefault(); close(); } });
  form.onsubmit = async event => {
    event.preventDefault(); const text = input.value.trim(); if (!text || send.disabled) return;
    const providerId = chat?.providerId || selected().providerId;
    const provider = runtime?.providers?.find(item => item.id === providerId);
    const acknowledgment = providerId === "opencode";
    if (acknowledgment && !confirm(`${provider?.privacy || provider?.privacyNotice || "This provider may use prompts and responses for training."}\n\nSend this message and conversation context to this provider?`)) return;
    const id = subject(), draft = draftRevision, submittedDraft = input.value;
    const intendedModel = modelSelect.value;
    input.value = ""; tell();
    const ticket = beginChange({ write: true });
    const ownsSubmission = () => ownsContext(ticket, id);
    let target = chat;
    try {
      if (!target) target = await newChat(ticket, id);
      if (!target || !ownsSubmission() || chat?.id !== target.id) return;
      const snapshot = await requestSnapshot(`${api}/chats/${encodeURIComponent(target.id)}/messages`, { method: "POST", body: { text, expectedRevision: target.revision, acknowledgeProviderDataPolicy: acknowledgment } });
      if (ownsSubmission() && chat?.id === target.id) { await accept(snapshot); if (ownsSubmission()) scroll.scrollTop = scroll.scrollHeight; }
    } catch (error) {
      if (!ownsSubmission()) return;
      if (draft === draftRevision && !input.value) input.value = submittedDraft;
      if (input.value.trim()) draftTarget = { chatId: target?.id, model: intendedModel };
      clearDenied(error);
      tell(error.message, true); await guard(refresh);
    } finally {
      finishChange(ticket);
    }
  };
  async function savePreferences(values, message, dialog = false) {
    if (busy || loadFailed) return;
    const ticket = beginChange({ write: true }), id = subject(), chatId = chat?.id;
    const current = () => ownsContext(ticket, id) && chat?.id === chatId && !loadFailed;
    if (dialog) settingsStatus.textContent = "Saving…";
    try {
      if (chat) {
        const snapshot = await requestSnapshot(`${api}/chats/${encodeURIComponent(chat.id)}/preferences`, {
          method: "PUT", body: { ...values, expectedRevision: chat.revision },
        });
        if (!current()) return;
        await accept(snapshot);
        if (!current()) return;
      }
      const saved = await requestJson(`${api}/settings`, { method: "PUT", body: values });
      if (!current()) return;
      settings = saved;
      if (dialog) settingsDialog.close();
      tell(message);
    } catch (error) {
      if (!current()) return;
      clearDenied(error);
      if (dialog) settingsStatus.textContent = error.message;
      else tell(error.message, true);
    } finally {
      finishChange(ticket, () => {
        populateModels();
        if (messages.querySelector(".model-ai-empty")) render();
        else controls();
      });
    }
  }
  modelSelect.onchange = () => {
    const choice = selected(); if (!choice || busy) return;
    if (draftTarget) draftTarget.model = modelSelect.value;
    void savePreferences({
      providerId: choice.providerId, aiModelId: choice.id, modes: chat?.modes || settings?.modes || {},
      reasoningEffort: reasoningForSelection(runtime, choice, chat?.reasoningEffort || settings?.reasoningEffort),
    }, `Switched to ${choice.name}.${active(chat) ? " The current turn was stopped. Send a follow-up to continue." : " Conversation retained."}`);
  };
  reasoningSelect.onchange = () => {
    const choice = selected();
    if (!choice || busy || active(chat)) return;
    void savePreferences({
      providerId: choice.providerId, aiModelId: choice.id, modes: chat?.modes || settings?.modes || {},
      reasoningEffort: reasoningSelect.value,
    }, "Reasoning level saved for your next message.");
  };

  async function showSettings() {
    settingsDialog.showModal();
    invalidateEditor("Loading settings…");
    const request = editorRequest, id = subject();
    const current = () => settingsDialog.open && request === editorRequest && id === subject();
    try {
      if (!settings || !runtime || loadFailed) await loadCurrentContext(current);
      else {
        const ticket = generation, provider = ++providerRequest;
        const ownsEditor = () => ownsContext(ticket, id) && current();
        const [next] = await Promise.all([
          readResource(requestJson(aiStatusPath(productLabel.toLowerCase(), id)), () => ownsEditor() && provider === providerRequest),
          refresh({ editor: ownsEditor }),
        ]);
        if (!ownsEditor()) return;
        if (provider === providerRequest) runtime = next;
      }
      if (!current()) return;
      if (loadFailed) { settingsStatus.textContent = "Could not load settings. Refresh the assistant and try again."; return; }
      populateModels();
      populateScopedReasoningOptions(settingsReasoning, runtime, selected(), chat?.reasoningEffort || settings?.reasoningEffort || "default", active(chat));
      renderProviders(); renderPermissions();
      settingsStatus.textContent = active(chat) ? "Saving permissions stops the current turn and clears its pending batch. Send a follow-up to continue with the new permissions." : "";
    } catch (error) {
      if (current()) settingsStatus.textContent = error.message;
    }
  }
  function renderPermissions() {
    const availableActions = chat?.availableActions || getAvailableActions?.(settings?.actions || []);
    const allowed = availableActions ? new Set(availableActions) : null;
    const actions = (settings?.actions || []).filter(action => !allowed || allowed.has(action.id));
    permissionEditor = renderPermissionBundles(permissionList, actions, chat?.modes || settings?.modes, { attribute: "data-action" });
    if (allowed && permissionScopeNote) permissionList.prepend(el("p", permissionScopeNote, "model-ai-muted"));
    controls();
  }
  function persistSettings() {
    if (busy || loadFailed || !permissionEditor) return;
    const modes = { ...(chat?.modes || settings?.modes || {}), ...Object.fromEntries([...permissionList.querySelectorAll("select[data-action]")].map(control => [control.dataset.action, control.value])) };
    const choice = selected();
    return savePreferences({
      modes, providerId: chat?.providerId || choice?.providerId, aiModelId: chat?.aiModelId || choice?.id,
      reasoningEffort: reasoningForSelection(runtime, choice, settingsReasoning.value),
    }, "Assistant settings saved.", true);
  }
  async function refreshProviders({ refresh = false } = {}) {
    const ticket = generation, id = subject(), request = ++providerRequest;
    const current = () => ownsContext(ticket, id) && request === providerRequest;
    const next = await readResource(requestJson(aiStatusPath(productLabel.toLowerCase(), id, refresh), { timeoutMs: refresh ? 20_000 : 10_000 }), current);
    if (!current()) return;
    runtime = next;
    populateModels();
    if (settingsDialog.open) renderProviders();
    if (messages.querySelector(".model-ai-empty")) render();
    else controls();
    if (refresh && (runtime.healthy === false || runtime.providers?.some(provider => provider.catalogError))) {
      throw new Error(runtime.message || "Could not check available models. Try again.");
    }
  }
  function renderProviders() {
    providers.replaceChildren();
    for (const provider of runtime?.providers || []) {
      const card = element("details", { className: "model-ai-provider" }, [element("summary", {}, [el("strong", provider.name), el("span", providerConnectionState(provider))])]);
      card.open = !provider.available || provider.id === chat?.providerId;
      if (provider.privacy || provider.privacyNotice) card.append(el("p", provider.privacy || provider.privacyNotice));
      if (provider.id === "opencode") card.append(el("p", zenConnectionNotice, "model-ai-muted"));
      else if (provider.id === "instance-codex") card.append(el("p", `${sharedCodexConnectionNotice} ${sharedCodexPolicy(provider)}`, "model-ai-muted"));
      else if (provider.authenticated && ["openai", "openai-codex"].includes(provider.id)) card.append(button("Disconnect", async () => {
        if (!confirm(`Disconnect ${provider.name}? Other conversations using this provider will also be affected.`)) return;
        try { await requestJson(`/api/v1/ai/credentials/${encodeURIComponent(provider.id)}`, { method: "DELETE" }); await refreshProviders(); } catch (error) { settingsStatus.textContent = error.message; }
      }));
      else if (apiKeyProviderDetails[provider.id]) {
        const details = apiKeyProviderDetails[provider.id];
        const key = element("input", { attrs: { type: "password", autocomplete: "off", required: "", "aria-label": details.label, placeholder: details.label } });
        const connect = element("button", { type: "submit", className: "ui-button", text: "Connect" });
        const auth = element("form", { className: "model-ai-auth" }, [key, connect]);
        auth.onsubmit = async event => { event.preventDefault(); connect.disabled = true; try { await requestJson(`/api/v1/ai/credentials/${encodeURIComponent(provider.id)}`, { method: "POST", body: { apiKey: key.value } }); key.value = ""; await refreshProviders(); settingsStatus.textContent = `${provider.name} connected.`; } catch (error) { settingsStatus.textContent = error.message; connect.disabled = false; } };
        card.append(auth);
      } else if (provider.id === "openai-codex") {
        if (login) {
          card.open = true; card.append(el("p", login.userCode ? "Enter this code at OpenAI:" : "Preparing device sign-in…"), el("strong", login.userCode || ""));
          try { const url = new URL(login.verificationUrl); if (url.protocol === "https:") card.append(element("a", { text: "Continue at OpenAI", attrs: { href: url.href, target: "_blank", rel: "noopener noreferrer" } })); } catch { /* URL arrives after device sign-in starts. */ }
          const cancelLogin = button("Cancel sign-in", async () => {
            if (!login?.id) return;
            try { await requestJson(`/api/v1/ai/prototype/logins/${encodeURIComponent(login.id)}`, { method: "DELETE" }); clearTimeout(loginTimer); login = null; renderProviders(); } catch (error) { settingsStatus.textContent = error.message; }
          }); cancelLogin.disabled = !login.id; card.append(cancelLogin);
        } else card.append(button("Connect Codex", async () => {
          login = {}; renderProviders();
          try { const result = await requestJson("/api/v1/ai/prototype/login", { method: "POST" }); login = result; await pollLogin(result); }
          catch (error) { login = null; renderProviders(); settingsStatus.textContent = error.message; }
        }));
      }
      providers.append(card);
    }
    if (!providers.children.length) providers.append(el("p", runtime?.message || "No providers are configured."));
  }
  async function pollLogin(current) {
    try {
      const state = await requestJson(`/api/v1/ai/prototype/logins/${encodeURIComponent(current.id)}`);
      if (login !== current) return;
      if (state.status === "succeeded") { login = null; await refreshProviders(); settingsStatus.textContent = "Codex connected."; return; }
      if (state.status !== "pending") throw new Error(state.message || "Sign-in expired. Try connecting again.");
      Object.assign(current, state); renderProviders(); loginTimer = setTimeout(() => void pollLogin(current), 2000);
    } catch (error) { if (login === current) { login = null; renderProviders(); settingsStatus.textContent = error.message; } }
  }
  let historyRequest = 0;
  async function showHistory() {
    const request = ++historyRequest, id = subject();
    const current = () => request === historyRequest && historyDialog.open && subject() === id;
    historyDialog.showModal(); historyBody.replaceChildren(el("p", "Loading conversations…"));
    try {
      const list = await requestJson(`${api}/chats?${subjectQueryKey}=${encodeURIComponent(subject())}`);
      if (!current()) return;
      historyBody.replaceChildren();
      for (const item of list.chats || []) {
        const openChat = button(item.title || "Untitled conversation", async () => {
          const ticket = beginChange();
          try {
            const snapshot = await requestSnapshot(`${api}/chats/${encodeURIComponent(item.id)}`);
            if (!current() || !ownsContext(ticket, id)) return;
            const next = snapshot.data;
            if (next.id !== item.id || next[subjectKey] !== id) return;
            if (resourcesReady) { loadFailed = false; tell(); }
            await accept(snapshot);
            if (!current() || !ownsContext(ticket, id) || chat?.id !== item.id) return;
            historyDialog.close(); input.value = ""; input.focus();
          } catch (error) {
            if (current() && ownsContext(ticket, id)) {
              if (chat?.id === item.id || error.status !== 404) clearDenied(error);
              if (current()) historyBody.append(el("p", error.message, "model-ai-failure"));
            }
          } finally {
            finishChange(ticket);
          }
        });
        const remove = button(`Delete ${item.title || "conversation"}`, async () => {
          if (!confirm(`Delete “${item.title || "this conversation"}” and its saved messages? This cannot be undone.`)) return;
          remove.disabled = true;
          try {
            await requestJson(`${api}/chats/${encodeURIComponent(item.id)}`, { method: "DELETE" });
            if (chat?.id === item.id) { clearSelection(); populateModels(); render(); }
            if (current()) await showHistory();
          } catch (error) {
            if (!current()) return;
            if (chat?.id === item.id || error.status !== 404) clearDenied(error);
            if (current()) historyBody.append(el("p", error.message, "model-ai-failure"));
            remove.disabled = false;
          }
        }, "delete");
        remove.classList.add("danger");
        historyBody.append(element("article", {}, [element("div", {}, [openChat, el("small", `${item.aiModelId || ""}${item.id === chat?.id ? " · Current" : ""}${item.updatedAt ? ` · ${new Date(item.updatedAt).toLocaleString()}` : ""}`)]), remove]));
      }
      if (!historyBody.children.length) historyBody.append(el("p", `No saved conversations for this ${subjectLabel} yet.`));
    } catch (error) {
      if (current()) { clearDenied(error); historyBody.replaceChildren(el("p", error.message, "model-ai-failure")); }
    }
  }
  window.addEventListener("beforeunload", () => { stopPolling(); clearTimeout(loginTimer); });
  return {
    open,
    async subjectChanged() {
      if (contextId === getSubjectId()) return;
      clearSelection(); input.value = ""; draftTarget = null; tell(); contextId = getSubjectId();
      messages.replaceChildren(); operationViews.clear();
      if (settingsDialog.open) settingsDialog.close();
      if (historyDialog.open) historyDialog.close();
      if (opened) await loadCurrentContext();
    },
  };
}

export function createModelAssistant({ trigger, getModelId, onModelChanged, api = "/api/v1/schemoo/ai" }) {
  const assistant = createProductAssistant({
    trigger, getSubjectId: getModelId, onSubjectChanged: onModelChanged, api,
    productLabel: "Schemoo", subjectLabel: "model", subjectKey: "modelId",
    allowEmptySubject: true,
    subjectQueryKey: "model_id", revisionKey: "modelRevision", title: "Model assistant",
    emptyTitle: "Shape your semantic model",
    emptyDescription: "Explore tables and relationships, explain a filter, or describe a model change. Your saved model provides the context.",
    examplePrompts: ["Explain this model and its relationships.", "Check this model for issues.", "Help me build a useful preview query."],
    resultOperations: ["execute_model", "get_execution", "get_result_page", "parameter_values", "domain_values"],
  });
  return { ...assistant, modelChanged: assistant.subjectChanged };
}
