import { populateScopedReasoningOptions, reasoningForSelection } from "#common/ai-reasoning.js";
import { requestJson } from "#common/http.js";
import {
  apiKeyProviderDetails, providerConnectionState, zenConnectionNotice, sharedCodexConnectionNotice,
  sharedCodexPolicy, aiStatusPath, populateModelOptions,
} from "#common/ai-presentation.js";
import { permissionValues, renderPermissionBundles, bindContextSelection, bindSettingsDialog, focusActionPermissions } from "#common/ai-permissions.js";
import { createLatestRequestController } from "./request-coordinator.js";
import { enhanceModelPicker } from "#common/ai-model-picker.js";

export function defaultCapabilities(settings) {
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

export function bindAssistantProviders({
  panel, model, settingsButton, permissions, context, selectedModel, workspaceId, loadAssistant,
  onStatus, onSave, showError, signal,
}) {
  const elements = {
    settingsReasoning: document.querySelector("#ai-settings-reasoning"),
    settingsDialog: document.querySelector("#ai-settings-dialog"),
    settingsBody: document.querySelector("#ai-settings-dialog .ai-settings-body"),
    settingsForm: document.querySelector("#ai-settings-form"),
    permissionHeading: document.querySelector("#ai-action-permissions"),
    permissionActions: document.querySelector("#ai-permission-actions"),
    settingsModel: document.querySelector("#ai-settings-model"),
    settingsStatus: document.querySelector("#ai-settings-status"),
    providerList: document.querySelector("#ai-provider-list"),
  };
  const reads = createLatestRequestController();
  let providerLogin = null;
  let loginTimer = null;
  let permissionEditor = null;
  let settingsSaving = false;
  let settingsRequest = 0;
  const openDialog = bindSettingsDialog(elements.settingsDialog, settingsButton, signal);
  const refreshContextSelection = bindContextSelection(elements.settingsForm.querySelector("[data-context-permissions]"), { signal });

  function clearProviderLogin() {
    globalThis.clearTimeout(loginTimer);
    providerLogin?.poll?.abort();
    providerLogin = null;
  }

  function cancelLogin(id) {
    return requestJson(`/api/v1/ai/prototype/logins/${encodeURIComponent(id)}`, { method: "DELETE" });
  }

  function stopLogin() {
    const login = providerLogin;
    clearProviderLogin();
    // Release an allocated slot even if its initial POST returned after close.
    // Expiration on the service covers an interrupted release.
    if (login?.id && !login.cancelling && !login.completed) void cancelLogin(login.id).catch(() => {});
  }

  async function pollProviderLogin(login) {
    if (providerLogin !== login || login.cancelling || !elements.settingsDialog.open) return;
    const poll = new AbortController();
    login.poll = poll;
    try {
      const state = await requestJson(`/api/v1/ai/prototype/logins/${encodeURIComponent(login.id)}`, { signal: poll.signal });
      if (poll.signal.aborted) return;
      if (state.status === "succeeded") {
        login.completed = true;
        await refreshProviderStatus();
        if (poll.signal.aborted) return;
        clearProviderLogin();
        renderProviders();
        elements.settingsStatus.textContent = "Codex connected to your account.";
        return;
      }
      if (state.status !== "pending") throw new Error(state.message || "Sign-in expired. Connect again.");
      Object.assign(login, { userCode: state.userCode, verificationUrl: state.verificationUrl });
      renderProviders();
      loginTimer = globalThis.setTimeout(() => void pollProviderLogin(login), 2000);
    } catch (error) {
      if (poll.signal.aborted) return;
      clearProviderLogin();
      renderProviders();
      elements.settingsStatus.textContent = error.message;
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
      cancel.disabled = !login.id || login.completed || login.cancelling;
      cancel.addEventListener("click", async () => {
        cancel.disabled = true;
        try {
          login.cancelling = true;
          login.poll?.abort();
          await cancelLogin(login.id);
          if (providerLogin === login) { clearProviderLogin(); renderProviders(); elements.settingsStatus.textContent = "Sign-in cancelled."; }
        } catch (error) {
          if (providerLogin !== login) return;
          login.cancelling = false;
          elements.settingsStatus.textContent = error.message;
          cancel.disabled = false;
          globalThis.clearTimeout(loginTimer);
          void pollProviderLogin(login);
        }
      });
      section.append(cancel);
    } else {
      const connect = document.createElement("button"); connect.type = "button"; connect.className = "ui-button compact primary"; connect.textContent = "Connect Codex";
      connect.addEventListener("click", async () => {
        const login = {};
        providerLogin = login;
        renderProviders();
        elements.settingsStatus.textContent = "Preparing device sign-in…";
        try {
          const result = await requestJson("/api/v1/ai/prototype/login", { method: "POST" });
          if (providerLogin !== login) return cancelLogin(result.id).catch(() => {});
          login.id = result.id;
          renderProviders();
          void pollProviderLogin(login);
        } catch (error) {
          if (providerLogin !== login) return;
          clearProviderLogin();
          renderProviders();
          elements.settingsStatus.textContent = error.message;
        }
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
    const { chat, settings, runtime, models } = context();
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
    const workspace = workspaceId();
    const read = reads.begin();
    try {
      const runtime = await requestJson(aiStatusPath("schemii", workspace, refresh), {
        timeoutMs: refresh ? 20_000 : 10_000, signal: read.signal,
      });
      if (!read.isCurrent() || workspaceId() !== workspace) return;
      onStatus(runtime);
      const { chat, settings, models } = context();
      const [providerId, modelId] = elements.settingsModel.value.split("\u0000");
      populateModelOptions(elements.settingsModel, models, providerId || chat?.providerId || settings?.defaultProviderId,
        modelId || chat?.modelId || settings?.defaultModelId);
      populateScopedReasoningOptions(elements.settingsReasoning, runtime, selectedModel(elements.settingsModel),
        elements.settingsReasoning.value || chat?.reasoningEffort || settings?.defaultReasoningEffort || "default", chat?.status === "working");
      renderProviders();
      if (refresh && (runtime.healthy === false || runtime.providers?.some(provider => provider.catalogError))) {
        throw new Error(runtime.message || "Could not check available models. Try again.");
      }
    } catch (error) {
      if (read.isCurrent()) throw error;
    } finally {
      read.finish();
    }
  }

  function fillSettings() {
    const { chat, settings, runtime, models } = context();
    populateModelOptions(elements.settingsModel, models, chat?.providerId || settings?.defaultProviderId, chat?.modelId || settings?.defaultModelId);
    elements.settingsModel.disabled = chat?.status === "working";
    populateScopedReasoningOptions(elements.settingsReasoning, runtime, selectedModel(elements.settingsModel), chat?.reasoningEffort || settings?.defaultReasoningEffort || "default", chat?.status === "working");
    const capabilities = chat?.capabilities || defaultCapabilities(settings);
    permissionEditor = renderPermissionBundles(elements.permissionActions, settings?.permissionActions || [], capabilities.actionModes);
    for (const name of ["liveCatalog", "structuredDataRead", "monitorQueries"]) elements.settingsForm.elements[name].checked = Boolean(capabilities[name]);
    refreshContextSelection();
    elements.settingsStatus.textContent = chat?.status === "working" || chat?.status === "waiting_approval"
      ? "Saving settings stops the current turn and clears pending approvals."
      : "Permission changes apply to this conversation and become the default for new ones.";
    renderProviders();
  }

  async function openSettings(event) {
    if (elements.settingsDialog.open) return;
    const opener = event?.currentTarget || settingsButton;
    const request = ++settingsRequest;
    let providerError = null;
    try {
      if (!context().settings || !context().runtime) await loadAssistant();
      else await refreshProviderStatus();
    } catch (error) {
      if (!context().settings || !context().runtime) { showError(error); return; }
      providerError = error;
    }
    if (!panel.open || signal.aborted || request !== settingsRequest) return;
    fillSettings();
    const providers = elements.providerList.closest(".ai-provider-settings");
    if (context().models.length) elements.settingsForm.after(providers);
    else elements.settingsForm.before(providers);
    if (providerError) elements.settingsStatus.textContent = `Provider status could not be refreshed: ${providerError.message}`;
    openDialog(opener);
    if (opener === permissions) focusActionPermissions(elements.permissionHeading);
    else elements.settingsBody.scrollTop = 0;
  }

  const pickers = [model, elements.settingsModel].map(select =>
    enhanceModelPicker(select, { refresh: () => refreshProviderStatus({ refresh: true }) }));
  settingsButton.addEventListener("click", openSettings, { signal });
  permissions.addEventListener("click", openSettings, { signal });
  elements.settingsModel.addEventListener("change", () => {
    const { runtime } = context();
    const model = selectedModel(elements.settingsModel);
    populateScopedReasoningOptions(elements.settingsReasoning, runtime, model, reasoningForSelection(runtime, model, elements.settingsReasoning.value));
  }, { signal });

  elements.settingsForm?.addEventListener("submit", async event => {
    event.preventDefault(); if (settingsSaving) return;
    const model = selectedModel(elements.settingsModel);
    if (!model) {
      elements.settingsStatus.textContent = "Choose an available model before saving.";
      elements.settingsDialog.querySelector(".ai-model-picker input").focus();
      return;
    }
    const { settings, runtime } = context();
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
      await onSave({ model, capabilities, reasoningEffort: reasoningForSelection(runtime, model, elements.settingsReasoning.value) });
      elements.settingsDialog.close();
    } catch (error) { elements.settingsStatus.textContent = error.message; }
    finally { settingsSaving = false; controls.forEach((control, index) => { control.disabled = disabled[index]; }); permissionEditor?.setBusy(false); }
  }, { signal });

  for (const control of document.querySelectorAll("[data-ai-settings-close]")) {
    control.addEventListener("click", () => elements.settingsDialog.close(), { signal });
  }
  elements.settingsDialog.addEventListener("cancel", event => {
    if (settingsSaving) event.preventDefault();
  }, { signal });
  elements.settingsDialog.addEventListener("close", () => {
    if (elements.settingsDialog.open) return;
    stopLogin();
    elements.providerList.replaceChildren();
  }, { signal });

  function close() {
    settingsRequest++;
    reads.cancel();
    stopLogin();
    if (elements.settingsDialog.open) elements.settingsDialog.close();
  }

  signal.addEventListener("abort", () => {
    close();
    for (const picker of pickers) picker.destroy();
  }, { once: true });
  return { openSettings, refreshProviderStatus, close };
}
