import assert from "node:assert/strict";
import test from "node:test";
import { ApiError } from "#common/http.js";
import { createSqlConsole } from "../../src/schemii/schemii/web/assets/sql-console.js";
import { extractLinkedSqlDraft } from "../../src/schemii/schemii/web/assets/workspace-navigation.js";

// Exercise the Console, its actual event handlers, and the shared grid/scroll
// loader. Supply only the DOM surface, frame queue and server responses.
class TestNode extends EventTarget {
  constructor(tag, ownerDocument) {
    super();
    this.tag = tag;
    this.ownerDocument = ownerDocument;
    this.children = [];
    this.attributes = {};
    this.dataset = {};
    this.style = {};
    this.classList = { add() {}, toggle() {} };
    this.text = "";
    if (tag === "template") this.content = { firstElementChild: new TestNode("svg", ownerDocument) };
  }
  setAttribute(name, value) { this.attributes[name] = String(value); }
  removeAttribute(name) { delete this.attributes[name]; }
  before(node) {
    if (node.className === "sql-diagnostics") this.diagnostics = node;
    if (node.className === "query-plan-actions") this.actions = node;
  }
  showModal() { this.open = true; }
  close() { this.open = false; this.dispatchEvent(new Event("close")); }
  select() {}
  remove() {}
  focus() { this.ownerDocument.activeElement = this; }
  click() { if (!this.disabled) this.dispatchEvent(new Event("click")); }
  append(...nodes) {
    for (const node of nodes) this.children.push(...(node.tag === "fragment" ? node.children : [node]));
  }
  replaceChildren(...nodes) { this.text = ""; this.children = []; this.append(...nodes); }
  set textContent(text) { this.replaceChildren(); this.text = String(text); }
  get textContent() { return this.text + this.children.map(child => child.textContent).join(""); }
  querySelectorAll(selector) {
    const matches = node => selector.startsWith(".") ? node.className?.split(" ").includes(selector.slice(1))
      : selector.startsWith("[") ? Object.hasOwn(node.attributes, selector.slice(1, -1))
      : node.tag === selector;
    return this.children.flatMap(child => [...(matches(child) ? [child] : []), ...child.querySelectorAll(selector)]);
  }
  querySelector(selector) { return this.querySelectorAll(selector)[0] || null; }
}

const settle = () => new Promise(resolve => setImmediate(resolve));
const page = (value, nextCursor = null) => ({
  columns: [{ name: "id", dataType: "integer" }], rows: [[value]], nextCursor,
});

function fixture(t, ids = ["one"], {
  withQueries = false, withWrite = false, startEmpty = false, link = null, storage = new Map(),
  getRequestedWorkspaceId = () => link?.workspaceId ?? null,
} = {}) {
  const frames = [], polls = [], requests = [], submissions = [], errors = [], panes = [];
  const document = Object.assign(new EventTarget(), {
    createElement: tag => new TestNode(tag, document),
    createDocumentFragment: () => document.createElement("fragment"),
    createTextNode: text => Object.assign(document.createElement("text"), { textContent: text }),
  });
  const pageEvents = new EventTarget();
  const globals = {
    Node: TestNode, document, requestAnimationFrame: callback => frames.push(callback),
    addEventListener: pageEvents.addEventListener.bind(pageEvents),
  };
  const originalStorage = Object.getOwnPropertyDescriptor(globalThis, "sessionStorage");
  Object.defineProperty(globalThis, "sessionStorage", { configurable: true, value: {
    getItem: key => storage.get(key) ?? null,
    setItem: (key, value) => storage.set(key, value),
    removeItem: key => storage.delete(key),
  } });
  t.after(() => {
    if (originalStorage) Object.defineProperty(globalThis, "sessionStorage", originalStorage);
    else delete globalThis.sessionStorage;
  });
  for (const [name, value] of Object.entries(globals)) {
    const original = Object.getOwnPropertyDescriptor(globalThis, name);
    globalThis[name] = value;
    t.after(() => { if (original) Object.defineProperty(globalThis, name, original); else delete globalThis[name]; });
  }
  t.mock.method(globalThis, "setTimeout", (callback, delay) => {
    const timer = { callback, delay };
    polls.push(timer);
    polls.sort((a, b) => a.delay - b.delay);
    return timer;
  });
  t.mock.method(globalThis, "clearTimeout", timer => {
    if (polls.includes(timer)) polls.splice(polls.indexOf(timer), 1);
  });
  const results = Object.assign(document.createElement("div"), { clientHeight: 200, scrollHeight: 1000, scrollTop: 0 });
  const resultTabs = document.createElement("div"), runButton = document.createElement("button");
  const queryTabs = withQueries ? document.createElement("div") : null;
  const editorStatus = document.createElement("p");
  const draft = Object.assign(document.createElement("textarea"), { value: "SELECT 1", selectionStart: 0, selectionEnd: 0 });
  draft.setSelectionRange = (start, end) => { draft.selectionStart = start; draft.selectionEnd = end; };
  let workspace = startEmpty ? null : { id: "ws", connectionId: "connection", database: "db", namespace: "public" };
  if (startEmpty) draft.value = "";
  const api = {
    listConsoleSavedQueries: async () => [],
    listConsoleHistory: async () => [],
    getConsoleSettings: async () => ({ revision: 1 }),
    createConsoleExecution: async (_, body) => {
      submissions.push(body.statements);
      return { id: "execution", status: "running" };
    },
    getConsoleExecution: async () => ({
      id: "execution", status: "succeeded", results: ids.map(id => ({ id, command: "SELECT" })),
    }),
    getConsoleResultPage: async (_, execution, id, { cursor } = {}) => {
      if (!cursor) return page(id, id + "-cursor");
      return new Promise((resolve, reject) => requests.push({ id, cursor, resolve, reject }));
    },
    closeConsoleResult: async () => {},
    consoleResultExportUrl: () => "/export.csv",
  };
  const confirmations = [], toasts = [];
  const write = {};
  if (withWrite) {
    document.body = document.createElement("body");
    draft.closest = () => null;
    api.explainConsoleQuery = () => {};
    write.writeModeToggleButton = document.createElement("button");
    write.transactionStatus = document.createElement("span");
    write.commitButton = document.createElement("button");
    write.rollbackButton = document.createElement("button");
    write.confirm = action => confirmations.push(action);
  }
  const saves = [];
  const save = {
    saveDialog: document.createElement("dialog"), saveForm: document.createElement("form"),
    saveName: document.createElement("input"), saveQueryButton: document.createElement("button"),
  };
  api.createConsoleSavedQuery = async (id, body) => {
    saves.push({ id, ...body });
    return { id: "saved", ...body };
  };
  const console = createSqlConsole({
    ...save,
    ...write, api, results, resultTabs, runButton, draft, queryTabs, getRequestedWorkspaceId,
    initialDraft: startEmpty ? link : { workspaceId: workspace.id, sql: draft.value },
    cancelButton: document.createElement("button"), editorStatus,
    getWorkspace: () => workspace, showToast: message => toasts.push(message), onError: error => errors.push(error), onPaneRequest: pane => panes.push(pane),
  });
  console.syncWorkspace(workspace);
  const frame = async () => {
    for (const callback of frames.splice(0)) void callback();
    await settle();
  };
  const poll = () => polls.shift().callback();
  return {
    storage, pageEvents, editorStatus,
    save, saves,
    submitSave() { save.saveForm.dispatchEvent(new Event("submit", { cancelable: true })); return settle(); },
    open(current) { workspace = current; console.syncWorkspace(current); },
    type(sql) { draft.value = sql; draft.dispatchEvent(new Event("input")); },
    tabs: () => queryTabs.querySelectorAll("[role]"),
    write, confirmations, toasts, api, results, resultTabs, queryTabs, requests, submissions, errors, panes, draft, runButton, console, frame, poll, polls,
    activity: () => results.diagnostics.querySelector("summary").textContent,
    csvButton: () => results.querySelectorAll("button").find(button => button.attributes["aria-label"] === "Export complete result as CSV"),
    exportCsv() { this.csvButton().click(); },
    pin: () => resultTabs.querySelectorAll("button").find(button => button.attributes["aria-label"] === "Pin Result 1").click(),
    run: async () => { await console.run(); await poll(); },
    scroll: async () => {
      results.scrollTop = results.scrollHeight - results.clientHeight;
      results.dispatchEvent(new Event("scroll"));
      await frame();
    },
    button: label => results.querySelectorAll("button").find(item => item.textContent === label),
    tab: index => resultTabs.querySelectorAll("[role]")[index].click(),
    progress: () => results.querySelector("[data-result-progress]").textContent,
    rows: () => results.querySelectorAll("td").map(cell => cell.textContent),
  };
}

