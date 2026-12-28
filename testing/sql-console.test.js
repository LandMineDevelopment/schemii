import assert from "node:assert/strict";
import { test } from "node:test";
import { setImmediate as settle } from "node:timers/promises";

import { ApiError } from "#common/http.js";
import { createSqlConsole } from "../src/schemii/schemii/web/assets/sql-console.js";
import { createResultPreferences } from "../src/schemii/schemii/web/assets/console-preferences.js";
import { consoleProgress } from "../src/schemii/schemii/web/assets/console-editor.js";
import { copyDirection } from "../src/schemii/schemii/web/assets/sql-statements.js";
import { openConsoleTransactions } from "../src/schemii/schemii/web/assets/console-transactions.js";
import { openConsoleCopy } from "../src/schemii/schemii/web/assets/console-copy.js";

// Exercise the actual click, input, submit and stream handlers without an app instance.
class Control extends EventTarget {
  children = [];
  style = {};
  dataset = {};
  classList = { add() {}, toggle() {} };
  value = "";
  textContent = "";
  append(...nodes) { this.children.push(...nodes); }
  replaceChildren(...nodes) { this.children = nodes; }
  prepend(...nodes) { this.children.unshift(...nodes); }
  before(node) { this.previous = node; }
  closest() { return null; }
  contains(node) { return !!this.find(child => child === node); }
  querySelectorAll() { return []; }
  remove() { this.isConnected = false; }
  focus() { document.activeElement = this; }
  select() {}
  setSelectionRange() {}
  showModal() { this.open = true; }
  close() { this.open = false; this.emit("close"); }
  reportValidity() { return true; }
  setAttribute(key, value) { this[key] = value; }
  removeAttribute(key) { delete this[key]; }
  emit(name) { this.dispatchEvent(new Event(name, { cancelable: true })); }
  find(predicate) {
    if (predicate(this)) return this;
    for (const child of this.children) {
      const match = child?.find?.(predicate);
      if (match) return match;
    }
  }
}

function install(t, name, value) {
  const original = Object.getOwnPropertyDescriptor(globalThis, name);
  Object.defineProperty(globalThis, name, { configurable: true, value });
  t.after(() => original ? Object.defineProperty(globalThis, name, original) : delete globalThis[name]);
}

function controls(t) {
  const body = new Control();
  install(t, "Node", Control);
  install(t, "document", {
    body, createElement: tag => Object.assign(new Control(), { tag, content: { firstElementChild: new Control() } }),
    createTextNode: text => Object.assign(new Control(), { textContent: text }),
    createDocumentFragment: () => new Control(),
  });
  install(t, "requestAnimationFrame", callback => callback());
  return body;
}

function library(t, api, optionsOverride = {}) {
  const body = controls(t);
  const bulk = new Control();
  document.getElementById = id => id === "bulk-jobs-tool" ? bulk : null;
  install(t, "addEventListener", () => {});
  const workspace = { id: "work", database: "example", namespace: "main", connectionId: "db" };
  const saved = { id: "copy", name: "Draft only", sql: "SELECT 1", revision: 7 };
  const filter = new Control(), nameError = new Control(), notices = [];
  const options = {
    api: { listConsoleSavedQueries: async () => [saved], listConsoleHistory: async () => [], ...api },
    getWorkspace: () => workspace, showToast: message => notices.push(message), onError: assert.fail,
    draft: new Control(), runButton: new Control(), cancelButton: new Control(),
    editorStatus: new Control(), results: new Control(), queryTabs: new Control(),
    queryDrawer: new Control(), queryDrawerClose: new Control(), queryDrawerToggle: new Control(),
    savedQueries: new Control(), queryHistory: new Control(), saveQueryButton: new Control(),
    saveDialog: new Control(), saveForm: new Control(), saveName: new Control(), ...optionsOverride,
  };
  options.queryDrawer.querySelector = () => filter;
  options.saveForm.querySelector = () => nameError;
  const editor = createSqlConsole(options);
  editor.syncWorkspace(workspace);
  editor.setDraft(saved.sql);
  const remove = () => options.savedQueries.find(node => node.dataset.uiIcon === "delete");
  return { ...options, bulk, nameError, notices, workspace, editor, remove, modal: () => body.children.at(-1) };
}

