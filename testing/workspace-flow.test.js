import assert from "node:assert/strict";
import { test } from "node:test";
import { ApiError } from "#common/http.js";
import { guide as schemii } from "#common/quick-start-schemii.js";
import { guide as author, viewerGuide } from "#common/quick-start-schemer.js";
import { createWorkspacePicker } from "../src/schemii/schemii/web/assets/workspace-picker.js";
import { createConnectionManager } from "../src/schemii/schemii/web/assets/workspace-connections.js";
import { workspaceElements } from "../src/schemii/schemii/web/assets/workspace-elements.js";
import { sourceDescriptions } from "../src/schemii/schemii/web/assets/workspace-sources.js";
import { bindWorkingData } from "../src/schemii/schemii/web/assets/working-data.js";
import { savedDiagramRows } from "../src/schemii/schemii/web/assets/snapshot-workspaces.js";
import { workspaceStatus } from "../src/schemii/schemii/web/assets/workspace-toolbar.js";
import { connectionCard } from "../src/schemii/schemii/web/assets/connection-card.js";
import { editableField, workingRowError } from "../src/schemii/schemii/web/assets/working-fields.js";

// Small event targets let the real picker handle interleaved responses and
// uncommitted input without running an app or creating a workspace.
function controls(t) {
  class Control extends EventTarget {
    constructor(tag) { super(); this.tag = tag; }
    children = [];
    attributes = new Map();
    style = {};
    dataset = {};
    classList = { add() {}, remove() {}, toggle() {} };
    value = "";
    isConnected = true;
    get childElementCount() { return this.children.length; }
    close() { this.open = false; this.dispatchEvent(new Event("close")); }
    get ownerDocument() { return document; }
    get content() { return { firstElementChild: new Control("svg") }; }
    setAttribute(name, value) { this.attributes.set(name, value); }
    getAttribute(name) { return this.attributes.get(name) ?? null; }
    removeAttribute(name) { this.attributes.delete(name); }
    setCustomValidity(text) { this.validationMessage = text; }
    reportValidity() { return !this.validationMessage; }
    append(...nodes) { this.children.push(...nodes); }
    replaceChildren(...nodes) { this.children = nodes; }
    contains(node) { return this === node || this.children.some(c => c.contains?.(node)); }
    querySelector(selector) {
      for (const node of this.children) {
        if (node.tag === selector || "." + node.className === selector) return node;
        const child = node.querySelector?.(selector);
        if (child) return child;
      }
    }
    getBoundingClientRect() { return { left: 0, top: 100, bottom: 140, width: 240 }; }
    click() { this.dispatchEvent(new Event("click")); }
    focus() { document.activeElement = this; }
    select() {}
    before() {}
    closest() { return this.parent; }
    scrollIntoView() {}
  }
  const ids = new Map();
  const get = id => {
    if (!ids.has(id)) ids.set(id, new Control(id));
    return ids.get(id);
  };
  const view = Object.assign(new EventTarget(), { innerWidth: 390, innerHeight: 844 });
  const doc = Object.assign(new EventTarget(), {
    body: new Control("body"), getElementById: get, defaultView: view, querySelectorAll: () => [],
    createElement: tag => new Control(tag), createTextNode: text => text,
  });
  for (const [name, value] of Object.entries({
    Node: Control, document: doc, window: view, matchMedia: () => ({ matches: false }),
    Option: class extends Control { constructor(text, value) { super("option"); this.value = value; } },
  })) {
    const original = Object.getOwnPropertyDescriptor(globalThis, name);
    Object.defineProperty(globalThis, name, { configurable: true, value });
    t.after(() => original ? Object.defineProperty(globalThis, name, original) : delete globalThis[name]);
  }
  return get;
}

function picker(t, api, navigationIssue = () => null) {
  const get = controls(t);
  get("workspace-filter").parent = get("search");
  const connection = { id: "db", revision: 1, name: "Mercury", canInspect: true, available: true,
    mode: "server", backend: "postgresql", database: "books", host: "books.example", port: 5432 };
  const inspected = [], confirmations = [];
  const workspace = { id: "a", name: "Orders", revision: 1, connectionId: "db" };
  const state = { workspaces: [workspace], connections: [connection], activeWorkspace: workspace, design: { revision: 15 } };
  const controller = createWorkspacePicker({
    state, api, askConfirmation: request => confirmations.push(request), openConnections() {}, openDialog: dialog => { dialog.open = true; }, loadConnections() {},
    snapshots: { refresh() {}, inspect(item) { inspected.push(item); } }, working: { actions() {} }, navigationIssue, flushLayoutBeforeTransition: async () => true,
  });
  controller.openWorkspaces();
  controller.renderWorkspaceConnectionOptions({});
  return { get, state, controller, inspected, confirmations };
}

