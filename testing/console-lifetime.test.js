import assert from "node:assert/strict";
import { test } from "node:test";
import { setImmediate as settle } from "node:timers/promises";

import { ApiError } from "#common/http.js";
import { createSqlConsole } from "../src/schemii/schemii/web/assets/sql-console.js";
import { api } from "../src/schemii/schemii/web/assets/api.js";
import { Control, install, library } from "./console-fixture.js";

function consoleUI(t, api, options = {}) {
  const timers = new Set();
  install(t, "setTimeout", callback => { timers.add(callback); return callback; });
  install(t, "clearTimeout", timer => timers.delete(timer));
  const ui = library(t, {
    getConsoleSettings: async () => ({ revision: 1 }),
    createConsoleExecution: async () => ({ status: "reserved", id: "run" }),
    ...api,
  }, { resultTabs: new Control(), ...options });
  t.after(() => ui.editor.destroy());
  function poll() {
    const [next] = timers;
    assert.ok(next, "expected a scheduled poll");
    timers.delete(next);
    return next();
  }
  return { ...ui, timers, poll };
}

test("a cached page resumes status once without resubmission and Stop during FETCH retains the late-release message", async t => {
  const calls = [];
  let rejectPage;
  const ui = consoleUI(t, {
    createConsoleExecution: async () => { calls.push("submit"); return { id: "run", status: "reserved" }; },
    getConsoleExecution: async () => {
      calls.push("poll");
      return { id: "run", status: "succeeded", results: [{ id: "result", command: "SELECT 2" }] };
    },
    getConsoleResultPage: () => new Promise((_, reject) => { rejectPage = reject; }),
    cancelConsoleExecution: async (workspace, id) => { calls.push(["stop", workspace, id]); return { status: "cancelled" }; },
    closeConsoleResult: async (...args) => { calls.push(["release", ...args]); },
  });
  await ui.editor.run();
  ui.events.dispatchEvent(Object.assign(new Event("pagehide"), { persisted: true }));
  assert.equal(ui.timers.size, 0);
  ui.events.dispatchEvent(new Event("pageshow"));
  const polling = ui.poll();
  await settle();
  assert.equal(ui.cancelButton.hidden, false);
  await ui.editor.cancel();
  rejectPage({ code: "console_result_gone" });
  await polling;
  assert.ok(ui.results.find(node => node.textContent.includes("Stop released the results")));
  ui.editor.destroy();
  assert.deepEqual(calls, ["submit", "poll", ["stop", "work", "run"], ["release", "work", "run", "result"]]);
});

test("a stale submission retires its own reservation and result, leaving a remounted console active", async t => {
  let finish;
  const calls = [];
  const ui = consoleUI(t, {
    createConsoleExecution: () => new Promise(resolve => { finish = resolve; }),
    cancelConsoleExecution: async (...args) => {
      calls.push(args);
      return { results: [{ id: "cursor" }] };
    },
    closeConsoleResult: async (...args) => { calls.push(args); },
  });
  const submission = ui.editor.run();
  await settle();
  ui.editor.destroy();
  const replacement = createSqlConsole(ui);
  t.after(() => replacement.destroy());
  replacement.syncWorkspace(ui.workspace);
  replacement.setDraft("SELECT 9");
  finish({ id: "old", status: "running" });
  await submission;
  await settle();
  assert.deepEqual(calls, [["work", "old"], ["work", "old", "cursor"]]);
  assert.equal(ui.timers.size, 0);
  assert.equal(ui.draft.value, "SELECT 9");
  const writes = [];
  ui.api.createConsoleExecution = async (_, body) => {
    writes.push(body.statements);
    return { id: "next", status: "running" };
  };
  ui.runButton.emit("click");
  await settle();
  assert.deepEqual(writes, [["SELECT 9"]]);
  assert.equal(ui.timers.size, 1);
  replacement.destroy();
  assert.equal(ui.timers.size, 0);
});

test("a delayed page from a retired workspace cannot render or trigger another fetch", async t => {
  let reply, request;
  const released = [];
  const ui = consoleUI(t, {
    getConsoleExecution: async () => ({ id: "run", status: "succeeded", results: [
      { id: "first", command: "SELECT 1" }, { id: "second", command: "SELECT 2" },
    ] }),
    getConsoleResultPage: (_, __, id, { signal }) => new Promise(resolve => {
      assert.equal(id, "first");
      request = signal;
      reply = resolve;
    }),
    closeConsoleResult: async (...args) => released.push(args),
  });
  await ui.editor.run();
  const polling = ui.poll();
  await settle();
  ui.workspace.id = "next";
  ui.editor.syncWorkspace(ui.workspace);
  assert.equal(request.aborted, true);
  reply({ rows: [], columns: [], nextCursor: null });
  await polling;
  assert.ok(ui.results.find(node => node.textContent.includes("Ready for a query")));
  assert.deepEqual(released, [["work", "run", "first"], ["work", "run", "second"]]);
});

