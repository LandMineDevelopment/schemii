import { MAX_LINKED_SQL_LENGTH } from "./workspace-navigation.js";
import { requestJson } from "#common/http.js";
import { queryResultHtml } from "./assistant-timeline.js";

export function bindAssistantConsole({
  messages, notice, timeline, getChat, workspaceId, setNotice, showError, signal,
}) {
  let consoleWorkspaceId = null;
  let pendingConsoleLink = null;
  const results = new Map();

  function setWorkspace(id) {
    if (id !== consoleWorkspaceId) reset();
    consoleWorkspaceId = id;
  }

  async function showQueryResult(operationId) {
    const card = messages.querySelector(`[data-operation-id="${operationId}"]`);
    const target = card?.querySelector(".ai-operation__result");
    if (!target) return;
    const chatId = getChat().id;
    results.get(operationId)?.abort();
    const read = new AbortController();
    results.set(operationId, read);
    const loading = document.createElement("p");
    loading.textContent = "Loading temporary rows…";
    target.replaceChildren(loading);
    read.signal.addEventListener("abort", () => loading.remove(), { once: true });
    try {
      const page = await requestJson(`/api/v1/schemii/ai/chats/${chatId}/operations/${operationId}/query-result`, { signal: read.signal });
      if (read.signal.aborted || getChat()?.id !== chatId) return;
      target.innerHTML = queryResultHtml(page);
    } catch (error) {
      if (read.signal.aborted) return;
      const failure = document.createElement("p");
      failure.className = "ai-warning";
      failure.textContent = error.message;
      target.replaceChildren(failure);
    } finally {
      if (results.get(operationId) === read) results.delete(operationId);
    }
  }

  // Progress updates replace the chat object. Pin its identity and invalidate
  // outstanding requests even if the user leaves and then returns to this chat.
  function beginConsoleLink() {
    invalidateConsoleLink();
    const chat = getChat();
    if (!chat?.workspaceId || chat.workspaceId !== consoleWorkspaceId || chat.workspaceId !== workspaceId()) {
      setNotice("Reopen the assistant in the original workspace to open this SQL draft.", "error");
      return null;
    }
    pendingConsoleLink = { chatId: chat.id, workspaceId: chat.workspaceId, read: new AbortController() };
    return pendingConsoleLink;
  }

  function currentConsoleLink(link) {
    const chat = getChat();
    return link === pendingConsoleLink && chat?.id === link.chatId
      && chat.workspaceId === link.workspaceId && workspaceId() === link.workspaceId;
  }

  function invalidateConsoleLink() {
    pendingConsoleLink?.read.abort();
    if (pendingConsoleLink?.recovery === notice.firstChild && pendingConsoleLink?.recovery) setNotice("");
    pendingConsoleLink = null;
  }

  function offerSqlCopy(link, sql) {
    const limit = MAX_LINKED_SQL_LENGTH.toLocaleString("en-US");
    const explain = message => {
      setNotice(message);
      link.recovery = notice.firstChild;
    };
    explain(`This draft exceeds the ${limit}-character link limit. Copy the full SQL and paste it into a new query in this workspace. Nothing ran.`);
    const copy = document.createElement("button");
    copy.type = "button";
    copy.className = "ui-button compact";
    copy.textContent = "Copy full SQL";
    notice.append(copy);
    const current = () => currentConsoleLink(link) && notice.contains(copy);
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
        notice.append(text);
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

  function reset() {
    invalidateConsoleLink();
    for (const read of results.values()) read.abort();
    results.clear();
  }

  messages.addEventListener("click", async event => {
    const chat = getChat();
    const operationCard = event.target.closest("[data-operation-id]");
    if (operationCard && event.target.closest("[data-show-result]")) { await showQueryResult(operationCard.dataset.operationId); return; }
    if (operationCard && event.target.closest("[data-open-console]")) {
      const operation = timeline.operations.find(item => item.id === operationCard.dataset.operationId);
      if (!operation || operation.chatId !== chat?.id) return;
      const link = beginConsoleLink();
      if (!link) return;
      try {
        const list = await requestJson(`/api/v1/schemii/ai/chats/${link.chatId}/proposals`, { signal: link.read.signal });
        openConsole(link, operation, list.proposals.find(item => item.id === operation.proposalId));
      } catch (error) {
        if (currentConsoleLink(link)) showError(error);
      }
    }
  }, { signal });
  window.addEventListener("pagehide", reset, { signal });
  signal.addEventListener("abort", reset, { once: true });
  return { setWorkspace, reset, beginConsoleLink, openConsole, showQueryResult };
}
