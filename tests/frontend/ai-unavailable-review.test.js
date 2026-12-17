import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import { runInNewContext } from "node:vm";

const source = readFileSync(new URL("../../src/schemii/schemii/web/assets/ai-assistant.js", import.meta.url), "utf8");
const section = (first, last) => source.slice(source.indexOf(first), source.indexOf(last));
const controller = section("function updateSend(", "function updateStatus(")
  + section("function turnKey(", "function placeActivity(")
  + section("function escapeHtml(", "function defaultModel(")
  + section("function sameActions(", "function showRefreshFailure(")
  + section("elements.proposalConfirm?.addEventListener(", "elements.deleteConfirm?.addEventListener(")
  + section("const decisionSelector =", "elements.body?.addEventListener(\"click\"");

class Element {
  children = [];
  dataset = {};
  classList = { toggle() {} };
  append(...children) { this.children.push(...children); }
  replaceChildren(...children) { this.children = children; }
  querySelectorAll() { return []; }
  get content() { return (this.innerHTML || this.textContent || "") + this.children.map(child => child.content).join(""); }
}

const proposal = (id, actionType, details) => ({ id, actionType, details, summary: "Proposed " + id,
  status: "pending", capability: "raw_sql_read", turnId: "turn", revision: 2, digest: id.repeat(64) });
const read = proposal("a", "data_read", { queries: [{ label: "Query", sql: "select 1" }] });
const list = { ...proposal("b", "app_action", { operation: "list_workspaces", args: {} }), capability: "app_actions" };
const withheld = item => ({ ...item, details: {}, summary: "Details no longer available" });

// Drive the real rendering, decision handlers and snapshot reconciliation. Only
// the dialog, clock, network and unrelated transcript widgets are stand-ins.
function fixture(proposals, operations = [], refreshChangedDesign = () => {}) {
  let confirm, arm, now = 1000, page;
  const writes = [];
  const elements = {
    messages: new Element(), proposalDialog: {}, proposalReview: new Element(),
    proposalConfirm: Object.assign(new Element(), { addEventListener(_, fn) { confirm = fn; } }),
  };
  const context = {
    chat: { id: "chat", status: "waiting_approval", revision: 3 }, settings: null,
    timelineMessages: [], timelineOperations: [], timelineProposals: [], timelineTurnId: null, turns: new Map(),
    pendingProposal: null, pendingProposalBatch: null, proposalReviewOpenedAt: 0, proposalArmTimer: null,
    activityRun: { turnId: "turn" }, activitySequence: 1, streamingResponse: null, loadFailed: false,
    progressPollFailures: 0, progressRead: null, interruptedRefresh: false, AbortController,
    elements, document: { createElement: () => new Element() }, Date: { now: () => now },
    setTimeout(fn, delay) { assert.equal(delay, 350); arm = fn; return 1; }, clearTimeout() { arm = null; },
    openDialog(dialog) { dialog.open = true; }, closeDialog(dialog) { dialog.open = false; },
    placeTurnActivity: nodes => nodes, placeActivity() {}, setAssistantStatus() {}, setNotice() {},
    progressVisible: () => true, stopProgress() {}, nearBottom: () => false, renderStream() {},
    updateContextControls() {}, applyActivityPage() {}, refreshChangedDesign, refreshAfterDecision() {},
    readProgress: () => page,
    async requestJson(path, options) { writes.push({ path, ...options }); return { status: "completed" }; },
  };
  runInNewContext(controller, context);
  context.renderTimeline([], proposals, operations, "turn");
  return {
    elements, writes, confirm,
    async click(attribute, id) {
      const button = { dataset: { reviewBatch: "turn" }, hasAttribute: name => name === attribute,
        closest: () => ({ dataset: { proposalId: id } }), focus() { this.focused = !this.disabled; } };
      await context.handleProposalAction(button);
      return button;
    },
    tick() { now += 350; arm?.(); arm = null; },
    refresh(items, full = false) {
      page = { status: "waiting_approval", turnId: "turn", nextSequence: 1, events: [],
        messages: full ? [] : undefined, proposals: items, operations };
      return context.refresh();
    },
  };
}

test("withheld reads remain dismissible, without blank SQL or an execution shortcut", async () => {
  const f = fixture([withheld(read)]);
  assert.match(f.elements.messages.content, /Details no longer available/);
  assert.match(f.elements.messages.content, /data-dismiss/);
  assert.doesNotMatch(f.elements.messages.content, /data-apply|Read queries/);
  await f.click("data-apply", read.id);
  await f.click("data-dismiss", read.id);
  assert.deepEqual(f.writes, [{ method: "DELETE", path: "/api/v1/schemii/ai/chats/chat/proposals/a" }]);
});