test("saved query review names the copy, allows cancellation and keeps the trigger behind the modal until deletion", async t => {
  const calls = [];
  let finish;
  const pending = new Promise(resolve => { finish = resolve; });
  const ui = library(t, { deleteConsoleSavedQuery: (...args) => { calls.push(args); return pending; } });
  ui.queryDrawerToggle.emit("click");
  await settle();
  const trigger = ui.remove();
  trigger.emit("click");
  assert.ok(ui.modal().find(node => node.textContent.includes("Draft only")));
  ui.modal().find(node => node.textContent === "Cancel").onclick();
  await settle();
  assert.deepEqual(calls, []);
  trigger.emit("click");
  const confirm = ui.modal().find(node => node.textContent === "Delete query");
  const deleting = confirm.onclick();
  await confirm.onclick();
  assert.equal(ui.remove(), trigger);
  assert.equal(confirm.disabled, true);
  assert.deepEqual(calls, [["work", "copy", 7]]);
  finish();
  await deleting;
  await settle();
  assert.equal(ui.remove(), undefined);
  assert.equal(document.activeElement, ui.queryDrawerClose);
  assert.equal(ui.draft.value, "SELECT 1");
  assert.equal(ui.notices.length, 1);
});

test("a changed workspace invalidates deletion and conflicts refresh the library on close", async t => {
  let attempts = 0;
  const ui = library(t, { deleteConsoleSavedQuery() {
    attempts++;
    throw new ApiError("Changed elsewhere", { status: 409 });
  } });
  ui.queryDrawerToggle.emit("click");
  await settle();
  const review = async () => {
    ui.remove().emit("click");
    await ui.modal().find(node => node.textContent === "Delete query").onclick();
    assert.ok(ui.modal().find(node => node.role === "alert").textContent);
    ui.modal().find(node => node.textContent === "Close").onclick();
    await settle();
  };
  ui.api.listConsoleSavedQueries = async () => [{ id: "new", name: "Updated", sql: "SELECT 2", revision: 1 }];
  await review();
  assert.match(ui.remove()["aria-label"], /Updated/);
  ui.workspace.id = "different";
  await review();
  assert.equal(attempts, 1);
  assert.deepEqual(ui.notices, []);
});

test("empty and blank names stay focused with inline feedback and no write until corrected", async t => {
  const calls = [];
  const ui = library(t, { createConsoleSavedQuery: (id, data) => { calls.push(data); return data; } });
  ui.saveQueryButton.emit("click");
  for (const value of ["", "   "]) {
    ui.saveName.value = value;
    ui.saveName.emit("input");
    ui.saveForm.emit("submit");
    assert.equal(document.activeElement, ui.saveName);
    assert.equal(ui.saveName["aria-invalid"], "true");
    assert.match(ui.nameError.textContent, /name/);
    assert.equal(ui.saveDialog.open, true);
  }
  ui.saveName.value = " Good name ";
  ui.saveName.emit("input");
  assert.equal(ui.nameError.textContent, "");
  assert.equal(ui.saveName["aria-invalid"], undefined);
  ui.saveForm.emit("submit");
  await settle();
  assert.deepEqual(calls, [{ name: "Good name", sql: "SELECT 1" }]);
});

