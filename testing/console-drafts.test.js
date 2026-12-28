import assert from "node:assert/strict";
import { test } from "node:test";
import { setImmediate as settle } from "node:timers/promises";

import { createSqlConsole } from "../src/schemii/schemii/web/assets/sql-console.js";
import { takeLinkedSqlDraft } from "../src/schemii/schemii/web/assets/workspace-navigation.js";
import { Control, install, library } from "./console-fixture.js";

function switchWorkspace(ui, id) {
  ui.workspace.id = id;
  ui.editor.syncWorkspace(ui.workspace);
}

test("drafts survive a quota failure and a concurrent inspector never seeds browser tabs or write controls", async t => {
  const data = new Map();
  let full = false;
  install(t, "sessionStorage", {
    getItem: key => data.get(key) ?? null,
    setItem(key, value) {
      if (full) throw new Error("Quota exceeded");
      data.set(key, value);
    },
    removeItem: key => data.delete(key),
  });
  const ui = library(t, { explainConsoleQuery: assert.fail });
  const draft = new Control();
  const inspector = createSqlConsole({
    api: ui.api, getWorkspace: ui.getWorkspace, onError: assert.fail, showToast: assert.fail,
    draft, results: new Control(), editorStatus: new Control(), runButton: new Control(), cancelButton: new Control(),
  });
  inspector.syncWorkspace(ui.workspace);
  inspector.reset("SELECT 2");
  assert.deepEqual(draft.previous.children.map(button => button["aria-label"]), ["Explain", "Run & Analyze"]);
  assert.equal(ui.draft.value, "SELECT 1");
  full = true;
  ui.draft.value = "SELECT 3";
  ui.draft.emit("input");
  switchWorkspace(ui, "next");
  assert.match(ui.notices[0], /storage is full/);
  full = false;
  switchWorkspace(ui, "work");
  await settle();
  assert.equal(ui.draft.value, "SELECT 3");
  assert.equal(draft.value, "SELECT 2");
  assert.deepEqual([...data.keys()], ["schemii.sql.queries.work"]);
  const [query] = JSON.parse(data.get("schemii.sql.queries.work")).queries;
  assert.deepEqual(query, { id: query.id, name: "Query 1", sql: ui.draft.value });
});

test("linked SQL is consumed once across startup and repeat navigation without removing other URL state", async t => {
  const id = "ws_" + "a".repeat(32);
  const browser = {
    location: { href: "/?workspace=" + id + "&layer=sql#sql=SELECT+42&keep=ok" },
    history: { state: {}, replaceState(state, _, href) {
      assert.equal(state, this.state);
      browser.location.href = href;
    } },
  };
  const ui = library(t, {}, { initialDraft: takeLinkedSqlDraft(browser) });
  switchWorkspace(ui, id);
  ui.editor.receiveLinkedDraft(takeLinkedSqlDraft(browser));
  await settle();
  assert.equal(browser.location.href, "/?workspace=" + id + "&layer=sql#keep=ok");
  assert.equal(ui.queryTabs.children.length, 1);
  assert.equal(ui.draft.value, "SELECT 42");
});

test("an older library response cannot overwrite a newer starter or current drawer", async t => {
  const calls = [];
  const ui = library(t, {
    listConsoleSavedQueries: (id, { signal }) => new Promise(resolve => calls.push({ signal, resolve })),
  });
  switchWorkspace(ui, "new");
  ui.queryDrawerToggle.emit("click");
  assert.deepEqual(calls.map(call => call.signal.aborted), [true, true, false]);
  for (const [index, call] of [...calls.entries()].reverse()) {
    call.resolve([{ name: "Starter " + index, sql: "SELECT " + index, starter: true }]);
    await settle();
  }
  assert.equal(ui.draft.value, "SELECT 2");
  assert.match(ui.remove()["aria-label"], /Starter 2/);
});

test("save completion cannot dismiss a newer workspace review or publish a stale confirmation", async t => {
  let finish;
  const ui = library(t, { createConsoleSavedQuery: () => new Promise(resolve => { finish = resolve; }) });
  ui.saveQueryButton.emit("click");
  ui.saveForm.emit("submit");
  switchWorkspace(ui, "new");
  ui.editor.setDraft("SELECT 9");
  ui.saveQueryButton.emit("click");
  ui.saveName.value = "New name";
  finish({ id: "old", name: "Old", sql: "SELECT 1" });
  await settle();
  assert.equal(ui.saveDialog.open, true);
  assert.equal(ui.saveName.value, "New name");
  assert.equal(ui.queryDrawer.hidden, true);
  assert.ok(!ui.notices.includes("Query saved in Schemii metadata."));
});
