import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import { runInNewContext } from "node:vm";

const source = readFileSync(new URL("../../src/schemii/schemii/web/assets/ai-assistant.js", import.meta.url), "utf8");
const section = (first, last) => source.slice(source.indexOf(first), source.indexOf(last));
const approvalHelpers = section("function updateSend(", "function updateStatus(");

function page(statuses, status = "waiting_approval", approvalInFlight = statuses.includes("executing")) {
  return {
    status, approvalInFlight, turnId: "one", events: [], nextSequence: 1, messages: [],
    proposals: statuses.map((status, i) => ({ id: String(i), turnId: "one", status, actionType: "data_read",
      revision: 1, digest: String(i).repeat(64), details: { queries: [{ label: "Query", sql: "select " + i }] } })),
    operations: statuses.map((status, i) => ({ proposalId: String(i), status: status === "executing" ? "running" : status }))
      .filter(operation => operation.status !== "pending"),
  };
}

async function timedOutApproval(first, batch = false) {
  let timer = null, fired, next = first, click, confirm;
  const writes = [], reads = [];
  const proposals = page(batch ? ["pending", "pending"] : ["pending"]).proposals;
  const context = {
    chat: { id: "chat", status: "waiting_approval", revision: 1 }, activityRun: { turnId: "one", stages: new Map() },
    timelineProposals: proposals, timelineTurnId: "one", timelineOperations: [],
    activitySequence: 0, streamingResponse: null, loadFailed: false, pollTimer: null, elapsedTimer: null,
    document: { hidden: false }, elements: { panel: { classList: { contains: () => true } },
      messages: { querySelectorAll: () => [] }, body: { addEventListener(_, fn) { click = fn; } },
      proposalConfirm: { addEventListener(_, fn) { confirm = fn; } } },
    pendingProposal: null, pendingProposalBatch: batch ? { chatId: "chat", turnId: "one",
      items: proposals.map(item => ({ proposalId: item.id, proposalDigest: item.digest,
        expectedProposalRevision: item.revision, expectedChatRevision: 1, confirmed: true })) } : null,
    proposalReviewOpenedAt: 0, closeProposalReview() {}, AbortController, clearInterval() {},
    clearTimeout(id) { clearTimeout(id); timer = null; },
    setTimeout(fn, delay) {
      assert.equal(timer, null);
      fired = new Promise(resolve => {
        timer = setTimeout(() => { fn(); setImmediate(resolve); }, delay);
      });
      return timer;
    },
    setNotice() {}, setAssistantStatus() {}, updateContextControls() {}, updateStatus() {},
    resetConversation() { context.chat = null; }, showRefreshFailure() {},
    refreshChangedDesign() {}, renderStream() {}, nearBottom: () => false, placeActivity() {}, renderActivity() {},
    finishActivity(state) { context.activityRun.state = state; },
    renderTimeline(messages, proposals, operations, turnId) {
      Object.assign(context, { timelineMessages: messages, timelineProposals: proposals,
        timelineOperations: operations, timelineTurnId: turnId });
    },
    async requestJson(path, options) {
      if (options.method === "POST") {
        writes.push(path);
        if (path.endsWith("/cancel")) return {};
        throw new Error("Timeout");
      }
      assert.match(path, /\/activity\?/);
      reads.push(path);
      if (next instanceof Error) throw next;
      return next;
    },
  };
  runInNewContext(approvalHelpers + section("function applyActivityPage(", "function showRefreshFailure(")
    + section("async function refreshAfterDecision(", "function showError(")
    + section("elements.proposalConfirm?.addEventListener(", "elements.deleteConfirm?.addEventListener(")
    + section("const decisionSelector =", "document.addEventListener(\"visibilitychange\""), context);
  if (batch) await confirm();
  else await context.handleProposalAction({ hasAttribute: name => name === "data-apply",
    closest: () => ({ dataset: { proposalId: "0" } }) });
  return {
    context, writes, reads,
    async tick(response) {
      assert.ok(timer, "the controller must schedule its own next read");
      next = response;
      await fired;
    },
    async stop(response) {
      next = response;
      await click({ target: { closest: selector => selector === "[data-cancel-turn]" ? { dataset: { cancelTurn: "one" } } : null } });
    },
    async hideAndResume(response) {
      assert.ok(timer, "the in-flight batch must keep polling before suspension");
      context.document.hidden = true;
      context.pauseProgress();
      assert.equal(timer, null);
      next = response;
      context.document.hidden = false;
      context.resumeProgress();
      await new Promise(resolve => setImmediate(resolve));
      assert.doesNotMatch(reads.at(-1), /executingProposalId/);
    },
    settled() {
      assert.equal(timer, null);
      assert.deepEqual(writes.map(path => path.split("/").at(-1)),
        context.activityRun.state === "cancelled" ? ["executions", "cancel"] : ["executions"]);
    },
  };
}