for (const source of ["local", "server"]) {
  test(`${source} workspace submission respects editor blocks before and after flushing layout`, async t => {
    let writes = 0, issue = "Unsaved table";
    const write = () => { writes++; };
    const { get, controller } = picker(t, {
      createWorkspace: write, openSchemaWorkspace: write,
      listConnectionNamespaces: async () => ({ connectionId: "db", connectionRevision: 1, namespaces: [{ name: "public" }] }),
    }, () => issue);
    (source === "local" ? get("workspace-local") : get("workspace-sources").querySelector("button")).click();
    await Promise.resolve();
    get("workspace-name").value = "Orders draft";
    for (const duringFlush of [false, true]) {
      if (duringFlush) issue = null;
      assert.equal(get("create-workspace-button").disabled, false);
      get("workspace-form").dispatchEvent(new Event("submit"));
      if (duringFlush) issue = "Saving";
      await Promise.resolve();
      assert.equal(writes, 0);
      assert.equal(get("workspace-form-status").textContent, issue);
      assert.equal(get("workspace-name").value, "Orders draft");
    }
  });
}

test("New workspace immediately offers each authorized source and keeps local creation usable through discovery failures", t => {
  const { get, controller, state, inspected } = picker(t, {});
  assert.equal(document.activeElement, get("new-workspace-title"));
  const file = { id: "file_one", mode: "read_only", generation: "9", backend: "sample", database: "notes",
    name: "Mercury", revision: 2, namespace: "library", available: true, canInspect: true };
  state.connections.push(file, { ...file, id: "file_two", canInspect: false, available: false });
  controller.renderWorkspaceConnectionOptions({});
  const list = get("workspace-sources");
  const [server, diagram, unavailable] = list.children.map(row => row.querySelector("button"));
  assert.equal(get("workspace-choices").hidden, false);
  assert.deepEqual(get("workspace-source-status").children, ["3 saved connections · 1 unavailable"]);
  assert.equal(get("create-workspace-button").disabled, true);
  assert.match(server.getAttribute("aria-label"), /Mercury, postgresql, books.example:5432 · books/);
  assert.match(diagram.getAttribute("aria-label"), /Mercury · file_one, sample, Read-only · library · Gen 9 · notes, Open snapshot diagram/);
  assert.equal(diagram.getAttribute("aria-haspopup"), "dialog");
  assert.equal(unavailable.disabled, true);
  assert.match(unavailable.getAttribute("aria-label"), /Mercury · file_two, sample, .*Unavailable/);
  unavailable.click();
  diagram.click();
  assert.deepEqual(inspected, [file]);
  controller.renderWorkspaceConnectionOptions({ loading: true });
  assert.ok(list.hidden);
  diagram.click();
  controller.renderWorkspaceConnectionOptions({ error: new Error("Disconnected") });
  assert.equal(get("workspace-source-status").querySelector("button").textContent, "Retry");
  get("workspace-local").click();
  assert.equal(document.activeElement, get("workspace-name"));
  get("workspace-name").value = "Draft";
  state.connections = [];
  controller.renderWorkspaceConnectionOptions({});
  get("workspace-back").click();
  assert.equal(document.activeElement, get("workspace-local"));
  assert.equal(get("workspace-manage-connections").hidden, false);
  assert.equal(get("workspace-name").value, "Draft");
  diagram.click();
  assert.deepEqual(inspected, [file]);
});