const destination = { id: `ws_${"a".repeat(32)}`, connectionId: "pg_a", database: "db", namespace: "public" };
const other = { ...destination, id: `ws_${"b".repeat(32)}` };
const linkedSql = "SELECT 'linked to A'";
const link = extractLinkedSqlDraft(`/?workspace=${destination.id}&layer=sql#${new URLSearchParams({ sql: linkedSql })}`);

for (const change of ["workspace", "reopen", "query", "content"]) {
  test(`Save rejects a stale review after a change of ${change}`, async t => {
    const f = fixture(t, [], { withQueries: true, startEmpty: true });
    f.open(destination);
    f.type("SELECT 'A'");
    f.save.saveQueryButton.click();
    assert.equal(f.save.saveDialog.open, true);
    f.save.saveName.value = "Name for A";
    if (change === "workspace") { f.open(other); f.type("SELECT 'B'"); }
    if (change === "reopen") { f.open(other); f.open(destination); }
    if (change === "query") { f.console.addQuery(); f.type("SELECT 'A'"); }
    if (change === "content") f.type("SELECT 'edited'");
    await f.submitSave();
    assert.deepEqual(f.saves, []);
    assert.equal(f.save.saveDialog.open, false);
    f.save.saveQueryButton.click();
    f.save.saveName.value = "Reviewed again";
    await f.submitSave();
    assert.deepEqual(f.saves, [{
      id: change === "workspace" ? other.id : destination.id, name: "Reviewed again", sql: f.draft.value,
    }]);
    assert.deepEqual(f.submissions, []);
  });
}

test("a late Save response cannot dismiss a new review after returning to the original workspace", async t => {
  const f = fixture(t, [], { withQueries: true, startEmpty: true });
  let finish;
  f.api.createConsoleSavedQuery = () => new Promise(resolve => { finish = resolve; });
  f.open(destination);
  f.type("SELECT 1");
  f.save.saveQueryButton.click();
  await f.submitSave();
  f.open(other);
  f.open(destination);
  f.save.saveQueryButton.click();
  f.save.saveName.value = "New review";
  finish({ id: "saved" });
  await settle();
  assert.equal(f.save.saveDialog.open, true);
  assert.equal(f.save.saveName.value, "New review");
  assert.deepEqual(f.toasts, []);
});

test("an in-flight Save blocks duplicate submits only for its own review", async t => {
  const f = fixture(t, [], { withQueries: true, startEmpty: true });
  const pending = [];
  f.api.createConsoleSavedQuery = (id, body) => new Promise(resolve => pending.push({ id, body, resolve }));
  for (const current of [destination, other]) {
    f.open(current);
    f.type(`SELECT '${current.id}'`);
    f.save.saveQueryButton.click();
    await f.submitSave();
    await f.submitSave();
  }
  assert.deepEqual(pending.map(item => item.id), [destination.id, other.id]);
  assert.equal(pending[1].body.sql, f.draft.value);
  pending[0].resolve({ id: "first" });
  await settle();
  await f.submitSave();
  assert.equal(pending.length, 2);
  pending[1].resolve({ id: "second" });
  await settle();
  assert.equal(f.save.saveDialog.open, false);
  assert.equal(f.toasts.length, 1);
  assert.deepEqual(f.submissions, []);
});

test("quota failure keeps an addressed draft until the merged tabs are durable", async t => {
  const tabs = `schemii.sql.queries.${destination.id}`;
  const pending = `schemii.sql.pending.${destination.id}`;
  const original = { name: "My query", id: "mine", sql: "SELECT 'keep'" };
  const storage = new Map([[tabs, JSON.stringify({ activeQueryId: original.id, queries: [original] })]]);
  await t.test("pending storage fits but the merge does not", t => {
    const set = storage.set.bind(storage);
    t.mock.method(storage, "set", (key, value) => {
      if (key === tabs) throw new Error("quota");
      return set(key, value);
    });
    const f = fixture(t, [], { withQueries: true, startEmpty: true, storage, link });
    f.open(destination);
    assert.equal(f.draft.value, linkedSql);
    assert.equal(f.tabs().length, 2);
    f.open(other);
    f.open(destination);
    assert.equal(f.tabs().length, 2);
    assert.equal(storage.has(pending), true);
  });
  await t.test("reload when space is available", t => {
    const f = fixture(t, [], { withQueries: true, startEmpty: true, storage });
    f.open(destination);
    assert.equal(f.draft.value, linkedSql);
    assert.equal(storage.has(pending), false);
    assert.deepEqual(JSON.parse(storage.get(tabs)).queries.map(query => query.sql), [original.sql, linkedSql]);
    f.open(null);
    f.open(destination);
    assert.equal(f.tabs().length, 2);
    assert.deepEqual(f.submissions, []);
  });
});

// Bound the whole store, including the cost of retaining pending entries
// while replacing the saved tabs. Smaller replacements and removals still fit.
function boundedDraftStorage() {
  const saved = { id: "mine", name: "Keep", sql: "SELECT 'keep'" };
  const tabs = `schemii.sql.queries.${destination.id}`;
  const pending = `schemii.sql.pending.${destination.id}`;
  const storage = new Map([[tabs, JSON.stringify({ activeQueryId: saved.id, queries: [saved] })]]);
  const size = () => [...storage].reduce((sum, [key, value]) => sum + key.length + value.length, 0);
  let limit = Infinity;
  storage.set = (key, value) => {
    const growth = value.length + (storage.has(key) ? -storage.get(key).length : key.length);
    if (size() + growth > limit) throw new DOMException("Storage full", "QuotaExceededError");
    return Map.prototype.set.call(storage, key, value);
  };
  return {
    saved, storage, tabs, pending,
    fill() { limit = size() + 8; return limit; },
    free() { limit = Infinity; },
  };
}

test("bounded storage restores the edited linked SQL after a reload", async t => {
  const store = boundedDraftStorage();
  const { storage, tabs, pending, saved } = store;
  await t.test("the pending draft fits but merged tabs exceed quota", t => {
    const f = fixture(t, [], { withQueries: true, startEmpty: true, storage, link });
    store.fill();
    f.open(destination);
    assert.equal(f.draft.value, linkedSql);
    assert.deepEqual(JSON.parse(storage.get(tabs)).queries, [saved]);
    assert.equal(storage.has(pending), true);
    f.type("SELECT 2");
    f.pageEvents.dispatchEvent(new Event("pagehide"));
  });
  await t.test("reload without the link", t => {
    const f = fixture(t, [], { withQueries: true, startEmpty: true, storage });
    f.open(destination);
    assert.equal(f.draft.value, "SELECT 2");
    assert.equal(f.tabs().length, 2);
    assert.match(f.editorStatus.textContent, /copy.*before reloading/i);
    store.free();
    f.tabs()[0].click();
    assert.equal(f.draft.value, saved.sql);
    assert.doesNotMatch(f.editorStatus.textContent, /lost|reload/i);
    assert.equal(storage.has(pending), false);
    assert.deepEqual(JSON.parse(storage.get(tabs)).queries.map(q => q.sql), [saved.sql, "SELECT 2"]);
    assert.deepEqual(f.submissions, []);
  });
});

test("bounded storage keeps a growing first link when a second link cannot fit", async t => {
  const store = boundedDraftStorage();
  const { storage, saved, pending } = store;
  await t.test("eight spare characters can hold the first edit", t => {
    const first = { ...link, sql: "SELECT 2" };
    const f = fixture(t, [], { withQueries: true, startEmpty: true, storage, link: first });
    store.fill();
    f.console.receiveLinkedDraft({ ...link, sql: "SELECT 'second'" });
    assert.deepEqual(JSON.parse(storage.get(pending)).queries.map(query => query.sql), [first.sql]);
    f.open(destination);
    assert.equal(f.tabs().length, 3);
    f.tabs()[1].click();
    f.type("SELECT 22");
    assert.match(f.editorStatus.textContent, /copy.*before reloading/i);
    f.open(other);
    assert.equal(f.draft.value, "");
  });
  await t.test("reload recovers the edit alongside the saved query", t => {
    store.free();
    const f = fixture(t, [], { withQueries: true, startEmpty: true, storage });
    f.open(destination);
    assert.equal(f.draft.value, "SELECT 22");
    assert.deepEqual(JSON.parse(storage.get(store.tabs)).queries.map(query => query.sql), [saved.sql, "SELECT 22"]);
    assert.equal(storage.has(pending), false);
    assert.deepEqual(f.submissions, []);
  });
});

