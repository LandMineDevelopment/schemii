import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import { runInNewContext } from "node:vm";

const source = readFileSync(new URL("../../src/schemii/schemii/web/assets/ai-assistant.js", import.meta.url), "utf8");
const section = (first, last) => source.slice(source.indexOf(first), source.indexOf(last));

test("capacity guidance lasts only while the turn is waiting to resume", () => {
  const activityRun = { turnId: "one", stages: new Map() };
  const context = {
    activityRun, chat: { status: "waiting_approval" }, timelineProposals: [],
    renderActivity() {}, placeActivity() {}, finishActivity(state) { activityRun.state = state; },
  };
  runInNewContext(section("function waitingToContinue(", "function updateStatus(")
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
  runInNewContext(section("function scheduleProgressPoll(", "async function readProgress(")
    + section("function beginHistoryRename(", "function requestConversationDelete("), context);
  context.beginHistoryRename({ replaceChildren() {} }, chat);
  input.value = "New";
  await submit({ preventDefault() {} });
  assert.equal(context.chat.title, "New");
  reconnect();
  assert.deepEqual([writes, reads], [1, 2]);
});