test("keyboard schema choice and Back keep focus and ignore late or revoked selections", async t => {
  const pending = [];
  const { get, controller, state } = picker(t, {
    listConnectionNamespaces: () => new Promise(resolve => pending.push(resolve)),
  });
  const server = get("workspace-sources").querySelector("button");
  const back = get("workspace-back");
  const input = get("workspace-namespace-picker").querySelector("input");
  const result = names => ({ connectionId: "db", connectionRevision: 1, namespaces: names.map(name => ({ name })) });
  server.click();
  assert.equal(document.activeElement, back);
  back.click();
  assert.equal(document.activeElement, server);
  server.click();
  pending[1](result(["public", "store"]));
  await Promise.resolve();
  input.dispatchEvent(new Event("focus"));
  for (const key of ["ArrowDown", "Enter"]) input.dispatchEvent(Object.assign(new Event("keydown"), { key }));
  assert.equal(input.value, "store");
  pending[0](result(["stale"]));
  await Promise.resolve();
  assert.equal(input.value, "store");
  state.connections = [];
  controller.renderWorkspaceConnectionOptions({});
  assert.equal(get("workspace-choices").hidden, false);
  assert.equal(get("create-workspace-button").disabled, true);
  assert.equal(input.value, "");
});

test("an unmatched schema cannot submit the default or last explicit selection", async t => {
  const opened = [];
  const { get, controller } = picker(t, {
    listConnectionNamespaces: async () => ({
      connectionId: "db", connectionRevision: 1, namespaces: [{ name: "public" }, { name: "bookstore" }],
    }),
    openSchemaWorkspace: async request => { opened.push(request.namespace); throw new Error("No write"); },
  });
  get("workspace-sources").querySelector("button").click();
  await Promise.resolve();
  const input = get("workspace-namespace-picker").querySelector("input");
  assert.equal(input.value, "public");
  const type = value => { input.value = value; input.dispatchEvent(new Event("input")); };
  for (const chosen of ["public", "bookstore"]) {
    type(chosen);
    input.dispatchEvent(new Event("change"));
    assert.equal(get("create-workspace-button").disabled, false);
    type("unknown_core_xyz");
    document.dispatchEvent(new Event("pointerdown"));
    input.dispatchEvent(new Event("change"));
    assert.equal(input.value, "unknown_core_xyz");
    assert.equal(input.validationMessage, "Choose a listed value for Schema.");
    // Returning to this tab refreshes discovery before the next submission.
    controller.renderWorkspaceConnectionOptions({ loading: true });
    controller.renderWorkspaceConnectionOptions({});
    await Promise.resolve();
    assert.equal(input.value, "unknown_core_xyz");
    assert.ok(input.validationMessage);
    assert.equal(get("create-workspace-button").disabled, true);
    get("workspace-form").dispatchEvent(new Event("submit"));
    await Promise.resolve();
    assert.deepEqual(opened, []);
  }
  type("bookstore");
  input.dispatchEvent(new Event("change"));
  get("workspace-form").dispatchEvent(new Event("submit"));
  await Promise.resolve();
  assert.deepEqual(opened, ["bookstore"]);
});

test("same-named saved schemas keep their server identity in search, actions and confirmation", t => {
  const { get, state, controller, confirmations } = picker(t, {});
  const list = get("workspaces-list").children[0];
  const filter = get("workspace-filter");
  for (const id of ["east", "west"]) {
    state.connections.push({ ...state.connections[0], id, name: "Warehouse", host: id + ".example", database: "sales" });
    controller.remember({ id, connectionId: id, name: "sales.public", database: "sales", namespace: "public", revision: 1 });
  }
  controller.renderWorkspaceConnectionOptions({});
  for (const host of ["east.example:5432", "west.example:5432"]) {
    filter.value = host;
    filter.dispatchEvent(new Event("input"));
    const matches = list.children.filter(row => !row.hidden);
    assert.equal(matches.length, 1);
    const row = matches[0];
    const buttons = row.querySelector(".workspace-actions").children;
    const source = "postgresql · Warehouse · " + host + " · sales.public";
    assert.equal(row.querySelector(".workspace-summary").children[1].textContent, source);
    for (const [index, action] of ["Open", "Rename", "Delete"].entries()) {
      assert.equal(buttons[index].getAttribute("aria-label"), action + " sales.public, " + source);
    }
    buttons[2].click();
    assert.ok(confirmations.pop().message.includes(source));
    buttons[1].click();
    assert.ok(row.querySelector("label").textContent.includes(source));
    row.querySelector("form").children[3].click();
  }
});