test("uncertain restore checks the original session, commits only once and retires its review on switch", async t => {
  const key = "schemii.sql.raw-session-id.work";
  const session = { id: "raw_" + "b".repeat(32), status: "open", transactionStatus: "intrans", revision: 7 };
  const data = new Map([[key, session.id]]);
  install(t, "sessionStorage", { getItem: key => data.get(key), setItem: (key, value) => data.set(key, value), removeItem: key => data.delete(key) });
  let retry = false, approve, closed;
  const writes = [], errors = [];
  const ui = consoleUI(t, {
    getRawSession: async () => { if (!retry) throw new Error("offline"); return session; },
    runRawSql: async (...args) => { writes.push(args); return { id: "commit", sessionId: session.id, status: "running" }; },
    closeRawSession: () => new Promise(resolve => { closed = resolve; }),
  }, {
    confirm: review => { approve = review.callback; }, onError: error => errors.push(error.message),
    writeModeToggleButton: new Control(), transactionStatus: new Control(), commitButton: new Control(), rollbackButton: new Control(),
  });
  await settle();
  assert.deepEqual(errors, ["offline"]);
  assert.equal(ui.runButton["aria-label"], "Check session");
  retry = true;
  await ui.editor.run();
  assert.deepEqual(writes, []);
  ui.commitButton.emit("click");
  await approve();
  ui.workspace.id = "next";
  ui.editor.syncWorkspace(ui.workspace);
  await approve();
  data.set(key, "replacement");
  closed();
  await settle();
  assert.equal(typeof writes[0].pop().stop, "function");
  assert.deepEqual(writes, [["work", session.id, "COMMIT", "manual", 7]]);
  assert.equal(data.get(key), "replacement");
});

for (const action of ["commit", "rollback"]) test(`${action} needs a fresh review after another tab changes the transaction`, async t => {
  const id = "raw_" + "c".repeat(32), sent = [], errors = [];
  let revision = 3, approve, settings;
  install(t, "sessionStorage", { getItem: key => key.includes("raw-session-id") ? id : null, setItem() {}, removeItem() {} });
  install(t, "fetch", async (url, { body, headers }) => {
    const request = JSON.parse(body);
    if (url.endsWith("/query-controls")) {
      assert.equal(request.path, `/api/v1/schemii/workspaces/work/console/sessions/${id}/executions`);
      return Response.json({ id: "ctl_" + "e".repeat(32) });
    }
    assert.equal(headers["Query-Control"], "ctl_" + "e".repeat(32));
    sent.push(request);
    if (request.expectedRevision !== revision) {
      return Response.json({ error: { code: "console_session_changed", message: "Transaction changed after review." } }, { status: 409 });
    }
    return Response.json({ id: "finish", sessionId: id, status: "running" });
  });
  const ui = consoleUI(t, {
    getConsoleSettings: () => new Promise(resolve => { settings = resolve; }),
    getRawSession: async () => ({ id, status: "open", transactionStatus: "intrans", revision }),
    runRawSql: api.runRawSql, closeRawSession: async () => {},
  }, {
    confirm: review => { approve = review.callback; }, onError: error => errors.push(error.code),
    writeModeToggleButton: new Control(), transactionStatus: new Control(), commitButton: new Control(), rollbackButton: new Control(),
  });
  await settle();
  const finish = ui[action + "Button"];
  finish.emit("click");
  const first = approve();
  revision = 5;
  settings({ revision: 1 });
  await first;
  assert.deepEqual(errors, ["console_session_changed"]);
  assert.equal(ui.runButton["aria-label"], "Check session");
  assert.ok(ui.results.find(node => node.textContent === "Transaction changed after review."));
  await approve();
  await ui.editor.run();
  assert.equal(sent.length, 1);
  finish.emit("click");
  const next = approve();
  settings({ revision: 1 });
  await next;
  assert.deepEqual(sent, [3, 5].map(expectedRevision => ({ sql: action.toUpperCase(), commitMode: "manual", expectedRevision })));
});

test("a lost write acknowledgement requires a status check before another execution", async t => {
  let writes = 0, reads = 0;
  const session = { id: "session", status: "open", transactionStatus: "idle" };
  const ui = consoleUI(t, {
    createRawSession: async () => session,
    runRawSql: async () => { writes++; throw new Error("offline"); },
    getRawSession: async () => { reads++; return session; },
    closeRawSession: async () => {},
  }, {
    onError: error => assert.equal(error.message, "offline"),
    writeModeToggleButton: new Control(), transactionStatus: new Control(), commitButton: new Control(), rollbackButton: new Control(),
  });
  ui.writeModeToggleButton.emit("click");
  await ui.editor.run();
  assert.equal(ui.runButton["aria-label"], "Check session");
  assert.ok(ui.results.find(node => node.textContent.includes("Verify the outcome before retrying")));
  await ui.editor.run();
  assert.deepEqual([writes, reads], [1, 1]);
});