test("late preference reads preserve edits and cannot replace a newer limit or revision", async t => {
  controls(t);
  const reads = [], writes = [];
  const preferences = createResultPreferences({
    getConsoleSettings: () => new Promise((resolve, reject) => reads.push({ resolve, reject })),
    updateConsoleSettings: async body => {
      writes.push(body);
      throw new ApiError("Conflict", { code: "console_settings_changed" });
    },
  });
  const toggle = open => { preferences.open = open; preferences.emit("toggle"); };
  const form = preferences.find(node => node.tag === "form");
  const input = form.find(node => node.tag === "input");
  const save = form.find(node => node.tag === "button");
  toggle(true);
  toggle(false);
  toggle(true);
  input.value = "25";
  input.emit("input");
  form.emit("submit");
  assert.deepEqual(writes, []);
  reads[1].resolve({ rowPageSize: 100, maximumRowPageSize: 100, revision: 9 });
  await settle();
  reads[0].resolve({ rowPageSize: 5, maximumRowPageSize: 10, revision: 8 });
  await settle();
  assert.equal(input.value, "25");
  assert.equal(Number(input.max), 100);
  form.emit("submit");
  await settle();
  assert.deepEqual(writes, [{ expectedRevision: 9, rowPageSize: 25 }]);
  reads[2].reject(new Error("Server unavailable"));
  await settle();
  assert.equal(save.disabled, true);
  assert.match(form.find(node => node.role === "status").textContent, /Server unavailable/);
  toggle(false);
  toggle(true);
  reads[3].resolve({ rowPageSize: 36, maximumRowPageSize: 80, revision: 10 });
  await settle();
  assert.equal(Number(input.value), 36);
  assert.equal(save.disabled, false);
});

function copyDialog(t, fetcher) {
  const body = controls(t), events = [], errors = [];
  install(t, "fetch", fetcher);
  install(t, "showSaveFilePicker", async () => ({
    createWritable: () => new WritableStream({
      write(chunk) { events.push(new TextDecoder().decode(chunk)); },
      abort() { events.push("aborted"); }, close() { events.push("saved"); },
    }),
  }));
  openConsoleCopy({ workspaceId: "work", sessionId: "session", sql: "COPY demo TO STDOUT", onError: error => errors.push(error) });
  return {
    events, errors, download: body.find(node => node.textContent.startsWith("Download")),
    stop: body.find(node => node.textContent === "Stop"),
    status: body.find(node => node.role === "status"), error: body.find(node => node.role === "alert"),
  };
}

const session = { id: "session", status: "open", transactionStatus: "idle" };
const headers = { "X-Schemii-Copy-Ticket": "transfer" };

test("Stop after a partial write interrupts before cancel returns, keeps failures visible and permits recovery", async t => {
  let signal, resolveCancel;
  const calls = [];
  const ui = copyDialog(t, async (url, options) => {
    calls.push(url.split("/").at(-1));
    if (url.endsWith("/copy/download")) {
      signal = options.signal;
      assert.equal(options.headers["X-Schemii-Copy-Receipt"], "required");
      return new Response(new ReadableStream({ start(controller) {
        controller.enqueue(new TextEncoder().encode("partial"));
      } }), { headers });
    }
    if (url.endsWith("/cancel")) return new Promise(resolve => { resolveCancel = resolve; });
    return Response.json(session);
  });
  for (const succeeded of [true, false]) {
    const transfer = ui.download.onclick();
    await settle();
    assert.equal(document.activeElement, ui.stop);
    const stopping = ui.stop.onclick();
    assert.equal(signal.aborted, true);
    await settle();
    assert.deepEqual(ui.events.splice(0), ["partial", "aborted"]);
    assert.equal(ui.download.disabled, true);
    assert.deepEqual(calls.splice(0), ["download", "cancel"]);
    resolveCancel(succeeded ? Response.json(session) : Response.json({ error: { message: "Cancel failed" } }, { status: 503 }));
    await Promise.all([transfer, stopping]);
    assert.deepEqual(calls.splice(0), ["session"]);
    assert.equal(ui.download.disabled, false);
    assert.match(ui.status.textContent, /interrupted/);
    assert.equal(document.activeElement.textContent, "Close");
    assert.deepEqual(ui.errors.map(error => error.message), succeeded ? [] : ["Cancel failed"]);
    if (!succeeded) assert.match(ui.error.textContent, /Cancel failed/);
  }
});

