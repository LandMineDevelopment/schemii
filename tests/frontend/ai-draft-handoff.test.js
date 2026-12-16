import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import { runInNewContext } from "node:vm";
import { extractLinkedSqlDraft } from "../../src/schemii/schemii/web/assets/workspace-navigation.js";

const source = readFileSync(new URL("../../src/schemii/schemii/web/assets/ai-assistant.js", import.meta.url), "utf8");
const section = (first, last) => source.slice(source.indexOf(first), source.indexOf(last));
const workspace = `ws_${"a".repeat(32)}`;
const other = `ws_${"b".repeat(32)}`;
const href = id => `https://example.test/?workspace=${id}&table=orders&campaign=test`;
const sql = "SELECT 'a+b & c';";

// Exercise the real confirmation and history-card listeners with a separate
// location, chat, operation and deferred API response in every case.
function fixture(action) {
  let confirm, click, respond;
  const requests = [];
  const proposal = { id: "script", actionType: "console_script", chatId: "chat", details: { sql } };
  const operation = {
    id: "result", chatId: "chat", proposalId: proposal.id, kind: "console_script",
    status: "succeeded", resourceKind: "consoleDraft", resourceId: workspace,
  };
  const context = {
    URL, URLSearchParams, location: { href: href(workspace) },
    chat: { id: "chat", workspaceId: workspace }, timelineOperations: [operation],
    pendingProposal: proposal, pendingProposalBatch: null, proposalReviewOpenedAt: 0,
    elements: {
      proposalConfirm: { addEventListener(_, handler) { confirm = handler; } },
      body: { addEventListener(_, handler) { click = handler; } },
    },
    setAssistantStatus() {}, setNotice() {}, closeProposalReview() {}, refreshAfterDecision() {},
    stopProgress() {}, clearActivity() {}, turns: new Map(), renderAttachment() {},
    loadFailed: false, reconcileDecision(_, error) { throw error; },
    requestJson(path, options) {
      requests.push([path, options?.method ?? "GET"]);
      return new Promise(resolve => { respond = resolve; });
    },
  };
  context.elements.messages = { replaceChildren() {} };
  runInNewContext(section("function setAssistantConsoleWorkspace(", "let settings =")
    + section("function workspaceId()", "function setNotice(")
    + section("function resetConversation()", "function escapeHtml(")
    + section("function beginConsoleLink(", "elements.button?.addEventListener(")
    + section("elements.proposalConfirm?.addEventListener(", "elements.deleteConfirm?.addEventListener(")
    + section("const decisionSelector =", "document.addEventListener(\"visibilitychange\""), context);
  context.setAssistantConsoleWorkspace(workspace);
  const card = { dataset: { operationId: operation.id, proposalId: proposal.id } };
  return {
    context, requests, operation, proposal,
    start: () => action === "approval" ? confirm() : click({ target: {
      closest: selector => ["[data-operation-id]", "[data-open-console]"].includes(selector) ? card : null,
    } }),
    finish: () => respond(action === "approval" ? operation : { proposals: [proposal] }),
  };
}

for (const action of ["approval", "history"]) {
  test(`a delayed ${action} keeps the source chat's workspace and SQL`, async () => {
    const f = fixture(action);
    const done = f.start();
    assert.deepEqual(f.requests, [action === "approval"
      ? ["/api/v1/schemii/ai/chats/chat/proposals/script/executions", "POST"]
      : ["/api/v1/schemii/ai/chats/chat/proposals", "GET"]]);
    f.context.chat = { ...f.context.chat, revision: 2 }; // Ordinary progress refresh.
    f.finish();
    await done;
    assert.deepEqual(extractLinkedSqlDraft(f.context.location.href), {
      workspaceId: workspace, sql, href: `/?workspace=${workspace}&campaign=test&layer=sql`,
    });
  });

  for (const change of ["workspace", "chat", "workspace round trip", "chat reset", "receipt destination"]) {
    test(`a delayed ${action} ignores stale SQL (${change})`, async () => {
      const f = fixture(action);
      const done = f.start();
      if (change === "chat") f.context.chat = { ...f.context.chat, id: "new" };
      if (change === "workspace") f.context.location.href = href(other);
      if (change === "workspace round trip") {
        f.context.setAssistantConsoleWorkspace(other);
        f.context.setAssistantConsoleWorkspace(workspace);
      }
      if (change === "chat reset") f.context.resetConversation();
      if (change === "receipt destination") f.operation.resourceId = other;
      const before = f.context.location.href;
      f.finish();
      await done;
      assert.equal(f.context.location.href, before);
    });
  }

  test(`a stale ${action} control cannot start a request for a different active workspace`, async () => {
    const f = fixture(action);
    f.context.setAssistantConsoleWorkspace(other);
    await f.start();
    assert.deepEqual(f.requests, []);
    assert.equal(f.context.location.href, href(workspace));
  });
}