test("bounded storage uses space freed by closing a pending link for an existing edit", async t => {
  const store = boundedDraftStorage();
  const { storage, pending, tabs, saved } = store;
  const edited = "SELECT 'a longer edit that only fits after removing the pending link'";
  await t.test("close the link with a larger edit still in memory", t => {
    const f = fixture(t, [], { withQueries: true, startEmpty: true, storage, link });
    store.fill();
    f.open(destination);
    f.tabs()[0].click();
    f.type(edited);
    f.poll();
    assert.deepEqual(JSON.parse(storage.get(tabs)).queries, [saved]);
    f.queryTabs.querySelectorAll("button").find(node => node.attributes["aria-label"] === "Close Linked query").click();
    assert.equal(storage.has(pending), false);
    assert.equal(f.draft.value, edited);
    f.pageEvents.dispatchEvent(new Event("pagehide"));
  });
  await t.test("reload immediately without another edit or extra capacity", t => {
    const f = fixture(t, [], { withQueries: true, startEmpty: true, storage });
    f.open(destination);
    assert.equal(f.draft.value, edited);
    assert.equal(f.tabs().length, 1);
    assert.doesNotMatch(f.editorStatus.textContent, /lost|reload/i);
    f.open(other);
    assert.equal(f.draft.value, "");
    assert.deepEqual(f.submissions, []);
  });
});

test("bounded storage merges a growing pending survivor when its sibling closes", async t => {
  const store = boundedDraftStorage();
  const { storage, pending, tabs, saved } = store;
  const first = { ...link, sql: "SELECT 1".padEnd(75, " ") };
  const edited = "SELECT 22".padEnd(174, " ");
  await t.test("the full merge fits after the first link closes", t => {
    const f = fixture(t, [], { withQueries: true, startEmpty: true, storage, link: first });
    f.console.receiveLinkedDraft({ ...link, sql: "SELECT 2" });
    const held = JSON.parse(storage.get(pending)).queries;
    assert.deepEqual(held.map(query => query.sql), [first.sql, "SELECT 2"]);
    const limit = store.fill();
    f.open(destination);
    f.type(edited);
    f.poll();
    const writes = t.mock.method(storage, "set");
    f.queryTabs.querySelectorAll("button").find(node => node.attributes["aria-label"] === "Close Linked query").click();
    const merges = writes.mock.calls.filter(call => call.arguments[0] === tabs);
    const required = tabs.length + merges[0].arguments[1].length;
    t.diagnostic(`Merged tabs require ${required} characters with ${limit} available after closing`);
    assert.ok(required <= limit);
    assert.equal(f.draft.value, edited);
    assert.equal(f.tabs().length, 2);
    assert.equal(merges.length, 2);
    assert.equal(storage.has(pending), false);
    assert.doesNotMatch(f.editorStatus.textContent, /lost|reload/i);
  });
  await t.test("immediate reload without further edits or increased quota", t => {
    const f = fixture(t, [], { withQueries: true, startEmpty: true, storage });
    f.open(destination);
    assert.equal(f.draft.value, edited);
    assert.deepEqual(JSON.parse(storage.get(tabs)).queries.map(query => query.sql), [saved.sql, edited]);
    f.open(other);
    assert.equal(f.draft.value, "");
    assert.deepEqual(f.submissions, []);
  });
});

for (const fits of [true, false]) {
  test(`bounded storage ${fits ? "merges" : "keeps"} two surviving links after one retry`, async t => {
    const store = boundedDraftStorage();
    const { storage, pending, tabs, saved } = store;
    const first = { ...link, sql: "SELECT 1".padEnd(fits ? 580 : 8, " ") };
    const survivors = ["SELECT 2", "SELECT 3"];
    const expected = [saved.sql, ...survivors];
    await t.test(fits ? "a complete write clears the pending copy" : "a failed write preserves the pending copy", t => {
      const f = fixture(t, [], { withQueries: true, startEmpty: true, storage, link: first });
      for (const sql of survivors) f.console.receiveLinkedDraft({ ...link, sql });
      store.fill();
      f.open(destination);
      const writes = t.mock.method(storage, "set");
      const atRemoval = [];
      t.mock.method(storage, "delete", key => {
        if (key === pending) atRemoval.push(JSON.parse(storage.get(tabs)).queries.map(query => query.sql));
        return Map.prototype.delete.call(storage, key);
      });
      f.queryTabs.querySelectorAll("button").find(node => node.attributes["aria-label"] === "Close Linked query").click();
      assert.equal(writes.mock.calls.filter(call => call.arguments[0] === tabs).length, 2);
      assert.deepEqual(atRemoval, fits ? [expected] : []);
      assert.equal(storage.has(pending), !fits);
      if (!fits) {
        assert.deepEqual(JSON.parse(storage.get(pending)).queries.map(query => query.sql), survivors);
        assert.match(f.editorStatus.textContent, /copy.*before reloading/i);
      }
    });
    await t.test(`reload restores surviving tabs in order from ${fits ? "merged" : "pending"} storage`, t => {
      store.free();
      const f = fixture(t, [], { withQueries: true, startEmpty: true, storage });
      f.open(destination);
      assert.equal(f.tabs().length, expected.length);
      assert.deepEqual(JSON.parse(storage.get(tabs)).queries.map(query => query.sql), expected);
      assert.equal(storage.has(pending), false);
      assert.deepEqual(f.submissions, []);
    });
  });
}

test("bounded storage retries the existing edit when one pending sibling remains", t => {
  const store = boundedDraftStorage();
  const { storage, pending, tabs, saved } = store;
  const f = fixture(t, [], { withQueries: true, startEmpty: true, storage, link });
  const second = "SELECT 'survivor'";
  f.console.receiveLinkedDraft({ ...link, sql: second });
  store.fill();
  f.open(destination);
  f.tabs()[0].click();
  const edited = "SELECT 'this query needs the space released by closing one pending tab'";
  f.type(edited);
  f.poll();
  assert.deepEqual(JSON.parse(storage.get(tabs)).queries, [saved]);
  f.queryTabs.querySelectorAll("button").find(node => node.attributes["aria-label"] === "Close Linked query").click();
  assert.deepEqual(JSON.parse(storage.get(tabs)).queries, [{ ...saved, sql: edited }]);
  assert.deepEqual(JSON.parse(storage.get(pending)).queries.map(query => query.sql), [second]);
  assert.deepEqual(f.submissions, []);
});

test("bounded storage recovers smaller new links in tab order with bounded writes", t => {
  const store = boundedDraftStorage();
  const { storage, pending } = store;
  const first = { ...link, sql: linkedSql.padEnd(380, " ") };
  const f = fixture(t, [], { withQueries: true, startEmpty: true, storage, link: first });
  store.fill();
  const links = Array.from({ length: 32 }, (_, i) => `SELECT ${i}`.padEnd(1000 + i, " "));
  links[2] = "SELECT 'earlier'";
  links[27] = "SELECT 4";
  for (const sql of links) f.console.receiveLinkedDraft({ ...link, sql });
  f.open(destination);
  f.tabs()[1].click();
  const writes = t.mock.method(storage, "set");
  f.type("SELECT 1");
  f.poll();
  assert.deepEqual(JSON.parse(storage.get(pending)).queries.map(query => query.sql), ["SELECT 1", links[2], links[27]]);
  assert.ok(writes.mock.callCount() <= 2 + Math.ceil(Math.log2(links.length + 1)));
  assert.equal(f.tabs().length, links.length + 2);
  assert.match(f.editorStatus.textContent, /copy.*before reloading/i);
  assert.deepEqual(f.submissions, []);
});

test("bounded storage keeps a closed pending link closed on revisit", async t => {
  const store = boundedDraftStorage();
  const { storage, saved } = store;
  const second = "SELECT 'second'";
  await t.test("close the first of two links under quota and revisit", t => {
    const f = fixture(t, [], { withQueries: true, startEmpty: true, storage, link });
    f.console.receiveLinkedDraft({ ...link, sql: second });
    store.fill();
    f.open(destination);
    assert.equal(f.tabs().length, 3);
    f.queryTabs.querySelectorAll("button").find(node => node.attributes["aria-label"] === "Close Linked query").click();
    assert.equal(f.tabs().length, 2);
    f.open(other);
    assert.equal(f.draft.value, "");
    f.open(destination);
    assert.equal(f.tabs().length, 2);
    assert.equal(f.draft.value, second);
  });
  await t.test("reload with space for the surviving tabs", t => {
    store.free();
    const f = fixture(t, [], { withQueries: true, startEmpty: true, storage });
    f.open(destination);
    assert.deepEqual(JSON.parse(storage.get(store.tabs)).queries.map(q => q.sql), [saved.sql, second]);
    assert.equal(storage.has(store.pending), false);
    assert.deepEqual(f.submissions, []);
  });
});

