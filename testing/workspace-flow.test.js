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

function picker(t, api, source = "detached", navigationIssue = () => null) {
  const get = controls(t);
  get("workspace-filter").parent = get("search");
  get("workspace-form").elements = { source: { value: source } };
  const connection = { id: "db", revision: 1, name: "Mercury", canInspect: true };
  const workspace = { id: "a", name: "Orders", revision: 1, connectionId: "db" };
  const state = { workspaces: [workspace], connections: [connection], activeWorkspace: workspace, design: { revision: 15 } };
  const controller = createWorkspacePicker({
    state, api, openConnections() {}, openDialog: dialog => { dialog.open = true; }, loadConnections() {},
    snapshots: { refresh() {} }, working: { refresh() {} }, navigationIssue, flushLayoutBeforeTransition: async () => true,
  });
  controller.openWorkspaces();
  return { get, state, controller };
}

for (const source of ["detached", "postgres"]) {
  test(`${source} workspace submission respects editor blocks before and after flushing layout`, async t => {
    let writes = 0, issue = "Unsaved table";
    const write = () => { writes++; };
    const { get, controller } = picker(t, {
      createWorkspace: write, openPostgresWorkspace: write,
      listConnectionNamespaces: async () => ({ connectionId: "db", connectionRevision: 1, namespaces: [{ name: "public" }] }),
    }, source, () => issue);
    controller.renderWorkspaceConnectionOptions({});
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

test("an unmatched schema cannot submit the default or last explicit selection", async t => {
  const opened = [];
  const { get, controller } = picker(t, {
    listConnectionNamespaces: async () => ({
      connectionId: "db", connectionRevision: 1, namespaces: [{ name: "public" }, { name: "bookstore" }],
    }),
    openPostgresWorkspace: async request => { opened.push(request.namespace); throw new Error("No write"); },
  }, "postgres");
  controller.renderWorkspaceConnectionOptions({});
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
    assert.equal(input.validationMessage, "Choose a listed value for PostgreSQL schema.");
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