test("only matching success permits file close, including when the server ends a cancelled stream cleanly", async t => {
  let receipt;
  const ui = copyDialog(t, async url => {
    if (url.endsWith("/copy/download")) return new Response("rows", { headers });
    if (url.endsWith("/copy/downloads/transfer/status")) return Response.json(receipt);
    return Response.json(session);
  });
  for (receipt of [{ id: "transfer", status: "failed" }, { id: "other", status: "succeeded" }]) {
    await ui.download.onclick();
    assert.deepEqual(ui.events.splice(0), ["rows", "aborted"]);
  }
  assert.equal(ui.errors.length, 2);
  receipt = { id: "transfer", status: "succeeded" };
  await ui.download.onclick();
  assert.deepEqual(ui.events, ["rows", "saved"]);
  assert.match(ui.status.textContent, /completed/);
});

test("a missing ticket or unexpected transport failure aborts the file and surfaces the real problem", async t => {
  let response;
  const ui = copyDialog(t, async url => url.endsWith("/copy/download") ? response : Response.json(session));
  response = new Response("unverified");
  await ui.download.onclick();
  assert.match(ui.errors[0].message, /Could not verify/);
  const fault = new TypeError("network error");
  response = new Response(new ReadableStream({ start(controller) { controller.error(fault); } }), { headers });
  await ui.download.onclick();
  assert.deepEqual(ui.events, ["aborted", "aborted"]);
  assert.equal(ui.errors[1], fault);
  assert.equal(ui.error.textContent, fault.message);
});

test("COPY direction ignores comments, quoted names, values and nested SELECTs", () => {
  assert.equal(copyDirection('/* TO STDOUT */ COPY "TO STDOUT" (id) FROM /* help */ stdin WITH CSV'), "upload");
  assert.equal(copyDirection("copy (select 'FROM STDIN', $$to stdout$$ from x) to stdout with csv; -- trailing comment"), "download");
  assert.equal(copyDirection("COPY demo FROM '/tmp/data'"), null);
  assert.equal(copyDirection("COPY a FROM STDIN; COPY b TO STDOUT"), null);
  assert.equal(copyDirection("SELECT 'COPY demo FROM STDIN'"), null);
});

test("transactions require a fresh eligible list, recover automatically and retain dialog focus", async t => {
  const body = controls(t);
  const counts = [];
  let answer, poll;
  const schedule = globalThis.setTimeout;
  install(t, "setTimeout", (callback, delay, ...args) => {
    if (delay !== 1500) return schedule(callback, delay, ...args);
    poll = callback;
  });
  install(t, "fetch", async () => new Promise(resolve => { answer = resolve; }));
  const completion = openConsoleTransactions({ workspaceId: "work", onCount: count => counts.push(count) });
  const lookup = label => body.find(node => node.textContent === label);
  const commit = lookup("Commit all"), rollback = lookup("Roll back all"), refresh = lookup("Refresh");
  assert.ok(commit.disabled && rollback.disabled);
  commit.onclick();
  assert.equal(body.children.length, 1);
  answer(Response.json({ error: { message: "Unavailable" } }, { status: 503 }));
  await settle();
  assert.match(body.find(node => node.role === "alert").textContent, /reconnect/);
  assert.ok(commit.disabled && rollback.disabled);
  rollback.onclick();
  assert.equal(body.children.length, 1);
  async function respond(sessions) {
    const loaded = poll();
    answer(Response.json({ sessions }));
    await loaded;
  }
  const pending = { ...session, transactionStatus: "intrans", revision: 1 };
  await respond([pending]);
  assert.equal(body.find(node => node.role === "alert").textContent, "");
  assert.ok(!commit.disabled && !rollback.disabled);
  commit.focus();
  await respond([{ ...pending, transactionStatus: "inerror" }]);
  assert.ok(commit.disabled && !rollback.disabled);
  assert.equal(document.activeElement, refresh);
  await respond([]);
  assert.ok(commit.disabled && rollback.disabled);
  assert.deepEqual(counts, [null, 1, 1, 0]);
  lookup("Close").onclick();
  await completion;
});