test("bounded storage keeps smaller edits to both existing and pending tabs at their destination", async t => {
  const store = boundedDraftStorage();
  const { storage } = store;
  const otherLink = { workspaceId: other.id, sql: "SELECT 'B'" };
  await t.test("edit an existing query and the first of two links", t => {
    const f = fixture(t, [], { withQueries: true, startEmpty: true, storage, link });
    f.console.receiveLinkedDraft({ ...link, sql: "SELECT 'third'" });
    f.console.receiveLinkedDraft(otherLink);
    store.fill();
    f.open(destination);
    f.tabs()[0].click();
    f.type("SELECT 7");
    f.tabs()[1].click();
    f.type("SELECT 8");
    f.open(null);
  });
  await t.test("recover each workspace independently", t => {
    store.free();
    const f = fixture(t, [], { withQueries: true, startEmpty: true, storage });
    f.open(other);
    assert.equal(f.draft.value, otherLink.sql);
    assert.equal(f.tabs().length, 1);
    f.open(destination);
    assert.equal(f.draft.value, "SELECT 8");
    assert.deepEqual(JSON.parse(storage.get(store.tabs)).queries.map(q => q.sql), ["SELECT 7", "SELECT 8", "SELECT 'third'"]);
    assert.deepEqual(f.submissions, []);
  });
});

test("bounded storage preserves a cleared pending tab through reload and delayed starters", async t => {
  const store = boundedDraftStorage();
  const { storage, tabs } = store;
  storage.delete(tabs);
  await t.test("clear before discovery completes", async t => {
    const f = fixture(t, [], { withQueries: true, startEmpty: true, storage, link });
    store.fill();
    f.api.listConsoleSavedQueries = async () => starters;
    f.open(destination);
    f.console.clearDraft();
    await settle();
    assert.equal(f.draft.value, "");
  });
  await t.test("the cleared tab stays empty", async t => {
    const f = fixture(t, [], { withQueries: true, startEmpty: true, storage });
    f.api.listConsoleSavedQueries = async () => starters;
    f.open(destination);
    await settle();
    assert.equal(f.draft.value, "");
    assert.equal(f.tabs()[0].textContent, "Linked query");
    assert.deepEqual(f.submissions, []);
  });
});

test("bounded storage warns about a growing edit without restoring obsolete or closed SQL", async t => {
  const store = boundedDraftStorage();
  const { storage, saved } = store;
  const large = "SELECT 1".padEnd(2048, " ");
  await t.test("one edit outgrows the pending copy", t => {
    const f = fixture(t, [], { withQueries: true, startEmpty: true, storage, link });
    f.console.receiveLinkedDraft({ ...link, sql: "SELECT 'close'" });
    f.console.receiveLinkedDraft({ ...link, sql: "SELECT 'old'" });
    store.fill();
    f.open(destination);
    f.type(large);
    f.poll();
    f.queryTabs.querySelectorAll("button").find(node => node.attributes["aria-label"] === "Close Linked query 2").click();
    f.open(null);
    f.open(destination);
    assert.equal(f.draft.value, large);
    assert.equal(f.tabs().length, 3);
    assert.equal(f.toasts.length, 1);
    assert.match(f.toasts[0], /storage.*reload.*copy/i);
    assert.match(f.editorStatus.textContent, /copy.*before reloading/i);
  });
  await t.test("only current SQL that fit can return after reload", t => {
    store.free();
    const f = fixture(t, [], { withQueries: true, startEmpty: true, storage });
    f.open(destination);
    assert.deepEqual(JSON.parse(storage.get(store.tabs)).queries.map(q => q.sql), [saved.sql, linkedSql]);
    assert.deepEqual(f.submissions, []);
  });
});

test("a stale pending entry cannot duplicate a durably merged tab or undo a later edit", t => {
  const id = "already-merged";
  const entry = sql => JSON.stringify({ activeQueryId: id, queries: [{ id, name: "Linked query", sql }] });
  const pending = `schemii.sql.pending.${destination.id}`;
  const storage = new Map([
    [pending, entry(linkedSql)],
    [`schemii.sql.queries.${destination.id}`, entry("SELECT 'edited'")],
  ]);
  const f = fixture(t, [], { withQueries: true, startEmpty: true, storage });
  f.open(destination);
  assert.equal(f.tabs().length, 1);
  assert.equal(f.draft.value, "SELECT 'edited'");
  assert.equal(storage.has(pending), false);
  assert.deepEqual(f.submissions, []);
});

test("a same-document link stays recoverable after a quota failure until an edit persists", t => {
  const f = fixture(t, [], { withQueries: true, startEmpty: true });
  f.open(destination);
  f.console.setDraft("SELECT 'live'");
  const tabs = `schemii.sql.queries.${destination.id}`;
  const pending = `schemii.sql.pending.${destination.id}`;
  const set = f.storage.set.bind(f.storage);
  const write = t.mock.method(f.storage, "set", (key, value) => {
    if (key === tabs) throw new Error("quota");
    return set(key, value);
  });
  f.console.receiveLinkedDraft(link);
  assert.equal(f.storage.has(pending), true);
  assert.equal(f.tabs().length, 2);
  write.mock.restore();
  f.console.setDraft("SELECT 'updated'");
  assert.equal(f.storage.has(pending), false);
  assert.deepEqual(JSON.parse(f.storage.get(tabs)).queries.map(query => query.sql), ["SELECT 'live'", "SELECT 'updated'"]);
});

const starters = [{ name: "Welcome", sql: "SELECT 'starter'", starter: true }];

test("starter discovery retries on return after an error and leaves a replacement tab alone", async t => {
  const f = fixture(t, [], { withQueries: true, startEmpty: true });
  f.api.listConsoleSavedQueries = async () => { throw new Error("temporarily unavailable"); };
  f.open(destination);
  await settle();
  assert.equal(f.errors.length, 1);
  f.open(null);
  f.api.listConsoleSavedQueries = async () => starters;
  f.open(destination);
  await settle();
  assert.equal(f.draft.value, starters[0].sql);
  f.open(other);
  f.console.addQuery();
  f.queryTabs.querySelectorAll("button").find(node => node.attributes["aria-label"] === "Close Query 1").click();
  await settle();
  assert.equal(f.draft.value, "");
  assert.equal(f.tabs()[0].textContent, "Query 2");
});

test("starter discovery can resume after switching away from an untouched placeholder", async t => {
  const f = fixture(t, [], { withQueries: true, startEmpty: true });
  const responses = [];
  f.api.listConsoleSavedQueries = id => id === destination.id
    ? new Promise(resolve => responses.push(resolve)) : Promise.resolve([]);
  f.open(destination);
  f.open(other);
  f.type("SELECT 'B'");
  responses[0](starters);
  await settle();
  assert.equal(f.draft.value, "SELECT 'B'");
  f.open(destination);
  responses[1](starters);
  await settle();
  assert.equal(f.draft.value, starters[0].sql);
  assert.deepEqual(f.submissions, []);
});

for (const change of ["clear", "clear an empty query", "delete typed text"]) {
  test(`starter discovery preserves the empty tab when users ${change}`, async t => {
    const f = fixture(t, [], { withQueries: true, startEmpty: true });
    f.api.listConsoleSavedQueries = async () => starters;
    f.open(destination);
    if (change !== "clear an empty query") f.type("SELECT 'temporary'");
    if (change === "delete typed text") f.type("");
    else f.console.clearDraft();
    await settle();
    assert.equal(f.draft.value, "");
    f.open(null);
    f.open(destination);
    await settle();
    assert.equal(f.draft.value, "");
    assert.deepEqual(f.submissions, []);
  });
}

test("a missing linked workspace cannot deliver SQL to the next workspace", async t => {
  const f = fixture(t, [], { withQueries: true, startEmpty: true, link });
  f.open(null);
  f.open(other);
  await settle();
  assert.equal(f.draft.value, "");
  assert.doesNotMatch(f.storage.get(`schemii.sql.queries.${other.id}`), /linked to A/);
  f.open(destination);
  assert.equal(f.draft.value, linkedSql);
  assert.deepEqual(f.submissions, []);
});

test("a matching link opens beside the active unsaved tab", t => {
  const key = `schemii.sql.queries.${destination.id}`;
  const original = { name: "My work", id: "mine", sql: "SELECT 'unsaved'" };
  const storage = new Map([[key, JSON.stringify({ activeQueryId: original.id, queries: [original] })]]);
  const f = fixture(t, [], { withQueries: true, startEmpty: true, link, storage });
  f.open(destination);
  assert.equal(f.draft.value, linkedSql);
  assert.deepEqual(JSON.parse(storage.get(key)).queries[0], original);
  f.tabs()[0].click();
  assert.equal(f.draft.value, original.sql);
  f.type("SELECT 'still editing'");
  f.open({ ...destination, revision: 2, name: "Renamed" });
  assert.equal(f.draft.value, "SELECT 'still editing'");
  assert.equal(f.tabs().length, 2);
});

