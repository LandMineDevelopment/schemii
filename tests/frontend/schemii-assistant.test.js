import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import { runInNewContext } from "node:vm";

const source = readFileSync(new URL("../../src/schemii/schemii/web/assets/ai-assistant.js", import.meta.url), "utf8");
const section = (first, last) => source.slice(source.indexOf(first), source.indexOf(last));
const approvalHelpers = section("function updateSend(", "function updateStatus(");

test("timed-out approvals only read while the current turn has executing actions", async () => {
  let timer, writes = 0, next, lastRead, denied = false;
  const page = (statuses, status = "waiting_approval") => ({
    status, turnId: "one", events: [], nextSequence: 1, messages: [], operations: [],
    proposals: statuses.map((status, i) => ({ id: String(i), turnId: "one", status, actionType: "data_read" })),
  });
  const context = {
    chat: { id: "chat", status: "waiting_approval", revision: 1 }, activityRun: { turnId: "one", stages: new Map() },
    timelineProposals: page(["pending"]).proposals, timelineTurnId: "one", timelineOperations: [],
    activitySequence: 0, streamingResponse: null, loadFailed: false, pollTimer: null, elapsedTimer: null,
    document: { hidden: false }, elements: { panel: { classList: { contains: () => true } },
      messages: { querySelectorAll: () => [] } },
    AbortController, clearInterval() {}, clearTimeout() { timer = null; },
    setTimeout(fn) { assert.equal(timer, null); timer = fn; return 1; },
    setNotice() {}, setAssistantStatus() {}, updateContextControls() {}, updateStatus() {},
    resetConversation() { denied = true; }, showRefreshFailure() {},
    refreshChangedDesign() {}, renderStream() {}, nearBottom: () => false, placeActivity() {}, renderActivity() {},
    finishActivity(state) { context.activityRun.state = state; },
    renderTimeline(_, proposals, operations, turnId) {
      Object.assign(context, { timelineProposals: proposals, timelineOperations: operations, timelineTurnId: turnId });
    },
    async requestJson(path, options) {
      if (options.method === "POST") { writes++; throw new Error("Timeout"); }
      assert.match(path, /\/activity\?/);
      lastRead = path;
      if (next instanceof Error) throw next;
      return next;
    },
  };
  runInNewContext(approvalHelpers + section("function applyActivityPage(", "function showRefreshFailure(")
    + section("async function refreshAfterDecision(", "function showError(")
    + section("const decisionSelector =", "elements.body?.addEventListener(\"click\", async"), context);
  const tick = async response => {
    next = response;
    assert.equal(typeof timer, "function");
    timer();
    await new Promise(resolve => setImmediate(resolve));
  };
  next = page(["executing"]);
  await context.handleProposalAction({ hasAttribute: name => name === "data-apply",
    closest: () => ({ dataset: { proposalId: "0" } }) });
  assert.equal(typeof timer, "function");
  assert.equal(context.approvalState(), "executing");
  await tick({ turnId: "one", status: "waiting_approval", events: [], nextSequence: 1 });
  assert.match(lastRead, /view=snapshot.*executingProposalId=0/);
  assert.equal(typeof timer, "function");
  context.document.hidden = true;
  context.pauseProgress();
  assert.equal(timer, null);
  context.document.hidden = false;
  next = page(["executing", "pending"]);
  context.resumeProgress();
  await new Promise(resolve => setImmediate(resolve));
  assert.doesNotMatch(lastRead, /executingProposalId/);
  await tick(new Error("Offline"));
  await tick(page(["succeeded", "executing"]));
  await tick(page(["succeeded", "pending"]));
  assert.equal(timer, null);
  assert.equal(context.approvalState(), "pending");
  next = page(["succeeded", "executing"]);
  await context.refresh();
  await tick(page(["succeeded", "failed"]));
  assert.equal(context.approvalState(), "resolved");
  assert.equal(timer, null);
  next = page(["executing"]);
  await context.refresh();
  await tick(page(["succeeded"], "working"));
  await tick(page(["succeeded"], "idle"));
  assert.equal(timer, null);
  next = page(["dismissed"]);
  next.proposals.push({ turnId: "old", status: "executing" });
  await context.refresh();
  assert.equal(context.approvalState(), "resolved");
  assert.equal(timer, null);
  next = page(["executing"]);
  await context.refresh();
  await tick(Object.assign(new Error("No longer authorized"), { status: 403 }));
  assert.equal(denied, true);
  assert.equal(timer, null);
  assert.equal(writes, 1);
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