test("discovery keeps the rename draft and expanded retry details on the same nodes", async t => {
  const { get, controller } = picker(t, { listWorkspaces: async () => { throw new ApiError("Disconnected"); } });
  const list = get("workspaces-list");
  const summary = list.querySelector(".workspace-summary");
  assert.match(summary.children[2].textContent, /design revision 15/);
  assert.match(summary.children[3].textContent, /Workspace revision 1/);
  list.querySelector(".workspace-actions").children[1].click();
  const draft = list.querySelector("input");
  draft.value = "Unsaved";
  controller.renderWorkspaceConnectionOptions({});
  assert.match(list.querySelector("label").textContent, /Rename.*Orders/);
  assert.equal(list.querySelector("input"), document.activeElement);
  assert.equal(list.querySelector("input").value, "Unsaved");
  await controller.loadWorkspaces();
  const details = list.querySelector("details");
  details.open = true;
  details.querySelector("summary").focus();
  controller.renderWorkspaceConnectionOptions({});
  assert.equal(list.querySelector("details"), details);
  assert.equal(list.querySelector("summary"), document.activeElement);
  assert.ok(details.open);
});

test("testing updates the result in place and respects managed profile actions", t => {
  controls(t);
  const profile = { id: "shared", name: "Mercury", ownership: "schemii", mode: "server", database: "books",
    backend: "postgresql", available: true, canInspect: true, canTest: true, sslMode: "disable" };
  const { card, renderTest } = connectionCard(profile, { label: sourceDescriptions([profile]).get(profile.id) });
  const test = card.children[1].querySelector("button");
  assert.equal(test.textContent, "Test");
  assert.match(card.querySelector("span").children.at(-1).textContent, /^SSL disabled/);
  assert.equal(card.children[1].children.length, 1);
  test.focus();
  renderTest({ loading: true });
  assert.equal(test.getAttribute("aria-busy"), "true");
  assert.equal(card.children[1].querySelector("button"), document.activeElement);
  renderTest({ result: { database: "books", serverVersion: "17" } });
  assert.equal(card.children[1].querySelector("button"), document.activeElement);
  assert.match(card.querySelector(".connection-test").textContent, /Connected to books/);
  assert.equal(test.getAttribute("aria-busy"), null);
});

test("unsaved, failed and recovered layouts have distinct statuses", () => {
  const ready = { readiness: { ready: true, persistence: "durable" } };
  assert.deepEqual(workspaceStatus({ ...ready, layoutDirty: true }), ["loading", "Unsaved positions"]);
  assert.deepEqual(workspaceStatus({ ...ready, layoutConflict: true }), ["error", "Layout conflict"]);
  assert.deepEqual(workspaceStatus({ ...ready, layoutError: new Error() }), ["error", "Layout save failed"]);
  assert.deepEqual(workspaceStatus(ready), ["ready", "Ready · durable"]);
});

test("working edits keep oversized drafts and distinguish character and complete-row limits", t => {
  controls(t);
  const field = editableField("title", { storageClass: "text", value: "" }, { kind: "text" }, () => {});
  const input = field.querySelector("textarea");
  input.value = "z".repeat(65537);
  input.dispatchEvent(new Event("input"));
  assert.equal(input.value.length, 65537);
  assert.match(input.validationMessage, /title.*65,536 characters/);
  input.value = "🌍".repeat(16382);
  input.dispatchEvent(new Event("input"));
  assert.equal(input.validationMessage, "");
  const row = { columns: ["id", "title"], row: [{ storageClass: "integer", value: "1" }, null] };
  const text = { storageClass: "text", value: input.value };
  const changes = new Map([["title", text]]);
  assert.equal(workingRowError(row, changes), "");
  text.value += "x";
  assert.match(workingRowError(row, changes), /65,536 bytes/);
});

test("viewer scenes show only shared report actions and every guide target exists", () => {
  for (const step of viewerGuide.steps) {
    assert.doesNotMatch(step.scene, /Create dashboard|Add tile|Choose filters|Edit tile|Show tile SQL/);
  }
  assert.match(viewerGuide.steps[1].scene, /Apply filters/);
  assert.match(viewerGuide.steps[2].text, /drill-through access/);
  assert.match(author.steps[0].scene, /Create dashboard/);
  assert.match(schemii.steps[1].text, /PostgreSQL.*example.*Schema.*Open schema/);
  for (const { steps } of [schemii, author, viewerGuide]) for (const step of steps) {
    for (const action of step.actions) {
      assert.ok(step.scene.includes(`data-quick-start-target="${action.target}"`), action.target);
    }
  }
});