test("delayed resolution keeps early edits, a link, and the other workspace's live edits separate", async t => {
  let requested = destination.id;
  const f = fixture(t, [], { withQueries: true, startEmpty: true, link, getRequestedWorkspaceId: () => requested });
  f.type("SELECT 'typed before startup'");
  requested = other.id;
  f.open(other);
  f.type("SELECT 'in B'");
  f.console.syncWorkspace(destination); // Late completion after a newer selection.
  assert.equal(f.draft.value, "SELECT 'in B'");
  f.open(destination);
  await settle();
  assert.equal(f.draft.value, "SELECT 'typed before startup'");
  assert.equal(f.tabs().length, 2);
  f.tabs()[0].click();
  assert.equal(f.draft.value, linkedSql);
  f.console.clearDraft();
  f.open(other);
  assert.equal(f.draft.value, "SELECT 'in B'");
  f.open(destination);
  assert.equal(f.draft.value, "");
  assert.equal(f.tabs().length, 2);
  assert.deepEqual(f.submissions, []);
});

test("typing before the requested workspace opens preserves a legacy single draft", t => {
  const storage = new Map([[`schemii.sql.draft.${destination.id}`, "SELECT 'legacy'"]]);
  const f = fixture(t, [], {
    withQueries: true, startEmpty: true, storage, getRequestedWorkspaceId: () => destination.id,
  });
  f.type("SELECT 2468");
  f.open(destination);
  assert.equal(f.draft.value, "SELECT 2468");
  f.tabs()[0].click();
  assert.equal(f.draft.value, "SELECT 'legacy'");
  f.open(null);
  f.open(destination);
  assert.equal(f.tabs().length, 2);
  assert.equal(f.draft.value, "SELECT 'legacy'");
});

test("an unaddressed editor stays local across New query, Clear, and workspace visits", t => {
  const f = fixture(t, [], { withQueries: true, startEmpty: true });
  f.type("SELECT 'scratch'");
  f.console.addQuery();
  f.type("SELECT 'discard'");
  assert.equal(f.console.clearDraft(), true);
  f.open(other);
  assert.equal(f.draft.value, "");
  f.type("SELECT 'workspace'");
  f.open(null);
  assert.equal(f.draft.value, "SELECT 'scratch'");
  assert.equal(f.tabs().length, 1);
  assert.equal(f.runButton.disabled, true);
  f.open(other);
  assert.equal(f.draft.value, "SELECT 'workspace'");
  assert.doesNotMatch([...f.storage.values()].join(" "), /scratch|discard/);
});

test("clearing an early edit leaves the link intact and closing it prevents redelivery", async t => {
  const f = fixture(t, [], { withQueries: true, startEmpty: true, link });
  f.api.listConsoleSavedQueries = async () => [{ starter: true, name: "Starter", sql: "SELECT 42" }];
  f.type("SELECT 'temporary'");
  f.console.clearDraft();
  f.open(destination);
  await settle();
  assert.equal(f.draft.value, linkedSql);
  assert.equal(f.tabs().length, 1);
  f.queryTabs.querySelectorAll("button").find(node => node.attributes["aria-label"] === "Close Linked query").click();
  f.open(other);
  f.open(destination);
  await settle();
  assert.equal(f.draft.value, "");
  assert.deepEqual(f.submissions, []);
});

test("a second link in the same document cannot replace the active query or trigger execution", async t => {
  const f = fixture(t, [], { withQueries: true, startEmpty: true });
  f.open(destination);
  f.type("SELECT 'live'");
  f.console.receiveLinkedDraft(link);
  assert.equal(f.draft.value, linkedSql);
  f.tabs()[0].click();
  assert.equal(f.draft.value, "SELECT 'live'");
  await f.console.run();
  f.console.receiveLinkedDraft(link);
  assert.equal(f.draft.value, "SELECT 'live'");
  assert.equal(f.tabs().length, 3);
  assert.deepEqual(f.submissions, [["SELECT 'live'"]]);
  f.console.reset();
});

test("an outstanding Run & Analyze confirmation cannot authorize a newly linked draft", async t => {
  const f = fixture(t, [], { withQueries: true, withWrite: true, startEmpty: true });
  f.open(destination);
  f.type("SELECT 'reviewed'");
  const analyzed = [];
  f.api.explainConsoleQuery = async (_, request) => {
    analyzed.push(request.sql);
    return { id: "plan", status: "running" };
  };
  const analyze = f.draft.actions.querySelectorAll("button").find(button => button.attributes["aria-label"] === "Run & Analyze");
  try {
    analyze.click();
    f.console.receiveLinkedDraft(link);
    await f.confirmations[0].callback();
    assert.deepEqual(analyzed, []);
    analyze.click();
    await f.confirmations[1].callback();
    assert.deepEqual(analyzed, [linkedSql]);
  } finally { f.console.reset(); }
});

test("reloading during workspace discovery preserves the addressed edit as well as the link", async t => {
  const storage = new Map();
  await t.test("before discovery", t => {
    const f = fixture(t, [], { withQueries: true, startEmpty: true, storage, link });
    f.type("SELECT 'before discovery'");
    f.pageEvents.dispatchEvent(new Event("pagehide"));
  });
  await t.test("after reloading", t => {
    const f = fixture(t, [], { withQueries: true, startEmpty: true, storage });
    f.open(other);
    assert.equal(f.draft.value, "");
    f.open(destination);
    assert.equal(f.draft.value, "SELECT 'before discovery'");
    f.tabs()[0].click();
    assert.equal(f.draft.value, linkedSql);
  });
});

test("inspector edits leave the main console's legacy draft intact", t => {
  const key = "schemii.sql.draft.ws";
  const storage = new Map([[key, "SELECT 'legacy'"]]);
  const f = fixture(t, [], { storage });
  f.type("SELECT 'inspector'");
  f.console.reset();
  assert.equal(storage.get(key), "SELECT 'legacy'");
});

test("an unresolved link survives a reload and is consumed once by the addressed workspace", async t => {
  const storage = new Map();
  await t.test("original visit", t => {
    const f = fixture(t, [], { withQueries: true, startEmpty: true, storage, link });
    f.open(other);
    assert.equal(f.draft.value, "");
  });
  await t.test("retry with a clean URL", t => {
    const f = fixture(t, [], { withQueries: true, startEmpty: true, storage });
    f.open(destination);
    assert.equal(f.draft.value, linkedSql);
    f.type("SELECT 'edited'");
    f.open(null);
  });
  await t.test("reopen the edited query", t => {
    const f = fixture(t, [], { withQueries: true, startEmpty: true, storage });
    f.open(destination);
    assert.equal(f.draft.value, "SELECT 'edited'");
    assert.equal(f.tabs().length, 1);
    assert.deepEqual(f.submissions, []);
  });
});

test("a blocked session store still keeps the current page's edits at their destinations", t => {
  const blocked = () => { throw new Error("storage unavailable"); };
  const f = fixture(t, [], {
    withQueries: true, startEmpty: true, link, storage: { get: blocked, set: blocked, delete: blocked },
  });
  f.open(other);
  f.type("SELECT 'in B'");
  f.open(destination);
  assert.equal(f.draft.value, linkedSql);
  f.open(other);
  assert.equal(f.draft.value, "SELECT 'in B'");
  f.open(destination);
  assert.equal(f.tabs().length, 1);
});

test("the Run button and keyboard shortcut submit only the requested statement", async t => {
  const f = fixture(t);
  const first = "SELECT 1 AS 例$tag$value", second = "SELECT $名$two; three$名$";
  f.draft.value = first + "; " + second + ";";
  f.runButton.click();
  await settle();
  assert.deepEqual(f.submissions, [[first]]);
  f.console.reset(f.draft.value);
  f.draft.selectionStart = f.draft.selectionEnd = f.draft.value.indexOf("three");
  f.draft.dispatchEvent(Object.assign(new Event("keydown"), { key: "Enter", ctrlKey: true }));
  await settle();
  assert.deepEqual(f.submissions, [[first], [second]]);
  f.console.reset();
});

test("one scroll against an expired cursor stops paging and offers review without executing SQL", async t => {
  const f = fixture(t);
  await f.run();
  const grid = f.results.querySelector("tbody");
  await f.scroll();
  assert.equal(f.requests.length, 1);
  f.requests[0].reject(new ApiError("Cursor expired", { status: 410, code: "console_result_gone" }));
  await settle();
  await f.frame();
  assert.equal(f.requests.length, 1);
  assert.equal(f.results.attributes["aria-busy"], undefined);
  assert.equal(f.results.querySelector("tbody"), grid);
  assert.deepEqual(f.rows(), ["one"]);
  assert.match(f.progress(), /run the query again/i);
  assert.doesNotMatch(f.progress(), /scroll for more|retry/i);
  await f.scroll();
  assert.equal(f.requests.length, 1);
  assert.equal(f.errors.length, 1);
  f.button("Open editor").click();
  assert.deepEqual(f.panes, ["editor"]);
  assert.equal(f.submissions.length, 1);
});

