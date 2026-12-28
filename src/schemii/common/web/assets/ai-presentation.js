import { element } from "./dom.js";
import { createIconButton, createIconElement } from "./ui.js";
import { renderMarkdown } from "./ai-markdown.js";
import { reasoningLabel } from "./ai-reasoning.js";

export function formatDate(value) {
  const date = new Date(value);
  if (!value || Number.isNaN(date.valueOf())) return "";
  const sameDay = date.toDateString() === new Date().toDateString();
  return new Intl.DateTimeFormat(undefined, sameDay
    ? { hour: "numeric", minute: "2-digit" }
    : { month: "short", day: "numeric", hour: "numeric", minute: "2-digit" }
  ).format(date);
}

export const modelValue = (providerId, modelId) => `${providerId || ""}\u0000${modelId || ""}`;

export const apiKeyProviderDetails = Object.freeze({
  openai: { label: "OpenAI API key" },
});

export function providerConnectionState(provider) {
  if (["opencode", "instance-codex"].includes(provider.id)) return provider.available ? "Available" : "Unavailable";
  return provider.authenticated ? "Connected" : provider.available ? "Available" : "Not connected";
}

export const zenConnectionNotice = "An administrator manages Zen access for each person, app, and database. Your app and database permissions still apply.";
export const sharedCodexConnectionNotice = "An administrator manages shared ChatGPT Codex access for each person, app, and database. Your app and database permissions still apply. Your personal Codex sign-in remains separate.";

export function sharedCodexPolicy(provider) {
  if (!provider?.adminManaged || !provider.selectedModelId) return "";
  const model = provider.models?.find(item => item.id === provider.selectedModelId);
  return `Administrator policy: ${model?.name || provider.selectedModelId} · ${reasoningLabel(provider.selectedReasoningEffort || "default")} reasoning. Model and reasoning are managed in Administration.`;
}

export function aiStatusPath(product, resourceId, refresh = false) {
  const query = new URLSearchParams();
  if (product && resourceId) {
    query.set("product", product);
    query.set("resourceId", resourceId);
  }
  if (refresh) query.set("refresh", "true");
  return `/api/v1/ai/status${query.size ? `?${query}` : ""}`;
}

export function availableModels(status) {
  return (status?.providers || []).flatMap(provider => (provider.available ? provider.models || [] : [])
    .filter(model => model.status === "active")
    .map(model => ({ ...model, providerId: provider.id, providerName: provider.name })));
}

export function populateModelOptions(select, models, providerId, modelId) {
  const current = modelValue(providerId, modelId);
  select.replaceChildren(...models.map(model => element("option", {
    text: `${model.name} · ${model.providerName}`, dataset: { provider: model.providerName }, attrs: { value: modelValue(model.providerId, model.id) },
  })));
  if (modelId && !models.some(model => modelValue(model.providerId, model.id) === current)) {
    select.prepend(element("option", { text: `${modelId} · unavailable — choose another model`, attrs: { value: current, disabled: "" } }));
  }
  if (modelId) select.value = current;
}

/** Only an active model from a healthy runtime can receive a new prompt. */
export function modelIssue(runtime, models, selected) {
  if (runtime?.enabled === false) {
    return { status: "Unavailable", title: "Assistant disabled", description: "Ask your administrator to enable the assistant for this deployment.", retry: true };
  }
  if (!runtime || runtime.healthy === false) {
    return { status: "Unavailable", title: "Assistant unavailable", description: runtime?.message || "The assistant service is unavailable. Check the connection and try again.", retry: true };
  }
  if (!models.length) {
    return { status: "Setup needed", title: "No AI models available", description: "Connect a provider in settings or ask your administrator for AI model access." };
  }
  if (!selected) {
    return { status: "Choose model", title: "Choose an available AI model", description: "Select an AI model above to continue. Your conversation and draft will stay here." };
  }
  return null;
}

