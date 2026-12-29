import assert from "node:assert/strict";
import { test } from "node:test";
import { setImmediate as settle } from "node:timers/promises";
import { createColumnTypeAnalysis } from "../src/schemii/schemii/web/assets/column-type-analysis.js";

const matching = { designRevision: 7, baseline: { kind: "postgresql", fingerprint: "saved" } };
const warning = { sourceType: "text", requiresConversion: true, reason: "Review this cast" };

// Deliberately allow an aborted request to settle after its replacement.
function inspector() {
  const history = [], analyses = [], statuses = [];
  let timer;
  function record(calls, signal, input) {
    return new Promise((resolve, reject) => calls.push({ signal, input, resolve, reject }));
  }
  const queue = createColumnTypeAnalysis({
    workspaceId: "w", design: { revision: 7, fingerprint: "saved" }, isActive: () => true,
    loadHistory: (_, { signal }) => record(history, signal),
    analyze: (_, input, { signal }) => record(analyses, signal, input),
    onStatus: status => statuses.push(status),
    setTimer(callback) { assert.equal(timer, undefined); timer = callback; return callback; },
    clearTimer() { timer = undefined; },
  });
  return {
    queue, history, analyses, statuses,
    get status() { return statuses.at(-1); },
    get scheduled() { return Boolean(timer); },
    start() { const run = timer; timer = undefined; run(); },
    add(columnId, targetType, originalType) {
      const states = [];
      const row = queue.add({ columnId, targetType, originalType, isActive: () => true, onChange: state => states.push(state) });
      return { ...row, get state() { return states.at(-1); } };
    },
  };
}

test("matching baseline skips saved and equivalent types, including edits made during lookup", async () => {
  const view = inspector();
  const a = view.add("id", "uuid");
  const b = view.add("cost", "numeric(9,0)");
  view.start();
  assert.equal(view.status.baseline, true);
  a.select("UUID");
  b.select("decimal(9)");
  view.history[0].resolve(matching);
  await settle();
  assert.equal(view.history.length, 1);
  assert.equal(view.analyses.length, 0);
  assert.equal(view.status.remaining, 0);
  b.select("numeric(9,2)");
  view.start();
  assert.equal(view.analyses.length, 1);
  assert.deepEqual(view.analyses[0].input, { columnId: "cost", targetType: "numeric(9,2)" });
  b.select("decimal(9, 2)");
  assert.equal(view.analyses[0].signal.aborted, false);
  b.select("decimal(9)");
  assert.equal(view.analyses[0].signal.aborted, true);
  view.analyses[0].resolve(warning);
  await settle();
  assert.equal(b.state.status, "ready");
  assert.equal(view.status.remaining, 0);
  assert.equal(view.scheduled, false);
  assert.equal(view.history.length, 1);
});

for (const [kind, history] of [
  ["edited", { ...matching, baseline: { kind: "postgresql", fingerprint: "older" } }],
  ["unknown", { designRevision: 7, baseline: null }],
]) {
  test(`${kind} baseline runs one lookup then one serial check per saved row`, async () => {
    const view = inspector();
    const first = view.add("a", "integer");
    const second = view.add("b", "text");
    view.start();
    assert.equal(view.analyses.length, 0);
    view.history[0].resolve(history);
    await settle();
    assert.equal(view.status.baseline, false);
    assert.equal(view.status.remaining, 2);
    assert.equal(view.analyses.length, 1);
    view.analyses[0].resolve(warning);
    await settle();
    assert.equal(view.status.remaining, 1);
    assert.equal(first.state.analysis, warning);
    assert.equal(view.analyses.length, 2);
    view.analyses[1].resolve({ sourceType: null });
    await settle();
    second.select("bigint");
    first.select("text");
    assert.equal(view.status.remaining, 0);
    assert.equal(first.state.status, "ready");
    assert.equal(view.history.length, 1);
    assert.equal(view.analyses.length, 2);
    assert.equal(view.scheduled, false);
  });
}