test("transient paging failure waits for a single explicit retry and resumes with the new cursor", async t => {
  const f = fixture(t);
  await f.run();
  await f.scroll();
  f.requests[0].reject(new ApiError("Offline", { code: "network_error", retryable: true }));
  await settle();
  await f.scroll();
  assert.equal(f.requests.length, 1);
  assert.deepEqual(f.rows(), ["one"]);
  assert.match(f.progress(), /could not load/i);
  const retry = f.button("Retry page");
  assert.equal(retry.type, "button");
  retry.focus();
  retry.click();
  assert.equal(f.results.ownerDocument.activeElement, f.results);
  assert.equal(f.results.tabIndex, 0);
  retry.click();
  await f.scroll();
  assert.deepEqual(f.requests.map(item => item.cursor), ["one-cursor", "one-cursor"]);
  f.requests[1].resolve(page("two", "next-cursor"));
  await settle();
  assert.deepEqual(f.rows(), ["one", "two"]);
  assert.match(f.progress(), /scroll for more/);
  assert.equal(f.button("Retry page"), undefined);
  await f.scroll();
  assert.equal(f.requests[2].cursor, "next-cursor");
  f.requests[2].resolve(page("three"));
  await settle();
  assert.deepEqual(f.rows(), ["one", "two", "three"]);
  assert.match(f.progress(), /end of result/);
  assert.equal(f.submissions.length, 1);
});

test("Stop during the first fetch shows a neutral cancellation without a fetch error or retry", async t => {
  const f = fixture(t);
  f.api.cancelConsoleExecution = async () => ({ id: "execution", status: "succeeded" });
  f.api.getConsoleResultPage = async () => {
    await f.console.cancel();
    throw new ApiError("Console execution was cancelled", { code: "postgres_console_cancelled" });
  };
  await f.run();
  assert.deepEqual(f.toasts, ["Console cancellation requested."]);
  assert.match(f.activity(), /^cancelled/);
  assert.match(f.results.textContent, /Execution cancelled/);
  assert.doesNotMatch(f.results.textContent, /FETCH ERROR|Retry result page/);
  assert.equal(f.results.querySelector(".error"), null);
  assert.deepEqual(f.errors, []);
  assert.equal(f.submissions.length, 1);
});

test("a cancelled later fetch keeps the loaded grid and stops paging the closed cursor", async t => {
  const f = fixture(t);
  await f.run();
  const grid = f.results.querySelector("tbody");
  await f.scroll();
  f.requests[0].reject(new ApiError("Console execution was cancelled", { code: "postgres_console_cancelled" }));
  await settle();
  await f.scroll();
  assert.equal(f.results.querySelector("tbody"), grid);
  assert.deepEqual(f.rows(), ["one"]);
  assert.match(f.progress(), /1 row loaded.*cancelled.*run again/i);
  assert.equal(f.csvButton().disabled, true);
  assert.doesNotMatch(f.progress(), /scroll for more|retry|could not load/i);
  assert.match(f.activity(), /^cancelled/);
  assert.deepEqual(f.errors, []);
  assert.equal(f.requests.length, 1);
  assert.equal(f.submissions.length, 1);
});

test("a cancelled execution closes all its CSV and paging actions across cached and rebuilt grids", async t => {
  const f = fixture(t, ["one", "two", "three"]);
  const url = t.mock.method(f.api, "consoleResultExportUrl");
  await f.run();
  const grid = f.results.querySelector("tbody");
  await f.scroll();
  f.tab(1);
  f.requests[0].reject(new ApiError("Console execution was cancelled", { code: "postgres_console_cancelled" }));
  await settle();
  assert.deepEqual(f.rows(), ["two"]);
  assert.equal(f.csvButton().disabled, true);
  assert.match(f.activity(), /^cancelled/);
  await f.scroll();
  assert.equal(f.requests.length, 1);
  f.tab(0);
  assert.equal(f.results.querySelector("tbody"), grid);
  assert.equal(f.csvButton().disabled, true);
  f.tab(1);
  f.tab(2);
  f.tab(0);
  assert.notEqual(f.results.querySelector("tbody"), grid);
  assert.deepEqual(f.rows(), ["one"]);
  assert.equal(f.csvButton().disabled, true);
  f.exportCsv();
  await f.scroll();
  assert.equal(f.requests.length, 1);
  assert.equal(url.mock.callCount(), 0);
  await f.run();
  f.exportCsv();
  assert.equal(url.mock.callCount(), 1);
});

test("a cancelled first fetch skips the remaining closed cursors and leaves a pinned run available", async t => {
  const f = fixture(t, ["one", "two", "three"]);
  await f.run();
  f.pin();
  const fetched = [];
  f.api.getConsoleExecution = async () => ({
    id: "next", status: "succeeded", results: ["four", "five", "six"].map(id => ({ id, command: "SELECT" })),
  });
  f.api.getConsoleResultPage = async (_, execution, id) => {
    fetched.push(id);
    if (id === "five") throw new ApiError("Console execution was cancelled", { code: "postgres_console_cancelled" });
    return page(id);
  };
  await f.run();
  assert.deepEqual(fetched, ["four", "five"]);
  assert.deepEqual(f.rows(), ["four"]);
  assert.equal(f.csvButton().disabled, true);
  f.tab(3);
  assert.match(f.results.textContent, /Execution cancelled.*run again/i);
  assert.deepEqual(f.errors, []);
  f.tab(0);
  assert.deepEqual(f.rows(), ["one"]);
  assert.equal(f.csvButton().disabled, false);
  assert.match(f.activity(), /^succeeded/);
  assert.match(f.progress(), /scroll for more/);
});

test("a failed first page retries explicitly, then stops if the result is gone", async t => {
  const f = fixture(t);
  let calls = 0;
  f.api.getConsoleResultPage = async () => {
    if (++calls === 1) throw new ApiError("Unavailable", { status: 503 });
    throw new ApiError("Expired", { status: 410 });
  };
  await f.run();
  await f.scroll();
  assert.equal(calls, 1);
  assert.equal(f.errors.length, 1);
  f.button("Retry result page").click();
  await settle();
  assert.equal(calls, 2);
  assert.match(f.results.textContent, /run the query again/i);
  assert.equal(f.button("Retry result page"), undefined);
  assert.equal(f.submissions.length, 1);
});

test("an inactive first page keeps its error and retry off the successful result", async t => {
  const f = fixture(t, ["one", "other"]);
  f.api.getConsoleResultPage = async (_, execution, id) => {
    if (id === "other") throw new Error("Second page unavailable");
    return page(id);
  };
  await f.run();
  assert.deepEqual(f.errors, []);
  assert.deepEqual(f.rows(), ["one"]);
  assert.match(f.activity(), /^succeeded/);
  f.tab(1);
  assert.match(f.results.textContent, /Second page unavailable/);
  assert.match(f.activity(), /^failed/);
  assert.ok(f.button("Retry result page"));
});

test("hidden diagnostics close when notices clear or activity resets", async t => {
  const f = fixture(t);
  const notices = f.results.diagnostics.querySelector(".sql-query-notices");
  const activity = f.results.diagnostics.querySelector(".sql-query-activity");
  const receipt = f.api.getConsoleExecution;
  f.api.getConsoleExecution = async () => ({ ...await receipt(), notices: [{ message: "Notice" }] });
  await f.run();
  assert.equal(notices.hidden, false);
  notices.open = true;
  f.api.getConsoleExecution = receipt;
  await f.run();
  assert.equal(notices.hidden, true);
  assert.equal(notices.open, false);
  assert.equal(activity.hidden, false);
  activity.open = true;
  f.console.reset();
  assert.equal(activity.hidden, true);
  assert.equal(activity.open, false);
});

test("a late cursor failure stays with its tab while the other result keeps paging", async t => {
  const f = fixture(t, ["one", "other"]);
  await f.run();
  await f.scroll();
  f.tab(1);
  f.requests[0].reject(new ApiError("Result unavailable", { code: "console_result_replay_required" }));
  await settle();
  assert.deepEqual(f.errors, []);
  assert.deepEqual(f.rows(), ["other"]);
  assert.match(f.activity(), /^succeeded/);
  assert.match(f.progress(), /scroll for more/);
  await f.scroll();
  assert.equal(f.requests[1].cursor, "other-cursor");
  f.requests[1].resolve(page("last"));
  await settle();
  assert.deepEqual(f.rows(), ["other", "last"]);
  assert.match(f.activity(), /^succeeded/);
  f.tab(0);
  assert.match(f.activity(), /^failed/);
  await f.scroll();
  assert.equal(f.requests.length, 2);
  assert.match(f.progress(), /run the query again/i);
  assert.deepEqual(f.rows(), ["one"]);
});