function writeConsole(t, api, confirm = null) {
  const ui = library(t, {
    getConsoleSettings: async () => ({ revision: 1 }), createRawSession: async () => session,
    explainConsoleQuery: assert.fail, ...api,
  }, {
    confirm, writeModeToggleButton: new Control(), transactionStatus: new Control(), commitButton: new Control(),
    rollbackButton: new Control(), resultTabs: new Control(), runAllButton: new Control(),
  });
  assert.equal(ui.bulk.disabled, true);
  ui.writeModeToggleButton.emit("click");
  return { ...ui, copy: ui.draft.previous.find(node => node.dataset.uiIcon === "copy-file") };
}

test("Write opens existing bulk job management without starting a batch", async t => {
  const requests = [];
  const ui = writeConsole(t);
  install(t, "fetch", async (url, options) => {
    requests.push([options.method, url]);
    return Response.json({ jobs: [] });
  });
  assert.equal(ui.bulk.disabled, false);
  ui.bulk.onclick();
  const dialog = ui.modal();
  t.after(() => dialog.close());
  await settle();
  assert.equal(dialog["aria-label"], "Bulk jobs");
  assert.equal(dialog.find(node => node.tag === "textarea").value, "SELECT 1");
  assert.deepEqual(requests, [["GET", "/api/v1/schemii/workspaces/work/console/bulk-jobs"]]);
});

test("COPY upload preserves its receipt, returns focus and updates the badge through rollback and switch", async t => {
  let current = session, review;
  const ui = writeConsole(t, {
    listRawSessions: async () => ({ sessions: [current] }),
    closeRawSession: async () => { current = session; },
  }, value => { review = value; });
  install(t, "fetch", async url => {
    if (url.endsWith("uploads")) return Response.json({ id: "upload" });
    if (url.endsWith("uploads/upload")) {
      current = { ...session, transactionStatus: "intrans" };
      return Response.json({ command: "COPY 2", transactionStatus: "intrans", status: "succeeded" });
    }
    return Response.json(current);
  });
  ui.editor.setDraft("COPY demo FROM STDIN");
  const closed = ui.copy.onclick();
  await settle();
  const dialog = ui.modal();
  const file = dialog.find(node => node.type === "file");
  const upload = dialog.find(node => node.textContent.startsWith("Upload"));
  assert.ok(dialog.find(node => node.textContent.startsWith("Download")).hidden);
  await upload.onclick();
  assert.equal(document.activeElement, file);
  file.files = [new Blob(["a\nb\n"])];
  file.emit("change");
  assert.equal(dialog.find(node => node.role === "alert").textContent, "");
  await upload.onclick();
  assert.equal(document.activeElement.textContent, "Close");
  dialog.close();
  await closed;
  await settle();
  const badge = ui.draft.previous.find(node => node.className === "sql-transaction-count");
  assert.equal(badge.textContent, "1");
  assert.equal(document.activeElement, ui.copy);
  assert.ok(ui.results.find(node => node.textContent === "COPY 2"));
  ui.writeModeToggleButton.emit("click");
  await review.callback();
  await settle();
  assert.equal(badge.hidden, true);
});