test("a pending design refresh cannot leave the old approval shortcuts live", async () => {
  let release;
  const refreshDesign = new Promise(resolve => { release = resolve; });
  const f = fixture([read, list], [], () => refreshDesign);
  const refresh = f.refresh([withheld(read), withheld(list)], true);
  await Promise.resolve();
  await f.click("data-apply", read.id);
  await f.click("data-apply", list.id);
  release();
  await refresh;
  assert.deepEqual(f.writes, []);
  assert.ok(!f.elements.proposalDialog.open);
  assert.doesNotMatch(f.elements.messages.content, /data-apply|Review pending batch/);
});

test("incomplete query and design batches are dismissible without authorizing a subset", async () => {
  const f = fixture([
    proposal("a", "data_read", { queries: [{ sql: "select 1" }, {}] }),
    proposal("b", "design_change", { type: "batch", actions: [{ type: "add_column" }, {}] }),
    proposal("c", "sql_write", { statements: [] }),
    proposal("d", "app_action", { args: {} }),
  ]);
  assert.doesNotMatch(f.elements.messages.content, /data-apply|Review pending batch/);
  assert.equal(f.elements.messages.content.match(/data-dismiss/g).length, 4);
  await f.click("data-apply", "a");
  assert.deepEqual(f.writes, []);
});

test("a structured read discloses its specification before direct approval", async () => {
  const query = { relation_ref: "rel_0123456789abcdef", columns: ["<column>"], limit: 20 };
  const f = fixture([proposal("a", "data_read", { structuredQueries: [query] })]);
  assert.match(f.elements.messages.content, /rel_0123456789abcdef/);
  assert.match(f.elements.messages.content, /&lt;column&gt;/);
  await f.click("data-apply", read.id);
  assert.deepEqual(f.writes.map(write => write.body.proposalDigest), [read.digest]);
});

test("a mixed turn cannot be approved as a smaller batch, and still shows history and disclosed reads", async () => {
  const draft = { id: "op", kind: "console_script", status: "succeeded", proposalId: "old" };
  const f = fixture([read, withheld(list), proposal("c", "data_read", { sql: "select 2" })], [draft]);
  assert.match(f.elements.messages.content, /data-open-console/);
  assert.match(f.elements.messages.content, /select 2/);
  assert.equal(f.elements.messages.content.match(/data-dismiss/g).length, 3);
  assert.equal(f.elements.messages.content.match(/data-apply/g).length, 2);
  assert.doesNotMatch(f.elements.messages.content, /Review pending batch/);
  await f.click("data-review-batch");
  await f.click("data-apply", list.id);
  assert.ok(!f.elements.proposalDialog.open);
  await f.click("data-apply", read.id);
  assert.deepEqual(f.writes.map(write => write.body.proposalDigest), [read.digest]);
});

for (const batch of [false, true]) {
  test(`a same-revision snapshot withdraws an open ${batch ? "batch" : "single"} review until reviewed again`, async () => {
    const items = batch ? [read, list] : [list];
    const f = fixture(items);
    const { messages, proposalReview, proposalDialog, proposalConfirm } = f.elements;
    const review = () => f.click(batch ? "data-review-batch" : "data-apply", list.id);
    assert.ok((await review()).focused);
    assert.match(proposalReview.content, /list_workspaces/);
    assert.equal(proposalConfirm.disabled, true);
    await f.refresh(structuredClone(items), true);
    assert.equal(proposalDialog.open, true);
    if (batch) f.tick();
    await f.refresh(batch ? [read, withheld(list)] : [withheld(list)], batch);
    f.tick();
    assert.equal(proposalDialog.open, false);
    assert.equal(proposalReview.content, "");
    assert.equal(proposalConfirm.disabled, true);
    assert.match(messages.content, /Details no longer available/);
    assert.doesNotMatch(messages.content, /Review pending batch/);
    await f.confirm();
    await f.refresh(items);
    await f.confirm();
    assert.deepEqual(f.writes, []);
    await review();
    await f.confirm();
    assert.deepEqual(f.writes, []);
    f.tick();
    assert.equal(proposalConfirm.disabled, false);
    await f.confirm();
    assert.equal(f.writes.length, 1);
    const { path, body } = f.writes[0];
    assert.ok(path.endsWith(batch ? "/proposal-batch/executions" : "/proposals/b/executions"));
    const approved = batch ? Array.from(body.items) : [body];
    assert.deepEqual(approved.map(item => item.proposalDigest), items.map(item => item.digest));
    assert.ok(approved.every(item => item.confirmed && item.expectedProposalRevision === 2 && item.expectedChatRevision === 3));
  });
}