test("a stale paging failure cannot alter a replacement workspace", async t => {
  const f = fixture(t);
  await f.run();
  await f.scroll();
  f.console.syncWorkspace(null);
  f.requests[0].reject(new Error("old request"));
  await settle();
  assert.deepEqual(f.errors, []);
  assert.match(f.results.textContent, /No workspace open/);
});

test("reset during paging releases the old operation without interrupting the next draft", async t => {
  const f = fixture(t);
  await f.run();
  await f.scroll();
  f.console.reset("SELECT 2");
  f.requests[0].reject(new Error("previous result"));
  await settle();
  assert.equal(f.runButton.disabled, false);
  assert.equal(f.draft.readOnly, false);
  assert.deepEqual(f.errors, []);
  assert.equal(f.draft.value, "SELECT 2");
});

test("a late reserved activity sample cannot replace a terminal receipt", async t => {
  const f = fixture(t);
  let respond;
  f.api.getConsoleActivity = () => new Promise(resolve => { respond = resolve; });
  await f.console.run();
  const status = f.polls.shift();
  void f.poll(); // A slow receipt lets the activity request start.
  await status.callback();
  respond({ phase: "reserved" });
  await settle();
  assert.match(f.activity(), /^succeeded/);

  const grid = f.results.querySelector("tbody");
  f.pin();
  assert.equal(f.results.querySelector("tbody"), grid);
});

test("a pending CSV poll cannot replace another query's rejection", async t => {
  const f = fixture(t, ["one"], { withQueries: true });
  const submit = f.api.createConsoleExecution;
  f.api.createConsoleExecution = async () => { throw new Error("Rejected"); };
  await f.console.run();
  f.console.addQuery();
  f.console.setDraft("SELECT 2");
  f.api.createConsoleExecution = submit;
  await f.run();

  let now = 0;
  t.mock.method(Date, "now", () => now);
  const activity = t.mock.fn(async () => ({ executionId: "execution", phase: "ready", cancellable: false }));
  f.api.getConsoleActivity = activity;
  f.exportCsv();
  await settle();
  const queued = f.polls[0].callback;
  f.queryTabs.querySelectorAll("[role]")[0].click();
  assert.match(f.activity(), /^failed/);
  now = 750;
  await queued(); // Exercise even a callback already queued when the query changed.
  assert.match(f.activity(), /^failed/);
  assert.match(f.results.diagnostics.textContent, /Rejected/);
  assert.equal(activity.mock.callCount(), 1);
});

test("a CSV monitoring timeout restores the selected result and releases Stop", async t => {
  const f = fixture(t, ["one", "other"]);
  f.api.getConsoleResultPage = async (_, execution, id) => {
    if (id === "other") throw new Error("Other result unavailable");
    return page(id);
  };
  await f.run();
  let now = 0;
  t.mock.method(Date, "now", () => now);
  f.api.getConsoleActivity = async () => ({ phase: "exporting", cancellable: true });
  f.exportCsv();
  await settle();
  assert.equal(f.runButton.hidden, true);
  f.tab(1);
  f.api.getConsoleActivity = async () => { throw new Error("Monitor offline"); };
  await f.poll();
  assert.match(f.activity(), /^exporting/);
  now = 15001;
  await f.poll();
  await settle();
  assert.equal(f.runButton.hidden, false);
  assert.match(f.activity(), /^failed/);
  assert.match(f.results.diagnostics.textContent, /Other result unavailable/);
});

test("Stop and the terminal poll create a single cancellation result", async t => {
  const f = fixture(t);
  const cancelled = { id: "execution", status: "cancelled" };
  f.api.cancelConsoleExecution = async () => cancelled;
  f.api.getConsoleExecution = async () => { await f.console.cancel(); return cancelled; };
  await f.run();
  assert.match(f.activity(), /^cancelled/);
  assert.equal(f.resultTabs.children.length, 1);
  assert.match(f.results.textContent, /Execution cancelled/);
});

test("a pinned success never supplies status for a rejected or disconnected run", async t => {
  const f = fixture(t);
  await f.run();
  f.pin();
  const submit = f.api.createConsoleExecution;
  f.api.createConsoleExecution = async () => { throw new Error("Rejected"); };
  await f.console.run();
  assert.match(f.results.textContent, /Query could not start/);
  assert.match(f.activity(), /^failed/);
  f.api.createConsoleExecution = submit;
  f.api.getConsoleExecution = async () => { throw new Error("Offline"); };
  await f.run();
  assert.ok(f.button("Reconnect to execution"));
  assert.match(f.activity(), /^unavailable/);
  f.console.reset();
});

test("a short first page advances without a scroll gesture", async t => {
  const f = fixture(t);
  f.results.scrollHeight = f.results.clientHeight;
  await f.run();
  await f.frame();
  assert.equal(f.requests.length, 1);
  f.requests[0].resolve(page("last"));
  await settle();
  assert.deepEqual(f.rows(), ["one", "last"]);
});

test("returning to a rejected query restores its failure alongside its pinned result", async t => {
  const f = fixture(t, ["one"], { withQueries: true });
  await f.run();
  f.pin();
  f.api.createConsoleExecution = async () => { throw new Error("Rejected"); };
  await f.console.run();
  f.console.addQuery();
  f.queryTabs.querySelectorAll("[role]")[0].click();
  assert.match(f.results.textContent, /Query could not start/);
  assert.match(f.activity(), /^failed/);
  f.tab(0);
  assert.deepEqual(f.rows(), ["one"]);
  assert.match(f.activity(), /^succeeded/);
  f.tab(1);
  assert.match(f.activity(), /^failed/);
});

test("retrying a short page resumes auto-paging without another scroll", async t => {
  const f = fixture(t);
  f.results.scrollHeight = f.results.clientHeight;
  await f.run();
  await f.frame();
  f.requests[0].reject(new Error("Offline"));
  await settle();
  f.button("Retry page").click();
  f.requests[1].resolve(page("two", "next"));
  await settle();
  await f.frame();
  assert.deepEqual(f.requests.map(request => request.cursor), ["one-cursor", "one-cursor", "next"]);
  f.requests[2].resolve(page("three"));
  await settle();
  assert.deepEqual(f.rows(), ["one", "two", "three"]);
});

test("closing a loading result restores the surviving tab's activity after completion", async t => {
  const f = fixture(t, ["one", "other"]);
  await f.run();
  await f.scroll();
  f.resultTabs.querySelectorAll("button").find(button => button.attributes["aria-label"] === "Close Result 1").click();
  f.requests[0].resolve(page("late"));
  await settle();
  assert.deepEqual(f.rows(), ["other"]);
  assert.match(f.activity(), /^succeeded/);
});

test("back-to-back result arrow keys follow the focused tab in the same frame", async t => {
  const f = fixture(t, ["one", "other"]);
  await f.run();
  const [first, second] = f.resultTabs.querySelectorAll("[role]");
  first.focus();
  for (const [key, target] of [["ArrowRight", second], ["ArrowLeft", first]]) {
    document.activeElement.dispatchEvent(Object.assign(new Event("keydown"), { key }));
    assert.equal(document.activeElement, target);
  }
  assert.deepEqual(f.rows(), ["one"]);
});

test("Run all fetches in order across tab changes, reuses grids and releases every result once", async t => {
  const f = fixture(t, ["one", "two", "three", "four"]);
  const first = [], closed = [];
  let finishSecond;
  const get = f.api.getConsoleResultPage;
  f.api.getConsoleResultPage = (...args) => {
    if (!args[3]) first.push(args[2]);
    if (args[2] === "two") return new Promise(resolve => { finishSecond = resolve; });
    return get(...args);
  };
  f.api.closeConsoleResult = async (_, execution, id) => closed.push(id);
  const run = f.run();
  await settle();
  const grid = f.results.querySelector("tbody");
  f.tab(2);
  assert.deepEqual(first, ["one", "two"]);
  finishSecond(page("two"));
  await run;
  assert.deepEqual(first, ["one", "two", "three", "four"]);
  f.tab(0);
  await f.scroll();
  f.tab(2);
  f.requests[0].resolve(page("last"));
  await settle();
  assert.deepEqual(f.rows(), ["three"]);
  f.tab(0);
  assert.equal(f.results.querySelector("tbody"), grid);
  assert.deepEqual(f.rows(), ["one", "last"]);
  f.console.reset();
  assert.deepEqual(closed, ["one", "two", "three", "four"]);
});