test("an unresolved COPY state exposes a session check that never executes the draft", async t => {
  let checks = 0;
  const ui = writeConsole(t, { getRawSession: async () => { checks++; return session; }, runRawSql: assert.fail });
  install(t, "fetch", async url => {
    if (url.endsWith("download")) return new Response("data", { headers });
    if (url.endsWith("status")) return Response.json({ status: "succeeded", id: "transfer" });
    return Response.json({ ...session, status: "running" });
  });
  install(t, "showSaveFilePicker", async () => ({ createWritable: () => new WritableStream() }));
  ui.editor.setDraft("COPY demo TO STDOUT");
  const closed = ui.copy.onclick();
  await settle();
  const dialog = ui.modal();
  assert.ok(dialog.find(node => node.textContent.startsWith("Upload")).hidden);
  await dialog.find(node => node.textContent.startsWith("Download")).onclick();
  dialog.close();
  await closed;
  assert.equal(ui.runButton["aria-label"], "Check session");
  assert.equal(ui.runAllButton.hidden, true);
  assert.equal(document.activeElement, ui.draft);
  await ui.editor.run();
  assert.equal(checks, 1);
  assert.equal(ui.runButton["aria-label"], "Run current statement");
});

test("Clear and Close review the actual unsaved draft and never discard an edit made after review", async t => {
  const ui = library(t);
  const choose = async text => {
    await ui.modal().find(node => node.textContent === text).onclick();
    await settle();
  };
  const cancelled = ui.editor.clearDraft();
  await choose("Cancel");
  assert.equal(await cancelled, false);
  assert.equal(ui.draft.value, "SELECT 1");
  const stale = ui.editor.clearDraft();
  ui.editor.setDraft("SELECT 2");
  await choose("Clear query");
  await choose("Close");
  assert.equal(await stale, false);
  assert.equal(ui.draft.value, "SELECT 2");
  ui.editor.addQuery();
  ui.editor.setDraft("SELECT 3");
  const close = ui.queryTabs.find(node => node["aria-label"] === "Close Query 2");
  close.emit("click");
  await choose("Cancel");
  assert.equal(ui.draft.value, "SELECT 3");
  close.emit("click");
  await choose("Close query");
  assert.equal(ui.draft.value, "SELECT 2");
  const cleared = ui.editor.clearDraft();
  await choose("Clear query");
  assert.equal(await cleared, true);
  assert.equal(ui.draft.value, "");
});

test("Run hands keyboard focus to Stop and back unless the user leaves, and the failure leads with recovery", async t => {
  const cause = "All sessions are in use. Wait and try again.";
  let poll;
  install(t, "setTimeout", callback => { poll = callback; });
  const ui = library(t, {
    getConsoleSettings: async () => ({ revision: 1 }),
    createConsoleExecution: async () => ({ id: "run", status: "reserved" }),
    getConsoleExecution: async () => ({ status: "failed", errorStatementIndex: 0, errorMessage: cause }),
  });
  for (const move of [false, true]) {
    ui.runButton.focus();
    ui.runButton.emit("click");
    assert.equal(ui.runButton["aria-disabled"], "true");
    await settle();
    assert.equal(document.activeElement, ui.cancelButton);
    if (move) ui.draft.focus();
    await poll();
    assert.equal(document.activeElement, move ? ui.draft : ui.runButton);
    assert.equal(ui.results.find(node => node.tag === "strong").textContent, cause);
  }
});

test("activity counts use the correct unit and distinguish exporting from fetching", () => {
  const running = { sessionId: "write", completedStatements: 1 };
  assert.deepEqual(consoleProgress({ transactionStatus: "intrans" }, running), ["1 statement completed", null]);
  assert.deepEqual(consoleProgress({ completedStatementIndexes: [] }, running), ["0 statements completed", null]);
  assert.deepEqual(consoleProgress({ completedStatements: 1, fetchedRows: 1 }), ["1 statement completed", "1 row fetched"]);
  assert.deepEqual(consoleProgress({ completedStatementIndexes: [0], fetchedRows: 1, phase: "exporting" }), ["1 statement completed", "1 row exported"]);
  assert.deepEqual(consoleProgress({ completedStatements: 2, fetchedRows: 0 }), ["2 statements completed", "0 rows fetched"]);
});
