import { reasoningForSelection } from "#common/ai-reasoning.js";
import { nearBottom } from "#common/ai-timeline.js";
import { defaultCapabilities } from "./assistant-providers.js";

// A draft has no server identity. Only New or a validated prompt can give it
// one. Keep that identity if creating the chat succeeds but sending fails.
export function bindAssistantDraft({
  elements, context, request, signal, attachment, timeline, progress, updateContextControls, updateSend,
  onCreated, onDesign, setNotice, showError, showRefreshFailure,
}) {
  const { input, form, send, body, newButton } = elements;
  let revision = 0;
  let busy = false;
  let selection = null;

  function checkContext(chat, model, source) {
    const current = context();
    if (signal.aborted || !current.workspace || chat !== current.chat || source !== attachment.source
        || current.model?.providerId !== model.providerId || current.model?.id !== model.id
        || (chat && (chat.workspaceId !== current.workspace || chat.providerId !== model.providerId || chat.modelId !== model.id))) {
      throw new Error("The assistant context changed. Review the message before sending.");
    }
  }

  async function create({ workspace, chat, model, settings, runtime }) {
    const next = await request(`/api/v1/schemii/workspaces/${workspace}/ai/chats`, {
      method: "POST", body: {
        title: "New conversation", providerId: model.providerId, modelId: model.id,
        capabilities: chat?.capabilities || defaultCapabilities(settings),
        reasoningEffort: reasoningForSelection(runtime, model, chat?.reasoningEffort || settings.defaultReasoningEffort),
      },
    });
    const current = context();
    if (!next?.id || next.workspaceId !== workspace || next.providerId !== model.providerId || next.modelId !== model.id
        || current.workspace !== workspace || current.chat !== chat) {
      throw new Error("Couldn’t verify the new conversation.");
    }
    return next;
  }

  function failed(error, write, workingSource) {
    // Losing a POST response is not evidence that the server rejected it.
    if (write && (!error.status || error.status >= 500 || error.code === "invalid_response" || error.code === "route_conflict")) {
      if (workingSource) attachment.requireChoice();
      showRefreshFailure(`Couldn’t confirm ${write}. Retry only reloads history. Check it before sending again.`);
    } else showError(error);
  }

  function setBusy(value) {
    busy = value;
    updateContextControls();
  }

  newButton.addEventListener("click", async () => {
    const current = context();
    if (busy || newButton.disabled || !current.model) return;
    let creating = false;
    setBusy(true);
    try {
      checkContext(current.chat, current.model, attachment.source);
      creating = true;
      const next = await create(current);
      creating = false;
      onCreated(next, true);
      setNotice(current.chat ? "Started a new conversation. Your previous conversation remains in history." : "Started a new conversation.");
      if (elements.panel.open) input.focus();
    } catch (error) {
      if (!signal.aborted) failed(error, creating && "the new conversation");
    } finally { setBusy(false); }
  }, { signal });

  input.addEventListener("input", () => { revision++; updateSend(); }, { signal });
  input.addEventListener("keydown", event => {
    if (event.key === "Enter" && !event.shiftKey && !event.isComposing) { event.preventDefault(); form.requestSubmit(); }
  }, { signal });

  form.addEventListener("submit", async event => {
    event.preventDefault();
    const draft = input.value, text = draft.trim(), submitted = revision;
    const current = context();
    const { model, runtime, workspace } = current;
    if (!text || !model || busy || send.disabled) return;
    const workingSource = attachment.source;
    if (workingSource && !["openai", "openai-codex"].includes(model.providerId)) {
      return setNotice("Select a personal OpenAI or Codex model for this working copy.", "error");
    }
    const provider = runtime.providers.find(item => item.id === model.providerId);
    const acknowledge = model.providerId === "opencode";
    if (acknowledge && !window.confirm(`${provider.privacy || provider.privacyNotice || "OpenCode Zen free models may use prompts and responses for training. Do not send sensitive, private, or confidential data."}\n\nSend this message and the conversation context to this provider?`)) return;
    const follow = nearBottom(body);
    let write, sent = false;
    input.value = "";
    setBusy(true);
    timeline.beginActivity();
    setNotice("");
    if (follow) body.scrollTop = body.scrollHeight;
    try {
      let { chat } = current;
      checkContext(chat, model, workingSource);
      const design = await request(`/api/v1/schemii/workspaces/${workspace}/design`);
      checkContext(chat, model, workingSource);
      if (design.workspaceId !== workspace || !Number.isInteger(design.revision)) throw new Error("Couldn’t verify the saved design.");
      onDesign(design);
      if (!chat) {
        write = "the new conversation";
        chat = await create(current);
        write = null;
        onCreated(chat, false);
        checkContext(chat, model, workingSource);
      }
      write = "message delivery";
      const turn = await request(`/api/v1/schemii/ai/chats/${chat.id}/messages`, {
        method: "POST", body: {
          text, expectedChatRevision: chat.revision, expectedDesignRevision: design.revision, workingSource,
          ...(acknowledge ? { acknowledgeProviderDataPolicy: true } : {}),
        },
      });
      sent = true;
      timeline.acceptTurn(turn.id);
      attachment.clear();
      await progress.refresh();
    } catch (error) {
      if (signal.aborted) return;
      if (sent) showRefreshFailure("Message sent. Refresh to check the current turn.");
      else {
        if (revision === submitted && !input.value) input.value = draft;
        timeline.clearActivity();
        failed(error, write, workingSource);
      }
    } finally { setBusy(false); }
  }, { signal });

  return {
    // Overlay just the local model choice on fresh settings. Reopening must
    // pick up changed permissions and revisions, even with an unsent draft.
    restore(settings, models) {
      if (selection) return { ...settings, ...selection };
      const model = settings.defaultModelId
        ? models.find(item => item.providerId === settings.defaultProviderId && item.id === settings.defaultModelId) : models[0];
      if (!model) return settings;
      return { ...settings, defaultProviderId: model.providerId, defaultModelId: model.id,
        defaultReasoningEffort: reasoningForSelection(context().runtime, model, settings.defaultReasoningEffort) };
    },
    choose(model, effort) {
      selection = { defaultProviderId: model.providerId, defaultModelId: model.id, defaultReasoningEffort: effort };
      return { ...context().settings, ...selection };
    },
    resetSelection() { selection = null; },
    async saveDefaults(model, capabilities, reasoningEffort) {
      const { settings } = context();
      const saved = await request("/api/v1/schemii/ai/settings", {
        method: "PUT", body: {
          expectedRevision: settings.revision, enabled: settings.enabled,
          defaultProviderId: model.providerId, defaultModelId: model.id,
          defaultCapabilities: capabilities, defaultReasoningEffort: reasoningEffort,
        },
      });
      selection = null;
      return saved;
    },
    get busy() { return busy; },
    fill(prompt) { input.value = prompt; revision++; updateSend(); input.focus(); },
  };
}