test("a burst of edits flushes the latest draft on hide and before leaving the workspace", t => {
  const f = fixture(t, ["one"], { withQueries: true });
  const saved = [];
  t.mock.method(f.storage, "set", (key, value) => saved.push([key, JSON.parse(value).queries[0].sql]));
  for (const sql of ["SELECT", "SELECT 2"]) {
    f.draft.value = sql;
    f.draft.dispatchEvent(new Event("input"));
  }
  assert.equal(f.polls.length, 1);
  document.hidden = true;
  document.dispatchEvent(new Event("visibilitychange"));
  f.draft.value = "SELECT 3";
  f.draft.dispatchEvent(new Event("input"));
  f.console.syncWorkspace(null);
  assert.deepEqual(saved, [["schemii.sql.queries.ws", "SELECT 2"], ["schemii.sql.queries.ws", "SELECT 3"]]);
  assert.equal(f.polls.length, 0);
});

test("hidden status checks resume once, back off and release the pending wait on Stop", async t => {
  const f = fixture(t);
  const running = { id: "execution", status: "running" };
  let checks = 0, stopped = false;
  f.api.getConsoleExecution = async () => {
    checks++;
    return stopped ? { ...running, status: "cancelled" } : running;
  };
  f.api.cancelConsoleExecution = async () => { stopped = true; return running; };
  await f.console.run();
  const initial = f.polls[0].delay;
  document.hidden = true;
  document.dispatchEvent(new Event("visibilitychange"));
  assert.equal(f.polls.length, 1);
  assert.ok(f.polls[0].delay > initial);
  document.hidden = false;
  document.dispatchEvent(new Event("visibilitychange"));
  assert.equal(f.polls.length, 1);
  assert.equal(f.polls[0].delay, 0);
  await f.poll();
  assert.ok(f.polls[0].delay > initial);
  const stale = f.polls[0].callback;
  await f.console.cancel();
  await stale();
  await settle();
  assert.equal(checks, 2);
  assert.equal(f.polls.length, 0);
  assert.match(f.activity(), /^cancelled/);
  assert.deepEqual(f.errors, []);
});

test("reconnecting to the same running status removes the failure without resubmitting", async t => {
  const f = fixture(t);
  const complete = f.api.getConsoleExecution;
  f.api.getConsoleExecution = async () => { throw new Error("offline"); };
  await f.run();
  const reconnect = f.button("Reconnect to execution");
  f.api.getConsoleExecution = async () => ({ id: "execution", status: "running" });
  reconnect.click();
  await settle();
  assert.match(f.results.textContent, /PostgreSQL is executing/);
  assert.match(f.toasts.at(-1), /Reconnected/);
  assert.equal(f.button("Reconnect to execution"), undefined);
  f.api.getConsoleExecution = complete;
  await f.poll();
  assert.deepEqual(f.rows(), ["one"]);
  assert.equal(f.submissions.length, 1);
});

async function copyFixture(t, fetch) {
  const f = fixture(t, [], { withWrite: true });
  const session = { id: "session", status: "open", transactionStatus: "idle" };
  f.api.createRawSession = async () => session;
  f.api.closeRawSession = t.mock.fn(async () => {});
  t.mock.method(globalThis, "fetch", fetch);
  f.write.writeModeToggleButton.click();
  f.console.setDraft("COPY foo FROM STDIN");
  const copy = f.draft.actions.querySelectorAll("button").find(b => b.attributes["aria-label"] === "COPY file");
  const closed = copy.onclick();
  await settle();
  const dialog = document.body.querySelector("dialog");
  dialog.querySelector("input").files = [new Blob(["1"])];
  return { f, session, copy, closed, dialog };
}

for (const outcome of ["intrans", undefined]) {
  test(`COPY protects ${outcome ?? "unconfirmed"} changes after a failed final session read`, async t => {
    const { f, session, closed, dialog } = await copyFixture(t, async (_, { method }) => {
      if (method === "POST") return Response.json({ id: "ticket" });
      if (method === "PUT") return Response.json({ id: "ticket", status: "succeeded", transactionStatus: outcome });
      throw new Error("Session read failed");
    });
    f.api.getRawSession = t.mock.fn(async () => ({ ...session, transactionStatus: "intrans" }));
    f.api.runRawSql = t.mock.fn(async () => {});
    await dialog.querySelector("button").onclick();
    assert.match(dialog.textContent, /Could not refresh session/);
    dialog.close();
    await closed;
    assert.equal(f.console.hasOpenTransaction(), true);

    if (!outcome) {
      await f.console.run();
      assert.equal(f.api.runRawSql.mock.callCount(), 0);
      assert.equal(f.api.getRawSession.mock.callCount(), 1);
    }
    assert.match(f.write.transactionStatus.textContent, /changes uncommitted/);
    f.write.writeModeToggleButton.click();
    assert.equal(f.api.closeRawSession.mock.callCount(), 0);
    assert.equal(f.confirmations[0].title, "Leave write session");
    await f.confirmations[0].callback();
    assert.deepEqual(f.api.closeRawSession.mock.calls[0].arguments, ["ws", "session"]);
  });
}

test("an unreachable COPY session can be disconnected only after confirming rollback", async t => {
  const { f, closed, dialog } = await copyFixture(t, async (_, { method }) => {
    if (method === "POST") return Response.json({ id: "ticket" });
    throw new Error("Connection lost");
  });
  await dialog.querySelector("button").onclick();
  dialog.close();
  await closed;
  f.api.getRawSession = t.mock.fn(async () => {
    throw new ApiError("Connection changed", { status: 409, code: "console_connection_changed" });
  });
  f.write.writeModeToggleButton.click();
  await settle();
  assert.equal(f.api.getRawSession.mock.callCount(), 1);
  assert.equal(f.console.hasOpenTransaction(), true);
  assert.equal(f.api.closeRawSession.mock.callCount(), 0);
  assert.equal(f.confirmations.length, 1);
  assert.match(f.confirmations[0].label, /roll back and disconnect/i);
  await f.confirmations[0].callback();
  assert.deepEqual(f.api.closeRawSession.mock.calls.map(call => call.arguments), [["ws", "session"]]);
  assert.equal(f.console.hasOpenTransaction(), false);
  assert.match(f.write.transactionStatus.textContent, /Read-only/);
});

test("COPY disconnect confirms only the latest open session with an unknown outcome", async t => {
  const { f, session, closed, dialog } = await copyFixture(t, async (_, { method }) => {
    if (method === "POST") return Response.json({ id: "ticket" });
    if (method === "PUT") throw new Error("Connection lost");
    return Response.json({ ...session, transactionStatus: "unknown" });
  });
  await dialog.querySelector("button").onclick();
  dialog.close();
  await closed;
  const check = async (status, transactionStatus) => {
    f.api.getRawSession = async () => ({ ...session, status, transactionStatus });
    f.write.writeModeToggleButton.click();
    await settle();
  };
  await check("open", "unknown");
  assert.equal(f.confirmations.length, 1);
  await check("running", "active");
  assert.equal(f.confirmations.length, 1);
  await f.confirmations[0].callback();
  assert.equal(f.api.closeRawSession.mock.callCount(), 0);
  await check("open", "unknown");
  assert.equal(f.confirmations.length, 2);
  assert.equal(f.api.closeRawSession.mock.callCount(), 0);
  await f.confirmations[1].callback();
  assert.deepEqual(f.api.closeRawSession.mock.calls.map(call => call.arguments), [["ws", "session"]]);
  assert.match(f.write.transactionStatus.textContent, /Read-only/);
});

test("Stop keeps COPY disabled until the raw session has settled", async t => {
  const calls = [];
  const { f, session, copy, closed, dialog } = await copyFixture(t, async (url, { method, signal }) => {
    calls.push(url.endsWith("/cancel") ? "cancel" : method);
    if (method === "POST") return Response.json({ id: "ticket" });
    if (method === "PUT") return new Promise((_, reject) => signal.addEventListener("abort", () => reject(signal.reason)));
    return Response.json({ ...session, status: "running", transactionStatus: "active" });
  });
  const [upload, download, stop, close] = dialog.querySelectorAll("button");
  const transfer = upload.onclick();
  await settle();
  await stop.onclick();
  await transfer;
  assert.equal(upload.disabled, true);
  assert.equal(download.disabled, true);
  assert.equal(close.disabled, false);
  assert.match(dialog.textContent, /check the transaction before another transfer/);
  await download.onclick();
  assert.deepEqual(calls, ["POST", "PUT", "cancel", "GET"]);
  close.onclick();
  await closed;
  assert.equal(f.console.hasOpenTransaction(), true);
  f.api.getRawSession = t.mock.fn(async () => session);
  await copy.onclick();
  assert.equal(f.api.getRawSession.mock.callCount(), 1);
  assert.equal(f.console.hasOpenTransaction(), false);
});