test("Connections opens the chosen source through the workspace picker with one discovery and no file management writes", async t => {
  const get = controls(t);
  get("workspace-filter").parent = get("search");
  const state = { connections: [], workspaces: [] };
  const server = { id: "db", name: "Books", revision: 4, mode: "server", database: "sales", host: "books.example",
    username: "private_user", backend: "example_server", available: true, canInspect: true, canTest: true, ownership: "user" };
  const snapshot = { id: "file_one", name: "Books", revision: 8, mode: "read_only", database: "catalog", namespace: "main",
    generation: "6", backend: "example", available: true, canInspect: true };
  const copy = { ...snapshot, id: "work_one", mode: "read_write", backend: "sqlite", actorId: "alex", canBrowse: true, generation: null };
  const profiles = [server, snapshot, copy, { ...snapshot, id: "file_two", canInspect: false, available: false }];
  const discoveries = [], inventories = [], inspections = [], namespaces = [];
  const api = {
    async discoverConnections() {
      const discovery = { actorId: "alex", connections: profiles.map(profile => ({ ...profile })) };
      discoveries.push(discovery);
      return discovery;
    },
    async listConnectionNamespaces(id) {
      namespaces.push(id);
      return { connectionId: id, connectionRevision: 4, namespaces: [{ name: "public" }] };
    },
  };
  const elements = workspaceElements();
  const openDialog = dialog => { dialog.open = true; };
  const working = bindWorkingData({ openDialog });
  const picker = createWorkspacePicker({
    api, state, working, openDialog, openConnections() {}, loadConnections: () => manager.loadConnections(),
    snapshots: { refresh(discovery) { inventories.push(discovery); }, inspect(item) { inspections.push(item); } },
  });
  const manager = createConnectionManager({
    api, state, elements, working, openDialog, openWorkspaces: picker.openWorkspaces,
    stateCard: () => get("loading"), connectionById: id => state.connections.find(item => item.id === id),
    renderWorkspaceConnectionOptions: picker.renderWorkspaceConnectionOptions, renderSqlTarget() {},
  });
  t.after(manager.destroy);
  const pending = manager.loadConnections();
  manager.openConnections();
  await pending;
  assert.equal(elements.connectionsCount.textContent, "4 connections");
  const [schema, diagram, rows, offline] = elements.connectionsList.children;
  assert.match(schema.querySelector("button").getAttribute("aria-label"), /^Books, example_server, books.example · sales, Choose schema$/);
  assert.deepEqual(schema.children[1].children.map(control => control.getAttribute("aria-label").split(" ")[0]), ["Test", "Edit", "Delete"]);
  assert.match(diagram.querySelector("button").getAttribute("aria-label"), /file_one, example, Read-only.*Gen 6/);
  assert.equal(diagram.children.length, 1);
  assert.equal(rows.children.length, 2);
  assert.match(rows.children[1].querySelector("button").getAttribute("aria-label"), /^Browse rows in Books, sqlite, Working copy.*Read only/);
  assert.equal(offline.querySelector("button").disabled, true);
  assert.equal(offline.children.length, 1);
  offline.querySelector("button").click();
  assert.ok(elements.connectionsDialog.open);
  schema.querySelector("button").click();
  await Promise.resolve();
  assert.equal(elements.connectionsDialog.open, false);
  assert.equal(discoveries.length, 1);
  assert.deepEqual(inventories, [discoveries[0]]);
  assert.deepEqual(namespaces, ["db"]);
  assert.equal(get("workspace-namespace-picker").querySelector("input").value, "public");
  assert.equal(document.activeElement, get("workspace-back"));
  get("workspace-back").click();
  assert.equal(document.activeElement, get("workspace-sources").querySelector("button"));
  get("workspaces-dialog").close();
  manager.openConnections();
  diagram.querySelector("button").click();
  await Promise.resolve();
  diagram.querySelector("button").click();
  assert.deepEqual(inspections, []);
  elements.connectionsList.children[1].querySelector("button").click();
  assert.deepEqual(inspections, [state.connections[1]]);
  assert.equal(discoveries.length, 2);
  assert.equal(inventories.length, 1);
});

