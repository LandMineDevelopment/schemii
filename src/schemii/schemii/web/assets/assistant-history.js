import { requestJson } from "#common/http.js";
import { formatDate } from "#common/ai-presentation.js";
import { createLatestRequestController } from "./request-coordinator.js";
import { createIconButton } from "#common/ui.js";

export async function listConversations(workspace, signal) {
  const { chats } = await requestJson(`/api/v1/schemii/ai/chats?workspaceId=${encodeURIComponent(workspace)}`, { signal });
  if (chats.some(chat => chat.workspaceId !== workspace)) throw new Error("Couldn’t verify the workspace for this history.");
  return chats;
}

export function bindAssistantHistory({
  panel, button, getChat, workspaceId, onSelect, onDelete, onRename, showError, signal,
}) {
  const elements = {
    historyDialog: document.querySelector("#ai-history-dialog"),
    historyList: document.querySelector("#ai-history-list"),
    deleteDialog: document.querySelector("#ai-delete-chat-dialog"),
    deleteCopy: document.querySelector("#ai-delete-chat-copy"),
    deleteConfirm: document.querySelector("#ai-delete-chat-confirm"),
  };
  const requests = createLatestRequestController();
  let chats = [];
  let pendingDeleteChatId = null;

  function openDialog(dialog) { if (!dialog.open) dialog.showModal(); }
  function closeDialog(dialog) { if (dialog.open) dialog.close(); }

  function renderHistory() {
    const chat = getChat();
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
    input.addEventListener("input", () => input.setCustomValidity(""));
    cancel.addEventListener("click", renderHistory);
    form.addEventListener("submit", async event => {
      event.preventDefault(); const title = input.value.trim(); if (!title || title === item.title) { renderHistory(); return; }
      input.readOnly = save.disabled = true;
      let updated;
      try {
        updated = await requestJson(`/api/v1/schemii/ai/chats/${item.id}`, { method: "PATCH", body: { expectedRevision: item.revision, title } });
      } catch (error) {
        input.readOnly = save.disabled = false;
        input.setCustomValidity(error.message);
        input.reportValidity();
        return;
      }
      if (signal.aborted || !panel.open) return;
      chats = chats.map(value => value.id === item.id ? updated : value);
      renderHistory();
      if (getChat()?.id === item.id) await onRename(updated);
    });
  }

  function requestConversationDelete(item) {
    pendingDeleteChatId = item.id;
    elements.deleteCopy.textContent = `“${item.title}” and its saved messages will be removed. This cannot be undone.`;
    closeDialog(elements.historyDialog);
    openDialog(elements.deleteDialog);
  }

  async function openHistory() {
    const workspace = workspaceId();
    if (!workspace) return;
    const read = requests.begin();
    try {
      const next = await listConversations(workspace, read.signal);
      if (!read.isCurrent() || !panel.open || button.disabled || workspaceId() !== workspace) return;
      chats = next;
      renderHistory();
      openDialog(elements.historyDialog);
    } catch (error) {
      if (read.isCurrent()) showError(error);
    } finally {
      read.finish();
    }
  }

  function restoreHistory() {
    pendingDeleteChatId = null;
    closeDialog(elements.deleteDialog);
    renderHistory();
    openDialog(elements.historyDialog);
  }

  button.addEventListener("click", openHistory, { signal });
  for (const control of document.querySelectorAll("[data-ai-history-close]")) {
    control.addEventListener("click", () => elements.historyDialog.close(), { signal });
  }
  for (const control of document.querySelectorAll("[data-ai-delete-cancel]")) {
    control.addEventListener("click", restoreHistory, { signal });
  }

  elements.deleteConfirm?.addEventListener("click", async () => {
    const item = chats.find(value => value.id === pendingDeleteChatId); if (!item) return;
    elements.deleteConfirm.disabled = true;
    try {
      await requestJson(`/api/v1/schemii/ai/chats/${item.id}`, { method: "DELETE" });
      if (signal.aborted || !panel.open) return;
      chats = chats.filter(value => value.id !== item.id);
      if (getChat()?.id === item.id) await onDelete(chats[0] || null);
      if (elements.deleteDialog.open && pendingDeleteChatId === item.id) restoreHistory();
    } catch (error) { showError(error); }
    finally { elements.deleteConfirm.disabled = false; }
  }, { signal });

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
      if (event.target.closest(".ai-history-open")) {
        closeDialog(elements.historyDialog);
        if (getChat()?.id !== item.id) await onSelect(item);
      }
    } catch (error) { showError(error); }
  }, { signal });

  function close() {
    requests.cancel();
    closeDialog(elements.historyDialog);
    closeDialog(elements.deleteDialog);
    pendingDeleteChatId = null;
    chats = [];
    elements.historyList.replaceChildren();
  }

  signal.addEventListener("abort", close, { once: true });
  return { close };
}
