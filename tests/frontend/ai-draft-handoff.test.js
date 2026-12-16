import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import { runInNewContext } from "node:vm";
import { extractLinkedSqlDraft, MAX_LINKED_SQL_LENGTH } from "../../src/schemii/schemii/web/assets/workspace-navigation.js";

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
  const requests = [], copies = [];
  const proposal = { id: "script", actionType: "console_script", chatId: "chat", details: { sql } };
  const operation = {
    id: "result", chatId: "chat", proposalId: proposal.id, kind: "console_script",
    status: "succeeded", resourceKind: "consoleDraft", resourceId: workspace,
  };
  const context = {
    URL, URLSearchParams, MAX_LINKED_SQL_LENGTH, location: { href: href(workspace) },
    chat: { id: "chat", workspaceId: workspace }, timelineOperations: [operation],
    pendingProposal: proposal, pendingProposalBatch: null, proposalReviewOpenedAt: 0,
    elements: {
      notice: {
        children: [], dataset: {},
        set textContent(value) { this.message = value; this.children = []; },
        get textContent() { return this.message; },
        append(node) { this.children.push(node); },
        contains(node) { return this.children.includes(node); },
      },
      proposalConfirm: { addEventListener(_, handler) { confirm = handler; } },
      body: { addEventListener(_, handler) { click = handler; } },
    },
    document: { createElement: tag => ({ tag, setAttribute() {}, focus() {}, select() { this.selected = true; } }) },
    navigator: { clipboard: { writeText: async value => copies.push(value) } },
    setAssistantStatus() {}, closeProposalReview() {}, refreshAfterDecision() {},
    stopProgress() {}, clearActivity() {}, turns: new Map(), renderAttachment() {},
    loadFailed: false, reconcileDecision(_, error) { throw error; },
    requestJson(path, options) {
      requests.push([path, options?.method ?? "GET"]);
      return new Promise(resolve => { respond = resolve; });
    },
  };
  context.elements.messages = { replaceChildren() {} };
  runInNewContext(section("function setAssistantConsoleWorkspace(", "let settings =")
    + section("function workspaceId()", "function modelProblem(")
    + section("function resetConversation()", "function escapeHtml(")
    + section("function beginConsoleLink(", "elements.button?.addEventListener(")
    + section("elements.proposalConfirm?.addEventListener(", "elements.deleteConfirm?.addEventListener(")
    + section("const decisionSelector =", "document.addEventListener(\"visibilitychange\""), context);
  context.setAssistantConsoleWorkspace(workspace);
  const card = { dataset: { operationId: operation.id, proposalId: proposal.id } };
  return {
    context, requests, operation, proposal, copies, notice: context.elements.notice,
    start: () => action === "approval" ? confirm() : click({ target: {
      closest: selector => ["[data-operation-id]", "[data-open-console]"].includes(selector) ? card : null,
    } }),
    finish: () => respond(action === "approval" ? operation : { proposals: [proposal] }),
  };
}

for (const action of ["approval", "history"]) {
  test(`${action} accepts exactly 65,536 characters without truncation`, async () => {
    const f = fixture(action);
    const full = sql.padEnd(65536, "x");
    f.proposal.details.sql = full;
    const done = f.start();
    f.finish();
    await done;
    assert.equal(extractLinkedSqlDraft(f.context.location.href).sql, full);
    assert.deepEqual(f.copies, []);
  });

  test(`${action} keeps 65,537 characters available for explicit copy without navigation`, async () => {
    const f = fixture(action);
    const full = sql.padEnd(65536, "x") + "!";
    f.proposal.details.sql = full;
    const done = f.start();
    f.finish();
    await done;
    assert.equal(f.context.location.href === href(workspace), true, "an oversized link must not navigate");
    assert.match(f.notice.textContent, /65,?536/);
    assert.match(f.notice.textContent, /copy.*paste/i);
    assert.deepEqual(f.copies, []);
    const copy = f.notice.children.find(node => node.tag === "button");
    await copy.onclick();
    assert.deepEqual(f.copies, [full]);
    assert.equal(f.requests.length, 1);
    assert.match(f.notice.textContent, /copied/);
    f.context.setAssistantConsoleWorkspace(other);
    assert.equal(f.notice.hidden, true);
  });

  test(`${action} offers selectable text when clipboard access fails and clears it on a switch`, async () => {
    const f = fixture(action);
    const full = "SELECT '<script>&';".padEnd(65537, "x");
    f.proposal.details.sql = full;
    f.context.navigator.clipboard.writeText = async () => { throw new Error("denied"); };
    const done = f.start();
    f.finish();
    await done;
    await f.notice.children[0].onclick();
    const fallback = f.notice.children[0];
    assert.match(f.notice.textContent, /manually/);
    assert.equal(fallback.tag, "textarea");
    assert.equal(fallback.readOnly, true);
    assert.equal(fallback.selected, true);
    assert.equal(fallback.value, full);
    f.context.setAssistantConsoleWorkspace(other);
    assert.equal(f.notice.children.length, 0);
    assert.equal(f.context.location.href, href(workspace));
  });

  test(`${action} cannot copy a prior workspace's oversized draft from a stale control`, async () => {
    const f = fixture(action);
    f.proposal.details.sql = sql.padEnd(65537, "x");
    const done = f.start();
    f.finish();
    await done;
    const copy = f.notice.children[0];
    f.context.setAssistantConsoleWorkspace(other);
    await copy.onclick();
    assert.deepEqual(f.copies, []);
    assert.equal(f.notice.children.length, 0);
  });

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