test("Stop cancels debounce and history, Retry checks only the latest draft against the saved type", async () => {
  const view = inspector();
  const cost = view.add("cost", "bigint", "integer");
  view.queue.stop();
  assert.equal(view.scheduled, false);
  assert.equal(view.history.length, 0);
  view.queue.retry();
  view.start();
  view.queue.stop();
  assert.equal(view.history[0].signal.aborted, true);
  assert.equal(view.status.stopped, true);
  cost.select("text");
  assert.equal(view.scheduled, false);
  view.queue.retry();
  view.start();
  view.history[0].reject({ status: 403 });
  view.history[1].resolve(matching);
  await settle();
  assert.equal(view.status.error, null);
  assert.equal(view.analyses.length, 1);
  assert.equal(view.analyses[0].input.targetType, "text");
  cost.select("uuid");
  assert.equal(view.analyses[0].signal.aborted, true);
  view.start();
  view.analyses[0].resolve(warning);
  view.analyses[1].resolve({ sourceType: "integer" });
  await settle();
  assert.equal(cost.state.status, "ready");
  assert.equal(view.analyses[1].input.targetType, "uuid");
  assert.equal(view.status.remaining, 0);
});

test("Stop leaves real warnings intact and Retry skips completed and removed rows", async () => {
  const view = inspector();
  const a = view.add("a", "uuid");
  const b = view.add("b", "integer");
  const c = view.add("c", "text");
  view.start();
  view.history[0].resolve({ ...matching, designRevision: 8 });
  await settle();
  view.analyses[0].resolve(warning);
  await settle();
  view.queue.stop();
  assert.equal(view.analyses[1].signal.aborted, true);
  assert.equal(view.status.remaining, 2);
  assert.equal(a.state.status, "conversion-required");
  assert.equal(b.state.status, "stopped");
  c.dispose();
  b.select("bigint");
  assert.equal(view.scheduled, false);
  assert.equal(view.status.remaining, 1);
  view.queue.retry();
  view.start();
  view.analyses[1].reject(new Error("late"));
  await settle();
  assert.equal(b.state.status, "pending");
  assert.deepEqual(view.analyses[2].input, { columnId: "b", targetType: "bigint" });
  view.analyses[2].reject({ code: "request_timeout" });
  await settle();
  assert.equal(view.status.error.code, "request_timeout");
  assert.equal(view.scheduled, false);
  b.dispose();
  assert.equal(view.status.remaining, 0);
  assert.equal(view.status.error, null);
  assert.equal(a.state.analysis, warning);
  assert.equal(view.history.length, 1);
  assert.equal(view.analyses.length, 3);
});

test("deleting the last analyzed row cancels work and clears progress, including after permission denial", async () => {
  const view = inspector();
  const row = view.add("a", "text");
  view.start();
  view.history[0].reject({ status: 403, code: "permission_denied" });
  await settle();
  assert.equal(view.status.error.status, 403);
  assert.equal(view.scheduled, false);
  view.queue.retry();
  view.start();
  view.history[1].resolve({});
  await settle();
  row.dispose();
  assert.equal(view.analyses[0].signal.aborted, true);
  assert.equal(view.status.remaining, 0);
  const count = view.statuses.length;
  view.analyses[0].resolve(warning);
  await settle();
  assert.equal(view.statuses.length, count);
  assert.equal(view.scheduled, false);
});

test("reverting a stopped edit clears feedback without silently resuming on the next edit", async () => {
  const view = inspector();
  const row = view.add("a", "uuid");
  view.start();
  view.history[0].resolve(matching);
  await settle();
  row.select("text");
  view.queue.stop();
  row.select("uuid");
  assert.equal(view.status.remaining, 0);
  assert.equal(view.status.stopped, false);
  row.select("integer");
  assert.equal(view.status.stopped, true);
  assert.equal(view.scheduled, false);
  view.queue.retry();
  view.start();
  assert.equal(view.analyses[0].input.targetType, "integer");
  view.queue.dispose();
  assert.equal(view.analyses[0].signal.aborted, true);
});

test("closing the inspector suppresses late history", async () => {
  const view = inspector();
  view.add("a", "integer");
  view.start();
  view.queue.dispose();
  const count = view.statuses.length;
  assert.equal(view.history[0].signal.aborted, true);
  view.history[0].resolve({});
  await settle();
  assert.equal(view.statuses.length, count);
  assert.equal(view.analyses.length, 0);
});