export function setAssistantStatus(node, label) {
  if (node.textContent !== label) node.textContent = label;
  node.dataset.status = label.toLowerCase();
}

export function assistantEmpty({ title, description, prompts = [], onPrompt, issue, onSettings, onRetry }) {
  const section = element("section", { className: "ai-empty-state" }, [
    createIconElement(issue?.retry ? "refresh" : issue ? "settings" : "assistant"),
    element("h3", { text: issue?.title || title }),
    element("p", { text: issue?.description || description }),
  ]);
  function action(label, handler, className) {
    const button = element("button", { type: "button", text: label, className });
    button.onclick = handler;
    section.append(button);
    return button;
  }
  if (issue) {
    if (issue.retry) action("Retry", onRetry, "ui-button primary");
    else action("Open settings", onSettings, "ui-button primary");
  } else {
    for (const prompt of prompts) action(prompt, () => onPrompt(prompt), "ai-prompt").append(createIconElement("later"));
  }
  return section;
}

// Keep raw message text out of HTML attributes. The copy control and focus
// survive partial responses, while only changed Markdown needs parsing.
const messageViews = new WeakMap();

export function createMessageNode(message, { assistantName = "Assistant", onError = () => {}, existing = null } = {}) {
  const role = ["user", "assistant", "system"].includes(message.role) ? message.role : "system";
  let view = messageViews.get(existing);
  if (!view || existing.dataset.messageRole !== role) {
    const article = element("article", { className: `ai-message ${role}`, dataset: { messageId: message.id || "", messageRole: role, messageTurnId: message.turnId || "" } });
    const label = element("strong");
    const time = element("time");
    const content = element("div", { className: "ai-message__content" });
    const privacy = element("span", { className: "ai-message__privacy", text: "Temporary · not saved" });
    const meta = element("div", { className: "ai-message__meta" }, [label, time]);
    if (role !== "user") {
      const copy = createIconButton({ icon: "copy", label: "Copy message", placement: "left", className: "ai-message__copy" });
      copy.addEventListener("click", async () => {
        try {
          await navigator.clipboard.writeText(view.text);
          copy.classList.add("copied"); copy.setAttribute("aria-label", "Copied");
          globalThis.setTimeout(() => { copy.classList.remove("copied"); copy.setAttribute("aria-label", "Copy message"); }, 1200);
        } catch { onError("Could not copy the message. Select its text and copy it manually."); }
      });
      meta.append(copy);
    }
    article.append(meta, element("div", { className: "ai-message__surface" }, [content]));
    view = { article, label, time, content, privacy };
    messageViews.set(article, view);
  }
  const { article, label, time, content, privacy } = view;
  const name = role === "assistant" ? assistantName : role === "user" ? "You" : "System";
  if (label.textContent !== name) label.textContent = name;
  if (article.dataset.timestamp !== (message.createdAt || "")) {
    article.dataset.timestamp = message.createdAt || "";
    time.dateTime = article.dataset.timestamp;
    time.textContent = formatDate(message.createdAt);
  }
  if (view.text !== message.text) {
    view.text = message.text;
    content.replaceChildren(renderMarkdown(message.text));
  }
  if (message.transient && !privacy.parentElement) article.append(privacy);
  if (!message.transient && privacy.parentElement) privacy.remove();
  return article;
}

/** Streaming is a separate tail, never a reason to regroup saved turns. */
export function updateStream(parent, existing, { text, turnId, assistantName, onError, transient = false }) {
  if (!text || !parent) {
    existing?.remove();
    return null;
  }
  if (existing && existing.dataset.messageTurnId !== (turnId || "")) {
    existing.remove();
    existing = null;
  }
  const message = {
    id: turnId ? `stream:${turnId}` : "stream", role: "assistant", turnId, text, transient,
    createdAt: existing?.dataset.timestamp || new Date().toISOString(),
  };
  const node = createMessageNode(message, { assistantName, existing, onError });
  if (node.parentElement !== parent) parent.append(node);
  return node;
}
