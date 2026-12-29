import assert from "node:assert/strict";
import { test } from "node:test";
import { ApiError } from "#common/http.js";
import { guide as schemii } from "#common/quick-start-schemii.js";
import { guide as author, viewerGuide } from "#common/quick-start-schemer.js";
import { createWorkspacePicker } from "../src/schemii/schemii/web/assets/workspace-picker.js";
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
  const inspected = [];
  const workspace = { id: "a", name: "Orders", revision: 1, connectionId: "db" };
  const state = { workspaces: [workspace], connections: [connection], activeWorkspace: workspace, design: { revision: 15 } };
  const controller = createWorkspacePicker({
    state, api, openConnections() {}, openDialog: dialog => { dialog.open = true; }, loadConnections() {},
    snapshots: { refresh() {}, inspect(item) { inspected.push(item); } }, working: { refresh() {} }, navigationIssue, flushLayoutBeforeTransition: async () => true,
  });
  controller.openWorkspaces();
  controller.renderWorkspaceConnectionOptions({});
  return { get, state, controller, inspected };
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
  const { card, renderTest } = connectionCard({
    name: "Mercury", ownership: "schemii", canTest: true, sslMode: "disable",
  }, {});
  const test = card.querySelector("button");
  assert.equal(test.textContent, "Test");
  assert.match(card.querySelector("small").textContent, /^SSL disabled/);
  assert.equal(card.children[1].children.length, 1);
  test.focus();
  renderTest({ loading: true });
  assert.equal(test.getAttribute("aria-busy"), "true");
  assert.equal(card.querySelector("button"), document.activeElement);
  renderTest({ result: { database: "books", serverVersion: "17" } });
  assert.equal(card.querySelector("button"), document.activeElement);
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
