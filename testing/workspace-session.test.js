import assert from "node:assert/strict";
import { test } from "node:test";
import { setImmediate as settle } from "node:timers/promises";
import { createWorkspaceSession } from "../src/schemii/schemii/web/assets/workspace-session.js";
import { createWorkspaceState, createWorkspaceStateCommitter } from "../src/schemii/schemii/web/assets/workspace-state.js";

const [a, b] = ["a", "b"].map(letter => ({ id: "ws_" + letter.repeat(32) }));
const url = ({ id }) => "https://workspace.invalid/?workspace=" + id;
const snapshot = (revision, workspaceId = a.id) => ({ design: { revision, workspaceId }, layout: {}, history: {} });

function workspace(t) {
  const page = new AbortController();
  t.after(() => page.abort());
  const state = createWorkspaceState();
  const browser = new EventTarget();
  const calls = [], moves = [], drafts = [];
  browser.location = new URL(url(a));
  browser.history = {
    replaceState(data, _, href) {
      this.state = data;
      if (href) browser.location = new URL(href, browser.location);
    },
    pushState(...args) { this.replaceState(...args); },
    go(offset) { moves.push(offset); },
  };
  function visit(target, index) {
    browser.location.href = target;
    browser.history.state = { schemiiNavigationIndex: index };
    browser.dispatchEvent(Object.assign(new Event("popstate"), { state: browser.history.state }));
    return settle();
  }
  const noop = () => {};
  const layer = value => { state.activeLayer = value; };
  const hooks = {
    browser, signal: page.signal, state,
    api: {
      session: noop, readiness: noop,
      getDesignSnapshot(id) { calls.push(id); return snapshot(calls.length, id); },
    },
    commitWorkspaceState: createWorkspaceStateCommitter({ state, projectDesign: () => ({ tables: [] }) }),
    display: { setLayerState: layer, activateLayer: layer, renderStatus: noop, updateHeader: noop, selectTable: noop },
    picker: { loadWorkspaces() { state.workspaces = [a, b]; state.workspacesLoaded = true; } },
    connections: { loadConnections: noop, renderConnections: noop },
    designEditors: { requestDiscardDrafts: () => true }, tableEditor: {}, working: {}, snapshots: {},
    sqlConsole: { receiveLinkedDraft: link => drafts.push(link.sql), hasOpenTransaction: () => false },
    layout: { reset: noop, restore: noop, flush: () => true, hasDraft: () => false },
    canvas: { clearSelection: noop, setInteractive: noop }, camera: { persist: noop, restore: noop },
    clearInspection: noop, showToast: noop, errorToast: assert.fail,
  };
  return { hooks, state, visit, calls, moves, drafts, page, session: createWorkspaceSession(hooks) };
}

test("a newer layer wins during startup and an older workspace cannot overwrite a return visit", async t => {
  const { hooks, state, session } = workspace(t);
  const pending = Promise.withResolvers();
  hooks.api.getDesignSnapshot = () => pending.promise;
  const startup = session.bootstrap();
  session.setLayer("views");
  pending.resolve(snapshot(1));
  await startup;
  assert.equal(state.activeLayer, "views");
  const slow = Promise.withResolvers();
  hooks.api.getDesignSnapshot = id => id === b.id ? slow.promise : snapshot(3);
  const opening = session.openWorkspace(b);
  await settle();
  assert.equal(state.activeWorkspace, b);
  await session.openWorkspace(a);
  slow.resolve(snapshot(2, b.id));
  assert.equal(await opening, false);
  assert.equal(state.activeWorkspace, a);
  assert.equal(state.design.revision, 3);
});

test("back waits for a layout save, compensates a rejected traversal and preserves a dirty table", async t => {
  const { session, hooks, visit, state, moves, calls } = workspace(t);
  await session.bootstrap();
  await session.openWorkspace(b);
  const saving = Promise.withResolvers();
  hooks.layout.flush = () => saving.promise;
  await visit(url(a), 0);
  assert.deepEqual(moves, []);
  saving.resolve(false);
  await settle();
  assert.deepEqual(moves, [1]);
  await visit(url(b), 1);
  hooks.tableEditor.hasDraft = true;
  hooks.layout.flush = () => true;
  await visit(url(a), 0);
  assert.deepEqual(moves, [1, 1]);
  assert.equal(state.activeWorkspace, b);
  assert.deepEqual(calls, [a.id, b.id]);
  await visit(url(b), 1);
  hooks.tableEditor.hasDraft = false;
  await visit(url(a), 0);
  assert.equal(state.activeWorkspace, a);
});

test("an unavailable target and its retry stay on the traversed URL", async t => {
  const { session, hooks, state, moves, visit } = workspace(t);
  await session.bootstrap();
  hooks.api.getDesignSnapshot = () => { throw new Error("offline"); };
  await visit(url(b), 1);
  assert.equal(state.activeWorkspace, b);
  assert.equal(state.catalogError.message, "offline");
  assert.deepEqual(moves, []);
  hooks.api.getDesignSnapshot = id => { assert.equal(id, b.id); return snapshot(2, id); };
  await session.refreshCatalog();
  assert.equal(state.catalogError, null);
  assert.equal(hooks.browser.location.href, url(b));
});

test("reload cannot replace an edited workspace with a different workspace's snapshot", async t => {
  const { session, hooks, state } = workspace(t);
  await session.bootstrap();
  hooks.tableEditor.hasDraft = true;
  hooks.api.getDesignSnapshot = () => snapshot(2, b.id);
  await session.refreshCatalog();
  assert.match(state.catalogError.message, /another workspace/);
  assert.equal(state.design.revision, 1);
  assert.equal(hooks.tableEditor.hasDraft, true);
});

test("assistant links are consumed once and teardown retires pending reads and history listeners", async t => {
  const { session, hooks, state, drafts, visit, page } = workspace(t);
  await session.bootstrap();
  const link = url(a) + "&layer=sql#keep=yes&sql=select+";
  await Promise.all([visit(link + "1", 1), visit(link + "2", 2)]);
  await visit(hooks.browser.location.href, 2);
  assert.equal(hooks.browser.location.hash, "#keep=yes");
  assert.deepEqual(drafts, ["select 1", "select 2"]);
  const slow = Promise.withResolvers();
  let request;
  hooks.api.getDesignSnapshot = (_, options) => { request = options.signal; return slow.promise; };
  const read = session.loadActiveDesign();
  page.abort();
  assert.equal(request.aborted, true);
  slow.resolve(snapshot(4));
  await read;
  await visit(link + "3", 3);
  assert.equal(state.design.revision, 1);
  assert.deepEqual(drafts, ["select 1", "select 2"]);
});