test("Saved designs searches diagrams independently, preserves a rename and never exposes revoked metadata", t => {
  const { get, controller } = picker(t, {});
  const list = get("workspaces-list");
  list.querySelector(".workspace-actions").children[1].click();
  const draft = list.querySelector("input");
  draft.value = "Keep me";
  const saved = { id: "sw_one", name: "Archive", revision: 1, mode: "read_only", database: "catalog", namespace: "sales",
    backend: "other", connectionRevision: 3, connectionId: "file_one", access: "granted", fingerprint: "schema", generation: "6" };
  const revoked = { id: "sw_old", name: "Hide me", access: "revoked", revision: 2 };
  const opened = [];
  const entries = savedDiagramRows({ workspaces: [saved, { ...saved, id: "sw_two" }, revoked] }, item => opened.push(item));
  controller.renderDiagrams({ entries, busy: false, message: "Live sources unavailable" });
  assert.equal(get("workspaces-count").textContent, "(4)");
  assert.equal(list.querySelector("input"), draft);
  assert.equal(draft.value, "Keep me");
  assert.equal(draft, document.activeElement);
  const retry = list.querySelector("p").querySelector("button");
  assert.equal(retry.textContent, "Reload diagrams");
  retry.click();
  assert.equal(list.querySelector("input"), draft);
  const labels = entries.map(({ card }) => card.querySelector("button").getAttribute("aria-label"));
  assert.match(labels[0], /^Open saved diagram Archive · sw_one, other · Read-only · sales · Gen 6/);
  assert.notEqual(labels[0], labels[1]);
  assert.equal(labels[2], "Delete revoked diagram sw_old");
  assert.doesNotMatch(entries[2].text, /Hide me/);
  assert.ok(entries[2].card.querySelector("button").disabled);
  get("workspace-filter").value = "other";
  get("workspace-filter").dispatchEvent(new Event("input"));
  assert.equal(entries[0].card.hidden, false);
  assert.equal(entries[2].card.hidden, true);
  entries[0].card.querySelector("button").click();
  assert.deepEqual(opened, [saved]);
});

test("a working source shows only its current actor's permitted row and save recovery actions", async t => {
  const get = controls(t);
  const working = bindWorkingData({ openDialog: dialog => { dialog.open = true; } });
  const copy = { id: "work_notes", actorId: "reader", backend: "sqlite", revision: 4, mode: "read_write",
    name: "Notes", namespace: "main", database: "notes", canCheckOutcome: true, canBrowse: false };
  const label = sourceDescriptions([copy]).get(copy.id);
  const pending = { operationId: "latest", revision: 4, table: "notes", key: { storageClass: "integer", value: "1" } };
  const store = {
    "schemii.working.reader.work_notes.latest": JSON.stringify(pending),
    "schemii.working.reader.work_notes.old": JSON.stringify({ ...pending, revision: 3, operationId: "old" }),
    "schemii.working.other.work_notes.latest": JSON.stringify(pending),
    getItem(key) { return this[key]; },
  };
  const storage = Object.getOwnPropertyDescriptor(globalThis, "localStorage");
  Object.defineProperty(globalThis, "localStorage", { configurable: true, value: store });
  t.after(() => storage ? Object.defineProperty(globalThis, "localStorage", storage) : delete globalThis.localStorage);
  const requests = [];
  t.mock.method(globalThis, "fetch", async (url, { body }) => {
    requests.push([url, JSON.parse(body)]);
    if (url.endsWith("/catalog")) return Response.json({ tables: [], allowRowUpdates: false });
    return Response.json({ operationId: "latest", outcome: "uncertain" });
  });
  assert.equal(working.actions({ ...copy, actorId: null }, label), null);
  assert.equal(working.actions({ ...copy, canCheckOutcome: false }, label), null);
  const actions = working.actions(copy, label);
  assert.equal(actions.children[0].childElementCount, 1);
  const check = actions.querySelector("button");
  assert.match(check.getAttribute("aria-label"), /^Check outcome of save latest in Notes, sqlite/);
  check.click();
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(get("working-dialog").open, true);
  assert.deepEqual(requests, [["/api/v1/schemii/working-copies/work_notes/status", { actorId: "reader", revision: 4, operationId: "latest" }]]);
  assert.equal(get("working-status").dataset.outcome, "uncertain");
  get("working-back").click();
  assert.equal(working.isOpen, false);
  const current = { ...copy, available: true, canBrowse: true, allowRowUpdates: true };
  const live = working.actions(current, label);
  live.querySelector("button").click();
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(working.isOpen, true);
  assert.deepEqual(requests.slice(1), [["/api/v1/schemii/working-copies/work_notes/catalog", { actorId: "reader", revision: 4 }]]);
  assert.match(get("working-status").children[0], /no tables/);
  assert.equal(current.allowRowUpdates, true);
  assert.equal(get("working-access").textContent, "sqlite · Read only");
});