test("managed export stays disabled while paging and reopens for the same receipt", async t => {
  let complete;
  const downloads = [];
  const page = { columns: [{ name: "title" }], rows: [], nextCursor: "next" };
  const ui = consoleUI(t, {
    getConsoleExecution: async () => ({ id: "run", status: "succeeded", results: [{ id: "x", command: "SELECT" }] }),
    getConsoleResultPage: (_, __, id, { cursor }) => cursor ? new Promise(done => { complete = done; }) : page,
    closeConsoleResult: async () => {},
    consoleResultExportUrl: (...args) => { downloads.push(args); return "/export"; },
  });
  await ui.editor.run();
  await ui.poll();
  const download = ui.results.find(node => node.dataset.uiIcon === "download");
  assert.equal(download.disabled, false);
  Object.assign(ui.results, { clientHeight: 100, scrollHeight: 100 });
  ui.results.emit("scroll");
  assert.equal(download.disabled, true);
  download.emit("click");
  assert.deepEqual(downloads, []);
  complete({ ...page, nextCursor: null });
  await settle();
  assert.equal(download.disabled, false);
  const create = document.createElement;
  const id = "ctl_" + "b".repeat(32), sent = [];
  install(t, "fetch", async (url, options) => {
    sent.push(options.method);
    return Response.json(url.endsWith(id) ? { state: "confirmed" } : { id });
  });
  document.createElement = tag => Object.assign(create(tag), { submit() { void ui.editor.cancel(); } });
  download.emit("click");
  await settle();
  assert.deepEqual(downloads, [["work", "run", "x"]]);
  assert.deepEqual(sent, ["POST", "DELETE"]);
  assert.equal(ui.notices.at(-1), "Stop confirmed.");
});

test("teardown dismisses an open library review and disables its stale confirmation", async t => {
  const ui = consoleUI(t, { deleteConsoleSavedQuery: assert.fail });
  ui.queryDrawerToggle.emit("click");
  await settle();
  ui.remove().emit("click");
  const modal = ui.modal();
  const approve = modal.find(node => node.textContent === "Delete query");
  assert.equal(modal.open, true);
  ui.editor.destroy();
  assert.equal(modal.open, false);
  await approve.onclick();
  assert.equal(ui.savedQueries.children.length, 0);
});

for (const lost of [false, true]) test(`saved raw session is ${lost ? "unreachable" : "expired"}`, async t => {
  const key = "schemii.sql.raw-session-id.work";
  const consoleKey = "schemii.sql.console-id.work", original = "con_" + "2".repeat(32);
  const data = new Map([[key, "raw_" + "1".repeat(32)], [consoleKey, original]]);
  install(t, "sessionStorage", { getItem: k => data.get(k), setItem: (k, v) => data.set(k, v), removeItem: k => data.delete(k) });
  let review;
  const calls = [];
  const ui = consoleUI(t, {
    createRawSession: async (_, { consoleId }) => {
      calls.push(consoleId);
      throw new ApiError("unavailable", { status: 503, code: "owner_unavailable" });
    },
    getRawSession: async () => {
      calls.push("status");
      throw new ApiError("unavailable", lost ? { status: 503, code: "owner_unavailable" } : { status: 410 });
    },
    closeRawSession: async () => calls.push("disconnect"), runRawSql: async () => calls.push("sql"),
  }, {
    confirm: decision => { review = decision; }, onError: failure => assert.equal(failure.code, "owner_unavailable"),
    writeModeToggleButton: new Control(), transactionStatus: new Control(), commitButton: new Control(), rollbackButton: new Control(),
  });
  await settle();
  assert.equal(data.has(key), lost);
  if (lost) {
    assert.equal(ui.runButton["aria-label"], "Check session");
    ui.writeModeToggleButton.emit("click");
    await settle();
    assert.match(review.message, /may still be open/);
    assert.ok(data.has(key));
    assert.equal(data.get(consoleKey), original);
    await review.callback();
    await review.callback();
  }
  assert.equal(data.has(key), false);
  assert.equal(ui.writeModeToggleButton["aria-pressed"], "false");
  assert.deepEqual(calls.splice(0), lost ? ["status", "status"] : ["status"]);
  const next = data.get(consoleKey);
  assert.match(next, /^con_[0-9a-f]{32}$/);
  assert.equal(next !== original, lost);
  for (const reload of [false, true]) {
    if (reload) {
      ui.editor.syncWorkspace(null);
      ui.editor.syncWorkspace(ui.workspace);
      await settle();
    }
    ui.writeModeToggleButton.emit("click");
    await ui.editor.run();
    assert.deepEqual(calls.splice(0), [next]);
  }
});