test("timed-out decisions reconcile through the controller's own timers", { concurrency: true }, async t => {
  await Promise.all([
    t.test("single action settles before automatic resume", async () => {
      const run = await timedOutApproval(page(["executing"]));
      await run.tick({ turnId: "one", status: "waiting_approval", approvalInFlight: true, events: [], nextSequence: 1 });
      assert.match(run.reads.at(-1), /view=snapshot.*executingProposalId=0/);
      await run.tick(page(["succeeded"], "waiting_approval", true));
      assert.equal(run.context.approvalState(), "executing");
      await run.tick(page(["succeeded"], "working"));
      assert.match(run.reads.at(-1), /view=snapshot/);
      await run.tick({ ...page(["succeeded"], "idle"), messages: [{ role: "assistant", text: "Done" }] });
      assert.equal(run.context.timelineMessages[0].text, "Done");
      run.settled();
    }),
    t.test("batch crosses the gap between operations and a hidden page", async () => {
      const run = await timedOutApproval(page(["executing", "pending"]), true);
      await run.tick(page(["succeeded", "pending"], "waiting_approval", true));
      assert.equal(run.context.approvalState(), "executing");
      await run.hideAndResume(page(["succeeded", "pending"], "waiting_approval", true));
      await run.tick(page(["succeeded", "executing"]));
      await run.tick({ ...page(["succeeded", "succeeded"], "idle"), messages: [{ role: "assistant", text: "Done" }] });
      assert.equal(run.context.timelineMessages[0].text, "Done");
      assert.match(run.writes[0], /proposal-batch/);
      run.settled();
    }),
    t.test("Stop waits for the cancelled receipt without restarting the turn", async () => {
      const run = await timedOutApproval(page(["executing"]));
      await run.stop({ ...page(["executing"], "idle"), turnStatus: "cancelled" });
      assert.equal(run.context.activityRun.state, "cancelled");
      await run.tick({ ...page(["failed"], "idle"), turnStatus: "cancelled" });
      assert.equal(run.context.timelineOperations[0].status, "failed");
      assert.equal(run.writes.length, 2);
      run.settled();
    }),
    t.test("partial results restore pending controls only after the request ends", async () => {
      const run = await timedOutApproval(page(["pending", "pending"], "waiting_approval", true), true);
      await run.tick(page(["failed", "pending"]));
      assert.equal(run.context.approvalState(), "pending");
      run.settled();
    }),
    t.test("a transient read backs off and a denied read terminates recovery", async () => {
      const run = await timedOutApproval(page(["executing"]));
      await run.tick(new Error("Offline"));
      await run.tick(Object.assign(new Error("No longer authorized"), { status: 403 }));
      assert.equal(run.context.chat, null);
      run.settled();
    }),
    t.test("unrelated receipts cannot hold a new turn open", async () => {
      const done = page(["dismissed"]);
      done.proposals.push({ turnId: "old", status: "executing" });
      const run = await timedOutApproval(done);
      assert.equal(run.context.approvalState(), "resolved");
      run.settled();
    }),
  ]);
});

test("capacity guidance lasts only while the turn is waiting to resume", () => {
  const activityRun = { turnId: "one", stages: new Map() };
  const context = {
    activityRun, chat: { status: "waiting_approval" }, timelineProposals: [],
    renderActivity() {}, placeActivity() {}, finishActivity(state) { activityRun.state = state; },
  };
  runInNewContext(approvalHelpers
    + section("function applyActivityEvent(", "function finishActivity(")
    + section("function applyActivityPage(", "let progressPollFailures"), context);
  const notice = { kind: "error", payload: { turnId: "one", code: "ai_capacity_reached", message: "Use Continue" } };
  for (const status of ["working", "idle"]) {
    context.chat.status = "waiting_approval";
    activityRun.stages.set("approval", { label: "Waiting for action approval" });
    context.applyActivityPage({ turnId: "one", status: "waiting_approval", events: [notice] }, false);
    assert.equal(activityRun.stages.has("approval"), false);
    assert.equal(activityRun.stages.get("capacity").label, "Use Continue");
    context.chat.status = status;
    context.applyActivityPage({ turnId: "one", status, events: [] }, false);
    assert.equal(activityRun.stages.has("capacity"), false);
    assert.equal(activityRun.error, undefined);
  }
});

test("a saved rename reconnects active progress without repeating the PATCH", async () => {
  let submit, reconnect, writes = 0, reads = 0;
  const chat = { id: "one", revision: 1, title: "Old", status: "working" };
  const input = { setAttribute() {}, focus() {}, select() {}, reportValidity: assert.fail };
  const form = { append() {}, addEventListener(_, fn) { submit = fn; } };
  const context = {
    chat, chats: [chat], elements: {}, progressPollFailures: 0, progressVisible: () => true,
    document: { createElement: tag => tag === "form" ? form : input },
    createIconButton: () => ({ addEventListener() {} }), renderHistory() {}, setNotice() {},
    setAssistantStatus(_, label) { assert.equal(label, "Reconnecting"); },
    setTimeout(fn) { reconnect = fn; },
    async requestJson(_, options) {
      assert.equal(options.method, "PATCH");
      writes++;
      return { ...chat, title: options.body.title, revision: 2 };
    },
    async refresh() { if (++reads === 1) throw new Error("Offline"); },
  };
  runInNewContext(approvalHelpers + section("function scheduleProgressPoll(", "async function readProgress(")
    + section("function beginHistoryRename(", "function requestConversationDelete("), context);
  context.beginHistoryRename({ replaceChildren() {} }, chat);
  input.value = "New";
  await submit({ preventDefault() {} });
  assert.equal(context.chat.title, "New");
  reconnect();
  assert.deepEqual([writes, reads], [1, 2]);
});
