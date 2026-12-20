import assert from "node:assert/strict";
import test from "node:test";
import { readFileSync } from "node:fs";
import { columnBadgeDescriptors } from "../../src/schemii/schemii/web/assets/canvas.js";
import { canBrowseSnapshotTable, renderSnapshotObject, snapshotDiagram } from "../../src/schemii/schemii/web/assets/snapshot-diagram.js";
import { bindSnapshotWorkspaces } from "../../src/schemii/schemii/web/assets/snapshot-workspaces.js";

const parent = 'Parent."odd".' + "长".repeat(350);
const child = "order.detail";
const column = (name, position = 0, hidden = 0) => ({
  name, cid: 0, primary_key_position: position, hidden, declared_type: "", affinity: "BLOB",
  default_sql: null, not_null: false,
});
const key = {
  id: 0, source_columns: ["a", "B"], target_table: parent.toLowerCase(), target_columns: null,
  on_update: "NO ACTION", on_delete: "CASCADE", match: "NONE",
};
const object = {
  kind: "table", name: child, strict: true, without_rowid: false, columns: [
    column("A", 0, 2), { ...column("b", 0, 3), declared_type: "timestamp with time zone", default_sql: "'<script>'" },
    column(" hidden ", 0, 1),
  ], foreign_keys: [key], indexes: ["u", "partial", "expression"], warnings: ["Protected constraint"],
  sql: 'CREATE TABLE "order.detail" ("A", "b" DEFAULT \'<script>\')',
};
const term = { key: true, name: "A", seqno: 0, cid: 0, descending: false, collation: "BINARY" };
const auxiliary = { ...term, name: null, cid: -1, key: false };
const index = { kind: "index", name: "u", table_name: child,
  index: { unique: true, partial: false, origin: "u", terms: [term, auxiliary] } };
const expression = { ...index, name: "expression", index: { ...index.index, terms: [term, { ...term, cid: -2, name: null }] } };
const catalog = {
  version: 1, namespace: "main", fingerprint: "finger", warnings: ["Unsupported features"],
  objects: [
    { kind: "table", name: parent, columns: [column("x.y", 2), column("Y", 1)] },
    object, { kind: "view", name: "display", columns: null, sql: "CREATE VIEW display AS SELECT 1" },
    { kind: "trigger", name: child, table_name: child, sql: "CREATE TRIGGER protected" },
    index, expression, { ...index, name: "partial", index: { ...index.index, partial: true } },
  ],
};

test("mixed SQLite catalogs keep exact names, declaration spelling and key semantics without editing the native input", () => {
  const original = structuredClone(catalog);
  const diagram = snapshotDiagram(catalog);
  assert.deepEqual(diagram.tables.map(t => t.name), [parent, child, "display"]);
  assert.deepEqual(diagram.tables[0].primaryKey.columns, ["Y", "x.y"]);
  assert.deepEqual(diagram.tables[1].uniqueConstraints, [{ name: "u", columns: ["A"] }]);
  assert.equal(columnBadgeDescriptors(diagram.tables[1], null, "A")[0].kind, "unique");
  assert.equal(diagram.tables[1].columns[0].displayType, "No declared type");
  assert.equal(diagram.tables[1].columns[1].displayType, "timestamp with time zone");
  assert.equal(diagram.tables[1].columns[2].name, " hidden ");
  assert.match(diagram.tables[2].columnSummary, /View · Columns unavailable/);
  assert.deepEqual(diagram.relationships, [{
    name: "FK 0", sourceNamespace: "main", targetNamespace: "main", sourceTable: child, targetTable: parent,
    sourceColumns: ["A", "b"], targetColumns: ["Y", "x.y"],
  }]);
  assert.equal(new Set(diagram.objects.map(entry => entry.id)).size, catalog.objects.length);
  assert.deepEqual(catalog, original);
});

test("explicit targets preserve column order and only fold ASCII case when resolving names", () => {
  const diagram = snapshotDiagram({ ...catalog, objects: [
    { ...object, foreign_keys: [
      { ...key, target_table: "X.Ö", target_columns: ["B", "a"] }, { ...key, id: 1, target_table: "x.ö" },
    ] }, { ...object, name: "x.Ö", foreign_keys: [] },
  ] });
  assert.equal(diagram.relationships[0].targetTable, "x.Ö");
  assert.deepEqual(diagram.relationships[0].targetColumns, ["b", "A"]);
  assert.equal(diagram.relationships.length, 1);
  assert.equal(diagram.objects[0].object.foreign_keys[1].target_table, "x.ö");
});

test("unresolved keys stay inspectable with warnings and never route to the first available column", t => {
  const get = fixture(t);
  const source = { ...object, foreign_keys: [
    key,
    { ...key, id: 1, target_table: "missing" },
    { ...key, id: 2, target_table: "no_pk" },
    { ...key, id: 3, target_columns: ["Y", "no_such_column"] },
    { ...key, id: 4, source_columns: ["missing_source", "B"] },
    { ...key, id: 5, source_columns: ["A"] },
    { ...key, id: 6, target_table: "display", target_columns: ["x", "y"] },
    { ...key, id: 7, target_table: "unavailable", target_columns: ["x", "y"] },
  ] };
  const native = { ...catalog, objects: [source, catalog.objects[0],
    { kind: "table", name: "no_pk", columns: [column("x"), column("y")] },
    { kind: "view", name: "display", columns: [column("x"), column("y")] },
    { kind: "table", name: "unavailable", columns: null },
  ] };
  const original = structuredClone(native);
  const projection = snapshotDiagram(native);
  assert.deepEqual(projection.relationships.map(edge => edge.name), ["FK 0"]);
  assert.deepEqual(projection.relationships[0].targetColumns, ["Y", "x.y"]);
  assert.deepEqual(native, original);
  const details = get("snapshot-details");
  renderSnapshotObject(details, projection.objects[0].object);
  const text = details.textContent;
  assert.match(text, /Protected constraint/);
  for (let id = 1; id <= 7; id++) assert.ok(text.includes(`Foreign key ${id} is not drawn`));
  assert.doesNotMatch(text, /Foreign key 0 is not drawn/);
  for (const name of ["missing_source", "no_such_column", "no_pk", "Implicit primary key"]) assert.ok(text.includes(name));
  assert.equal(details.querySelectorAll("pre")[0].textContent, object.sql);
});

test("quoted empty identifiers, dots and whitespace remain valid explicit endpoints without a primary key", () => {
  const source = { ...object, foreign_keys: [{ ...key, target_table: "", target_columns: ["", " a.b "] }] };
  const diagram = snapshotDiagram({ ...catalog, objects: [
    source, { kind: "table", name: "", columns: [column(""), column(" A.b ")] },
  ] });
  assert.equal(diagram.relationships.length, 1);
  assert.equal(diagram.relationships[0].targetTable, "");
  assert.deepEqual(diagram.relationships[0].targetColumns, ["", " A.b "]);
});

// A small event/DOM surface for the real shared canvas, explorer and dock.
// No browser, application, storage or network access is involved.
class TestNode extends EventTarget {
  constructor(tag, ownerDocument) {
    super();
    this.ownerDocument = ownerDocument;
    this.tag = tag;
    this.children = [];
    this.attributes = {};
    this.dataset = {};
    this.style = { setProperty() {} };
    this.classList = { toggle() {}, add() {}, remove() {} };
    this.offsetWidth = 302;
    this.clientWidth = 900;
    this.clientHeight = 600;
    this.value = "";
    this.text = "";
    if (tag === "template") this.content = { firstElementChild: new TestNode("svg", ownerDocument) };
  }
  setAttribute(key, value) { this.attributes[key] = String(value); }
  removeAttribute(key) { delete this.attributes[key]; }
  get childElementCount() { return this.children.length; }
  get lastElementChild() { return this.children.at(-1); }
  append(...items) { for (const item of items) this.children.push(...(item.tag === "fragment" ? item.children : [item])); }
  replaceChildren(...items) { this.children = []; this.text = ""; this.append(...items); }
  get textContent() { return this.text + this.children.map(child => child.textContent).join(""); }
  set textContent(text) { this.replaceChildren(); this.text = String(text); }
  querySelectorAll(selector) {
    return this.children.flatMap(node => [...(node.tag === selector ? [node] : []), ...node.querySelectorAll(selector)]);
  }
  querySelector(selector) {
    return selector.startsWith("#") ? this.ownerDocument.getElementById(selector.slice(1)) : this.querySelectorAll(selector)[0];
  }
  closest() { return this.ownerDocument.getElementById("snapshot-dialog"); }
  contains() { return false; }
  focus() { this.ownerDocument.activeElement = this; }
  getBoundingClientRect() { return { top: 0, left: 0, width: this.clientWidth, height: this.clientHeight }; }
  scrollIntoView() {}
  click() { if (!this.disabled) this.dispatchEvent(new Event("click")); }
  close() { this.open = false; this.dispatchEvent(new Event("close")); }
}

function fixture(t) {
  const nodes = new Map();
  const document = Object.assign(new EventTarget(), {
    createElement: tag => new TestNode(tag, document),
    createElementNS: (_, tag) => document.createElement(tag),
    createDocumentFragment: () => document.createElement("fragment"),
    getElementById: id => nodes.get(id),
  });
  const html = readFileSync("src/schemii/schemii/web/index.html", "utf8");
  for (const [, tag, id] of html.matchAll(/<(\w+) [^>]*?\bid="([^"]+)"/g)) nodes.set(id, document.createElement(tag));
  const window = Object.assign(new EventTarget(), { matchMedia: () => Object.assign(new EventTarget(), { matches: false }) });
  t.after(() => {
    const dialog = nodes.get("snapshot-dialog");
    if (dialog.open) dialog.close();
  });
  for (const [key, value] of Object.entries({ document, window })) {
    const original = Object.getOwnPropertyDescriptor(globalThis, key);
    globalThis[key] = value;
    t.after(() => { if (original) Object.defineProperty(globalThis, key, original); else delete globalThis[key]; });
  }
  return document.getElementById;
}

test("native inspector renders protected SQL as text with source flags, auxiliary and expression terms, and unavailable collections", t => {
  const get = fixture(t);
  const details = get("snapshot-details");
  renderSnapshotObject(details, object);
  for (const text of ["Generated · stored", "Generated · virtual", "Hidden", "Implicit primary key",
    "Protected constraint", "NOT NULL flagNo", "'<script>'", "CASCADE", "BLOB"]) assert.ok(details.textContent.includes(text));
  assert.equal(details.querySelectorAll("pre")[0].textContent, object.sql);
  assert.equal(details.querySelectorAll("script").length, 0);
  renderSnapshotObject(details, { ...object, foreign_keys: [], indexes: null });
  assert.match(details.textContent, /Foreign keysNoneIndexesUnavailable/);
  renderSnapshotObject(details, index);
  assert.match(details.textContent, /Auxiliary/);
  renderSnapshotObject(details, expression);
  assert.match(details.textContent, /Expression/);
  renderSnapshotObject(details, catalog.objects[3]);
  assert.match(details.textContent, /CREATE TRIGGER protected/);
});

const settle = () => new Promise(resolve => setImmediate(resolve));

for (const [outcome, response, retry] of [
  ["position limit", () => Response.json({ error: { code: "workspace_limit_reached" } }, { status: 409 }), true],
  ["revision conflict", () => Response.json({ error: { code: "workspace_conflict" } }, { status: 409 }), false],
  ["unreadable success", () => new Response("{", { status: 200 }), false],
]) {
  test(`layout save keeps moved cards after ${outcome} and only retries a confirmed rejection`, async t => {
    const get = fixture(t);
    const workspace = { id: "saved_1", revision: 4, name: "Library", connectionId: "sqlite_a", connectionRevision: 3,
      generation: "10", fingerprint: catalog.fingerprint, access: "granted" };
    const writes = [];
    t.mock.method(globalThis, "fetch", async (path, options) => {
      if (path.endsWith("snapshot-workspaces")) return Response.json({ enabled: true, profiles: [], workspaces: [workspace] });
      if (options.method !== "PUT") return Response.json({ workspace, catalog, tables: [{ name: child, x: 10, y: 11 }] });
      writes.push(JSON.parse(options.body));
      if (writes.length === 1) return response();
      return Response.json({ workspace: { ...workspace, revision: 5 }, catalog, tables: writes[1].tables });
    });
    const manager = bindSnapshotWorkspaces({ openDialog(dialog) { dialog.open = true; } });
    await manager.refresh();
    get("open-snapshots").click();
    await settle();
    get("snapshot-list").querySelectorAll("button")[0].click();
    await settle();
    const card = get("snapshot-cards").children[1];
    card.dispatchEvent(Object.assign(new Event("keydown"), { key: "ArrowRight" }));
    const save = get("snapshot-save");
    save.click();
    await settle();
    assert.equal(manager.hasDraft, true);
    assert.equal(get("snapshot-cards").children[1], card);
    assert.equal(writes.length, 1);
    assert.equal(writes[0].expectedRevision, 4);
    assert.deepEqual(writes[0].tables[1], { name: child, x: 18, y: 11 });
    assert.equal(save.disabled, !retry);
    assert.match(get("snapshot-status").textContent, retry ? /limit.*try again/i : /Reopen/);
    save.click();
    await settle();
    assert.equal(writes.length, retry ? 2 : 1);
    if (retry) assert.deepEqual(writes[1], writes[0]);
    assert.equal(manager.hasDraft, !retry);
  });
}

for (const event of ["schemii:sessionchange", "schemii:logout"]) {
  test(`${event} clears a dirty diagram and pending protected request even if the page stays open`, async t => {
    const get = fixture(t);
    const workspace = { id: "saved_1", revision: 4, name: "Library", connectionId: "sqlite_a", connectionRevision: 3,
      generation: "10", fingerprint: catalog.fingerprint, access: "granted" };
    const data = { workspace, tables: [], catalog };
    let pending, signal, confirmations = 0, requests = 0;
    t.mock.method(globalThis, "fetch", async (path, options) => {
      requests++;
      if (path.endsWith("snapshot-workspaces")) return Response.json({ enabled: true, profiles: [], workspaces: [workspace] });
      if (options.method === "PUT") {
        signal = options.signal;
        return new Promise(resolve => { pending = resolve; });
      }
      return Response.json(data);
    });
    const manager = bindSnapshotWorkspaces({
      openDialog(dialog) { dialog.open = true; }, askConfirmation() { confirmations++; },
    });
    get("workspaces-dialog").open = true;
    await manager.refresh();
    get("open-snapshots").click();
    await settle();
    get("snapshot-list").querySelectorAll("button")[0].click();
    await settle();
    get("snapshot-table-search").value = child;
    get("snapshot-cards").children[1].dispatchEvent(Object.assign(new Event("keydown"), { key: "ArrowRight" }));
    assert.ok(get("snapshot-details").textContent.includes(object.sql));
    assert.equal(manager.hasDraft, true);
    get("snapshot-save").click();
    const before = requests;
    t.after(() => pending?.(Response.json(data)));
    assert.equal(signal.aborted, false);
    window.dispatchEvent(new Event(event));
    assert.equal(manager.hasDraft, false);
    assert.equal(manager.isOpen, false);
    assert.equal(signal.aborted, true);
    assert.equal(confirmations, 0);
    assert.equal(get("snapshot-table-search").value, "");
    for (const id of ["snapshot-details", "snapshot-object", "snapshot-kind", "snapshot-lines", "snapshot-cards"]) {
      assert.equal(get(id).textContent, "");
      assert.equal(get(id).childElementCount, 0);
    }
    pending(Response.json(data));
    get("snapshot-dialog").dispatchEvent(new Event("close"));
    document.dispatchEvent(new Event("visibilitychange"));
    await manager.refresh();
    get("open-snapshots").click();
    await settle();
    assert.equal(requests, before);
    assert.equal(get("open-snapshots").hidden, true);
    assert.equal(get("snapshot-cards").childElementCount, 0);
    for (const id of ["snapshot-title", "snapshot-list", "snapshot-table-matches", "snapshot-details"]) {
      assert.doesNotMatch(get(id).textContent, /Library|order.detail|CREATE TABLE/);
    }
  });
}

test("session loss dismisses only a snapshot-owned confirmation and invalidates its callback", async t => {
  const get = fixture(t);
  const item = { id: "saved_1", revision: 4, access: "revoked" };
  const confirm = get("confirm-dialog");
  const message = get("confirm-message");
  let callback;
  const fetch = t.mock.method(globalThis, "fetch", async () => Response.json({
    enabled: false, profiles: [], workspaces: [item],
  }));
  const manager = bindSnapshotWorkspaces({
    openDialog(dialog) { dialog.open = true; },
    askConfirmation(options) {
      confirm.open = true;
      message.textContent = options.message;
      callback = options.callback;
    },
  });
  await manager.refresh();
  get("open-snapshots").click();
  await settle();
  get("snapshot-list").querySelectorAll("button")[0].click();
  assert.match(message.textContent, /saved_1/);
  window.dispatchEvent(new Event("schemii:sessionchange"));
  assert.equal(confirm.open, false);
  assert.equal(message.textContent, "");
  assert.equal(get("snapshot-list").childElementCount, 0);
  message.textContent = "Unrelated confirmation";
  confirm.open = true;
  window.dispatchEvent(new Event("schemii:logout"));
  await callback();
  assert.equal(fetch.mock.callCount(), 2);
  assert.equal(confirm.open, true);
  assert.equal(message.textContent, "Unrelated confirmation");
});

test("real dialog bindings restore exact layouts, draw identity-like names, move cards by keyboard, gate exit and erase revoked details", async t => {
  const get = fixture(t);
  const summary = { id: "saved_1", revision: 4, name: "Library", connectionId: "sqlite_a", connectionRevision: 3,
    generation: "10", fingerprint: catalog.fingerprint, access: "granted" };
  const collision = "catalog-table:main:order.detail";
  const data = { ...catalog, objects: [...catalog.objects, { ...object, name: collision,
    foreign_keys: [{ ...key, target_table: child, target_columns: ["A", "b"] }] }] };
  let tables = [{ name: child, x: 10, y: 11 }, { name: collision, x: 600, y: 11 }];
  let enabled = false, revoked = false, discard = null;
  const bodies = [];
  t.mock.method(globalThis, "fetch", async (path, options) => {
    if (path.endsWith("snapshot-workspaces")) {
      return Response.json({ enabled, profiles: [], workspaces: revoked ? [{ id: summary.id, revision: 5, access: "revoked" }] : [summary] });
    }
    if (options.method === "PUT") {
      bodies.push(JSON.parse(options.body));
      tables = bodies.at(-1).tables;
      summary.revision++;
    }
    return Response.json({ workspace: summary, catalog: data, tables });
  });
  const manager = bindSnapshotWorkspaces({
    openDialog(dialog) { dialog.open = true; },
    askConfirmation({ callback }) { discard = callback; },
  });
  await manager.refresh();
  get("open-snapshots").click();
  await settle();
  get("snapshot-list").querySelectorAll("button")[0].click();
  await settle();
  assert.equal(get("snapshot-compare").hidden, true);
  assert.equal(get("snapshot-save").disabled, true);
  const cards = get("snapshot-cards");
  assert.equal(cards.childElementCount, 4);
  assert.equal(get("snapshot-lines").children[1].children[2].attributes.cx, "600");
  const search = get("snapshot-table-search");
  search.value = "expression";
  search.dispatchEvent(new Event("input"));
  search.dispatchEvent(Object.assign(new Event("keydown", { cancelable: true }), { key: "Enter" }));
  assert.equal(get("snapshot-kind").textContent, "Protected index");
  assert.match(get("snapshot-details").textContent, /Expression/);
  const card = cards.children[1];
  card.dispatchEvent(Object.assign(new Event("keydown", { cancelable: true }), { key: "ArrowRight" }));
  assert.equal(manager.hasDraft, true);
  assert.ok(get("snapshot-details").textContent.includes(object.sql));
  get("snapshot-close").click();
  assert.equal(typeof discard, "function");
  assert.equal(get("snapshot-dialog").open, true);
  await manager.refresh();
  assert.equal(manager.hasDraft, true, "a stale refresh from the underlying manager must not discard layout changes");
  get("snapshot-save").click();
  await settle();
  assert.equal(manager.hasDraft, false);
  assert.equal(bodies[0].expectedRevision, 4);
  assert.deepEqual(bodies[0].tables[1], { name: child, x: 18, y: 11 });
  assert.equal(bodies[0].tables[0].name, parent);
  assert.equal(cards.children[1], card);
  enabled = true;
  document.dispatchEvent(new Event("visibilitychange"));
  await settle();
  assert.equal(get("snapshot-compare").hidden, false);
  revoked = true;
  document.dispatchEvent(new Event("visibilitychange"));
  await settle();
  assert.equal(get("snapshot-generation").textContent, "");
  for (const id of ["snapshot-details", "snapshot-table-matches", "snapshot-title", "snapshot-cards", "snapshot-object"]) {
    assert.doesNotMatch(get(id).textContent, /private|Library|order.detail|CREATE TABLE/);
  }
  assert.equal(cards.childElementCount, 0);
  assert.equal(search.value, "");
  assert.equal(get("snapshot-save").hidden, true);
});

test("the snapshot entry stays hidden for a disabled, empty inventory and on denied discovery", async t => {
  const get = fixture(t);
  let result = Response.json({ enabled: false, profiles: [{ id: "sqlite_a", revision: 1, generation: "1" }], workspaces: [] });
  t.mock.method(globalThis, "fetch", async () => result);
  const manager = bindSnapshotWorkspaces({});
  await manager.refresh();
  assert.equal(get("open-snapshots").hidden, true);
  result = Response.json({}, { status: 403 });
  await manager.refresh();
  assert.equal(get("open-snapshots").hidden, true);
  result = Response.json({ enabled: false, profiles: [], workspaces: [{ id: "gone", revision: 4, access: "revoked" }] });
  await manager.refresh();
  assert.equal(get("open-snapshots").hidden, false);
});

const ordinary = {
  ...object, virtual: false, name: ' Parent."odd".表 ', columns: [column("id")], warnings: [], indexes: [], foreign_keys: [],
};

test("only ordinary tables with known native metadata qualify for browsing", () => {
  assert.equal(canBrowseSnapshotTable(ordinary), true);
  assert.equal(canBrowseSnapshotTable({ ...ordinary, warnings: ["unresolved_foreign_key"] }), true);
  for (const patch of [
    { name: "" }, { kind: "view" }, { kind: "trigger" }, { kind: "index" }, { name: "sQlite_master" },
    { name: "PRAGMA_table_info" }, { virtual: true }, { virtual: undefined }, { strict: null }, { without_rowid: null },
    { indexes: null }, { columns: [] }, { columns: null }, { columns: [{}] }, { warnings: null },
    ...[1, 2, 3].map(hidden => ({ columns: [column("generated", 0, hidden)] })),
    ...["possible_shadow_table", "internal_table", "table_flags_unavailable", "unknown"].map(warning => ({ warnings: [warning] })),
  ]) assert.equal(canBrowseSnapshotTable({ ...ordinary, ...patch }), false);
});

async function dataFixture(t) {
  const get = fixture(t);
  const profile = { id: "sqlite_a", name: "Library", revision: 3, generation: "10" };
  const workspace = { id: "saved_1", revision: 4, name: "Library", connectionId: profile.id, connectionRevision: 3,
    generation: "10", fingerprint: catalog.fingerprint, access: "granted" };
  const index = { enabled: true, profiles: [profile], workspaces: [workspace] };
  const requests = [];
  const data = { ...catalog, objects: [ordinary, ...catalog.objects] };
  const state = { index, requests, get };
  const root = "/api/v1/schemii/snapshot-workspaces";
  t.mock.method(globalThis, "fetch", async (path, options) => {
    if (path === root) return Response.json(index);
    if (path === root + "/saved_1") return Response.json({ workspace, catalog: data, tables: [] });
    const url = path.slice(root.length);
    requests.push({ path, method: options.method, body: options.body && JSON.parse(options.body), signal: options.signal });
    if (url.startsWith("/saved_1/design") && state.design) return state.design(requests.at(-1));
    if (options.method === "DELETE") return new Response(null, { status: 204 });
    if (url === "/saved_1/reads") return Response.json({ readId: "read_1", expiresInSeconds: 30 }, { status: 201 });
    if (url.endsWith("/run")) {
      if (state.run) return state.run();
      return Response.json({ readId: "read_1", expiresInSeconds: 120 });
    }
    if (state.pendingDelivery) await state.pendingDelivery;
    if (url.includes("?offset=")) {
      const offset = url.includes("offset=50") ? 50 : 0;
      return Response.json({
        offset, limit: 50, totalRows: 51, hasMore: !offset, stableKey: false, possiblyIncomplete: true,
        columns: ["a", "a"], rows: Array.from({ length: offset ? 1 : 50 }, () => [
          { storageClass: "text", value: offset ? "second" : "first" }, { storageClass: "null", value: null },
        ]),
      });
    }
    if (url.endsWith("/export.csv")) return state.csv();
    throw new Error("Unexpected route");
  });
  const manager = bindSnapshotWorkspaces({
    openDialog(dialog) { dialog.open = true; },
    askConfirmation(options) { state.confirm = options; },
  });
  get("sql-draft").value = "SELECT postgres_draft";
  get("open-snapshots").click();
  await settle();
  get("snapshot-list").querySelectorAll("button")[0].click();
  await settle();
  return Object.assign(state, { manager });
}

function edit(draft, sql) {
  draft.value = sql;
  draft.dispatchEvent(new Event("input"));
}

test("browse is explicit in native details and returns to the same cards, selection, camera, focus and unsaved layout", async t => {
  const { get, manager, requests } = await dataFixture(t);
  const cards = get("snapshot-cards");
  const details = get("snapshot-details");
  cards.children[2].click();
  assert.equal(details.querySelectorAll("button").length, 0);
  const card = cards.children[0];
  card.dispatchEvent(Object.assign(new Event("keydown", { cancelable: true }), { key: "ArrowRight" }));
  get("snapshot-in").click();
  const camera = get("snapshot-stage").style.transform;
  const left = card.style.left;
  const browse = details.querySelector("button");
  assert.equal(browse.textContent, "Browse rows");
  assert.deepEqual(requests, []);
  browse.click();
  await settle();
  assert.equal(get("snapshot-data-title").textContent, 'main." Parent.""odd"".表 "');
  assert.equal(get("snapshot-diagram").hidden, true);
  assert.equal(get("snapshot-editor").hidden, true);
  assert.deepEqual(requests[1].body, { operation: "browse", table: ordinary.name });
  assert.match(get("snapshot-read-status").textContent, /1–50 of 51 rows.*No stable key.*incomplete.*retained rows/);
  assert.equal(get("snapshot-previous").disabled, true);
  get("snapshot-next").click();
  await settle();
  assert.equal(get("snapshot-next").disabled, true);
  assert.match(get("snapshot-grid").textContent, /second/);
  assert.doesNotMatch(get("snapshot-grid").textContent, /first/);
  assert.equal(get("snapshot-back").attributes["aria-label"], "Back to diagram");
  get("snapshot-dialog").dispatchEvent(new Event("cancel", { cancelable: true }));
  assert.equal(manager.isOpen, true);
  assert.equal(manager.hasDraft, true);
  assert.equal(get("snapshot-diagram").hidden, false);
  assert.equal(get("snapshot-data").hidden, true);
  assert.equal(get("snapshot-grid").textContent, "");
  assert.equal(requests.at(-1).method, "DELETE");
  assert.equal(document.activeElement, browse);
  assert.equal(cards.children[0], card);
  assert.equal(card.attributes["aria-pressed"], "true");
  assert.equal(card.style.left, left);
  assert.equal(get("snapshot-stage").style.transform, camera);
  assert.equal(get("sql-draft").value, "SELECT postgres_draft");
});

test("the query stays local through editing, cancellation, browsing and guarded exit alongside a layout draft", async t => {
  const f = await dataFixture(t);
  const { get, manager, requests } = f;
  const sql = get("snapshot-sql");
  assert.equal(get("snapshot-title").textContent, "Library");
  assert.equal(get("snapshot-generation").textContent, " · Generation 10");
  get("snapshot-query").click();
  assert.equal(get("snapshot-generation").textContent, " · Generation 10");
  assert.equal(document.activeElement, sql);
  assert.equal(get("snapshot-run").disabled, true);
  edit(sql, "DROP TABLE x");
  assert.equal(get("snapshot-run").disabled, true);
  edit(sql, "SELECT 'private'");
  assert.equal(manager.hasDraft, true);
  assert.deepEqual(requests, []);
  let finish;
  f.run = () => new Promise(resolve => { finish = resolve; });
  sql.dispatchEvent(Object.assign(new Event("keydown", { cancelable: true }), { key: "Enter", ctrlKey: true }));
  await settle();
  assert.equal(get("snapshot-cancel").hidden, false);
  assert.deepEqual(requests[0].body, { operation: "query", fingerprint: catalog.fingerprint });
  assert.deepEqual(requests[1].body, { operation: "query", sql: sql.value });
  get("snapshot-cancel").click();
  assert.equal(requests[1].signal.aborted, true);
  assert.equal(requests[2].method, "DELETE");
  finish(Response.json({ readId: "read_1", expiresInSeconds: 120 }));
  await settle();
  assert.equal(requests.length, 3);
  get("snapshot-back").click();
  assert.equal(get("snapshot-query-label").textContent, "Query draft");
  get("snapshot-cards").children[0].dispatchEvent(Object.assign(new Event("keydown", { cancelable: true }), { key: "ArrowRight" }));
  f.run = null;
  get("snapshot-details").querySelector("button").click();
  await settle();
  manager.close();
  assert.equal(manager.isOpen, true);
  get("snapshot-query").click();
  assert.equal(sql.value, "SELECT 'private'");
  assert.equal(get("snapshot-grid").textContent, "");
  get("snapshot-close").click();
  assert.match(f.confirm.title, /layout and query/);
  assert.equal(manager.isOpen, true);
  assert.equal(manager.hasDraft, true);
  f.confirm.callback();
  assert.equal(manager.isOpen, false);
  assert.equal(manager.hasDraft, false);
  assert.equal(sql.value, "");
  assert.equal(get("sql-draft").value, "SELECT postgres_draft");
  assert.ok(requests.every(r => r.path.startsWith("/api/v1/schemii/snapshot-workspaces/saved_1/reads")));
});

for (const [event, action] of [["schemii:sessionchange", "next"], ["schemii:logout", "export"]]) {
  const delivery = action === "next" ? "page" : "CSV";
  test(`${event} retires a dirty query before dialog close and ignores a late ${delivery} response`, async t => {
    const f = await dataFixture(t);
    const { get, manager, requests } = f;
    const dialog = get("snapshot-dialog");
    // Native close events are queued. A vetoed reload leaves this page alive.
    const close = t.mock.method(dialog, "close", () => { dialog.open = false; });
    const download = t.mock.method(URL, "createObjectURL", () => "blob:local");
    get("workspaces-dialog").open = true;
    get("snapshot-cards").children[0].dispatchEvent(Object.assign(new Event("keydown"), { key: "ArrowRight" }));
    get("snapshot-query").click();
    edit(get("snapshot-sql"), "SELECT 'private'");
    get("snapshot-run").click();
    await settle();
    assert.match(get("snapshot-grid").textContent, /first/);

    let finish;
    f.pendingDelivery = new Promise(resolve => { finish = resolve; });
    f.csv = () => new Response("private", { headers: { "Content-Type": "text/csv" } });
    get(`snapshot-${action}`).click();
    const pending = requests.at(-1);
    assert.match(pending.path, action === "next" ? /offset=50/ : /export\.csv$/);
    assert.equal(pending.signal.aborted, false);
    get("snapshot-close").click();
    assert.match(f.confirm.title, /layout and query/);
    get("confirm-dialog").open = true;
    get("confirm-message").textContent = f.confirm.message;
    const before = globalThis.fetch.mock.callCount();
    window.dispatchEvent(new Event(event));
    assert.equal(pending.signal.aborted, true);
    assert.equal(requests.at(-1).method, "DELETE");
    assert.match(requests.at(-1).path, /\/reads\/read_1$/);
    assert.equal(requests.at(-1).signal.aborted, false);
    assert.equal(manager.hasDraft, false);
    assert.equal(manager.isOpen, false);
    assert.equal(get("open-snapshots").hidden, true);
    assert.equal(get("confirm-dialog").open, false);
    assert.equal(get("snapshot-sql").value, "");
    for (const id of ["confirm-message", "snapshot-data-title", "snapshot-grid", "snapshot-details", "snapshot-cards"]) {
      assert.equal(get(id).textContent, "");
    }

    finish();
    await f.confirm.callback();
    dialog.dispatchEvent(new Event("close"));
    window.dispatchEvent(Object.assign(new Event("pageshow"), { persisted: true }));
    await settle();
    assert.equal(close.mock.callCount(), 1);
    assert.equal(globalThis.fetch.mock.callCount(), before + 1);
    assert.equal(download.mock.callCount(), 0);
    assert.equal(get("snapshot-grid").textContent, "");
    assert.equal(get("snapshot-list").childElementCount, 0);
    assert.equal(get("sql-draft").value, "SELECT postgres_draft");
  });
}

test("backgrounding clears rows and rechecks access without rerunning, including offline drafts, revocation and pagehide", async t => {
  const { get, index, manager, requests } = await dataFixture(t);
  const sql = get("snapshot-sql");
  get("snapshot-query").click();
  edit(sql, "SELECT 'private'");
  get("snapshot-run").click();
  await settle();
  assert.match(get("snapshot-grid").textContent, /first/);
  edit(sql, "SELECT 'new'");
  assert.match(get("snapshot-read-status").textContent, /Draft changed/);
  document.hidden = true;
  document.dispatchEvent(new Event("visibilitychange"));
  assert.equal(get("snapshot-grid").textContent, "");
  assert.equal(requests.at(-1).method, "DELETE");
  index.enabled = false;
  document.hidden = false;
  document.dispatchEvent(new Event("visibilitychange"));
  assert.equal(get("snapshot-data").hidden, true);
  await settle();
  assert.equal(get("snapshot-run").disabled, true);
  assert.equal(sql.value, "SELECT 'new'");
  assert.equal(manager.hasDraft, true);
  const count = requests.length;
  get("snapshot-run").click();
  assert.equal(requests.length, count);
  index.enabled = true;
  document.dispatchEvent(new Event("visibilitychange"));
  await settle();
  assert.equal(get("snapshot-run").disabled, false);
  assert.equal(requests.length, count);
  get("snapshot-run").click();
  await settle();
  assert.match(get("snapshot-grid").textContent, /first/);
  index.workspaces = [];
  document.dispatchEvent(new Event("visibilitychange"));
  assert.equal(get("snapshot-grid").textContent, "");
  await settle();
  assert.equal(sql.value, "");
  assert.equal(get("snapshot-data").hidden, true);
  assert.equal(get("snapshot-cards").childElementCount, 0);
  assert.equal(manager.hasDraft, false);
});

test("an access error during export rechecks the saved grant and pagehide cancels a later read", async t => {
  const f = await dataFixture(t);
  const { get, manager, requests } = f;
  get("snapshot-query").click();
  const sql = get("snapshot-sql");
  edit(sql, "SELECT 1");
  get("snapshot-run").click();
  await settle();
  f.csv = () => Response.json({ error: { message: "restricted" } }, { status: 403 });
  get("snapshot-export").click();
  await settle();
  assert.equal(get("snapshot-grid").textContent, "");
  assert.equal(sql.value, "SELECT 1");
  assert.equal(manager.isOpen, true);
  assert.equal(get("snapshot-run").disabled, false);
  assert.doesNotMatch(get("snapshot-read-status").textContent, /restricted/);
  get("snapshot-run").click();
  await settle();
  assert.match(get("snapshot-grid").textContent, /first/);
  window.dispatchEvent(new Event("pagehide"));
  assert.equal(requests.at(-1).method, "DELETE");
  assert.equal(get("snapshot-grid").textContent, "");
  assert.equal(sql.value, "");
  assert.equal(manager.isOpen, false);
});

test("Export CSV downloads the server file from a later page and releases the object URL immediately", async t => {
  const f = await dataFixture(t);
  const { get, requests } = f;
  const bytes = '"first","first"\r\n"9223372036854775807","\\x00ff"\r\n"\\N","second"\r\n';
  let downloaded;
  t.mock.method(URL, "createObjectURL", blob => { downloaded = blob; return "blob:local"; });
  const revoke = t.mock.method(URL, "revokeObjectURL", () => {});
  f.csv = () => new Response(bytes, { headers: { "Content-Type": "text/csv; charset=utf-8" } });
  get("snapshot-query").click();
  edit(get("snapshot-sql"), "SELECT 1");
  get("snapshot-run").click();
  await settle();
  get("snapshot-next").click();
  await settle();
  get("snapshot-export").click();
  await settle();
  assert.match(requests.at(-1).path, /\/reads\/read_1\/export\.csv$/);
  assert.equal(await downloaded.text(), bytes);
  assert.deepEqual(revoke.mock.calls.map(call => call.arguments), [["blob:local"]]);
  assert.match(get("snapshot-read-status").textContent, /CSV download started.*51–51/);
});

test("a stale read blocks both entry points but preserves the layout and recoverable query", async t => {
  const f = await dataFixture(t);
  const { get, requests } = f;
  const card = get("snapshot-cards").children[0];
  card.click();
  const browse = get("snapshot-details").querySelector("button");
  get("snapshot-query").click();
  edit(get("snapshot-sql"), "SELECT 1");
  f.run = () => Response.json({ error: { code: "snapshot_stale" } }, { status: 409 });
  get("snapshot-run").click();
  await settle();
  assert.equal(get("snapshot-run").disabled, true);
  assert.match(get("snapshot-read-status").textContent, /changed/);
  assert.equal(get("snapshot-sql").value, "SELECT 1");
  get("snapshot-back").click();
  assert.equal(get("snapshot-cards").children[0], card);
  assert.equal(browse.hidden, true);
  const count = requests.length;
  browse.click();
  assert.equal(requests.length, count);
  get("snapshot-back").click();
  assert.match(f.confirm.title, /unsaved query/);
  f.confirm.callback();
  await settle();
  assert.equal(get("snapshot-sql").value, "");
});

async function designFixture(t) {
  const f = await dataFixture(t);
  const objects = [
    { ...object, protected: true, table_name: child, warnings: [] },
    { ...catalog.objects[3], protected: true, sql: 'CREATE TRIGGER "order.detail" AFTER INSERT ON "order.detail" BEGIN SELECT 1; END' },
    { ...index, protected: true, sql: null },
  ];
  f.version = {
    workspaceId: "saved_1", revision: 4, sourceFingerprint: catalog.fingerprint, saved: false,
    document: { ...catalog, engine: "sqlite", objects, fingerprint: "design" },
    eligibility: objects.map(({ sql }, ordinal) => ({
      ordinal, role: sql ? "definition" : "auxiliary", reason: sql ? null : "automatic_index", editable: Boolean(sql),
    })),
    canEdit: true, canExportSql: true, unavailableReason: null,
  };
  f.design = request => {
    if (request.method === "PUT") {
      for (const edit of request.body.edits) objects.find(item => item.kind === edit.kind).sql = edit.sql;
      f.version.saved = true;
      f.index.workspaces[0].revision = ++f.version.revision;
    }
    return Response.json(f.version);
  };
  f.openDesign = async () => { f.get("snapshot-open-design").click(); await settle(); };
  f.selectObject = term => {
    const search = f.get("snapshot-design-table-search");
    edit(search, term);
    search.dispatchEvent(Object.assign(new Event("keydown", { cancelable: true }), { key: "Enter" }));
  };
  return f;
}

test("personal design binds shared explorer, keyboard save, query and layout drafts without changing the read-only diagram", async t => {
  const { get, manager, requests, openDesign, selectObject, version } = await designFixture(t);
  const card = get("snapshot-cards").children[0];
  card.dispatchEvent(Object.assign(new Event("keydown", { cancelable: true }), { key: "ArrowRight" }));
  const left = card.style.left;
  get("snapshot-query").click();
  edit(get("snapshot-sql"), "SELECT 'query draft'");
  get("snapshot-back").click();
  await openDesign();
  const editor = get("snapshot-design-editor");
  assert.equal(get("snapshot-diagram").hidden, true);
  assert.equal(get("snapshot-data").hidden, true);
  assert.equal(document.activeElement, get("snapshot-design-title"));
  assert.equal(editor.readOnly, false);
  assert.equal(editor.value, object.sql);
  assert.match(get("snapshot-design-summary").textContent, /Original schema.*Revision 4/);
  assert.match(get("snapshot-design-metadata").textContent, /STRICT.*Generated · stored.*Foreign key/);
  assert.equal(get("snapshot-design-metadata").querySelectorAll("script").length, 0);
  assert.equal(get("snapshot-design-save").disabled, true);
  const tableSql = object.sql.replace("DEFAULT", "NOT NULL DEFAULT");
  edit(editor, tableSql);
  assert.equal(get("snapshot-design-json").disabled, true);
  assert.equal(get("snapshot-design-sql").disabled, true);
  selectObject("u");
  assert.equal(editor.readOnly, true);
  assert.match(get("snapshot-design-help").textContent, /table constraint/);
  selectObject("order.detail");
  assert.equal(editor.value, tableSql);
  const buttons = get("snapshot-design-table-matches").querySelectorAll("button");
  assert.match(buttons[0].textContent, /Draft/);
  // Select the trigger with the same name through the shared delegated click.
  const matches = get("snapshot-design-table-matches");
  const event = new Event("click");
  Object.defineProperty(event, "target", { value: { closest: () => buttons[1] } });
  matches.dispatchEvent(event);
  assert.equal(editor.value, version.document.objects[1].sql);
  const triggerSql = editor.value.replace("SELECT 1", "SELECT 2");
  edit(editor, triggerSql);
  get("snapshot-design-next").click();
  assert.equal(editor.value, tableSql);
  assert.equal(requests.length, 1);
  get("snapshot-dialog").dispatchEvent(new Event("cancel", { cancelable: true }));
  assert.equal(document.activeElement, get("snapshot-open-design"));
  assert.equal(get("snapshot-design-label").textContent, "Design draft");
  assert.equal(get("snapshot-query-label").textContent, "Query draft");
  assert.equal(manager.hasDraft, true);
  await openDesign();
  assert.equal(editor.value, tableSql);
  get("snapshot-design").dispatchEvent(Object.assign(new Event("keydown", { cancelable: true }), { key: "s", ctrlKey: true }));
  assert.equal(get("snapshot-close").disabled, true);
  assert.equal(editor.readOnly, true);
  await settle();
  assert.deepEqual(requests[1].body, { expectedRevision: 4, sourceFingerprint: catalog.fingerprint,
    edits: [{ kind: "table", name: child, sql: tableSql }, { kind: "trigger", name: child, sql: triggerSql }] });
  assert.match(get("snapshot-design-summary").textContent, /Saved design.*Revision 5/);
  assert.equal(get("snapshot-design-sql").disabled, false);
  assert.equal(get("snapshot-design-source").textContent, tableSql);
  get("snapshot-back").click();
  assert.equal(get("snapshot-cards").children[0], card);
  assert.equal(card.style.left, left);
  assert.equal(get("snapshot-save").disabled, false);
  assert.equal(get("snapshot-sql").value, "SELECT 'query draft'");
  assert.equal(get("sql-draft").value, "SELECT postgres_draft");
});

test("blocked designs explain protection, export JSON without a live mount and use only returned attachment bytes", async t => {
  const f = await designFixture(t);
  const { get, index, version } = f;
  index.enabled = false;
  index.profiles = [];
  document.dispatchEvent(new Event("visibilitychange"));
  await settle();
  Object.assign(version, { canEdit: false, canExportSql: false, unavailableReason: "protected_schema" });
  Object.assign(version.eligibility[0], { editable: false, role: "protected", reason: "virtual_table_uninspected" });
  await f.openDesign();
  assert.match(get("snapshot-design-status").textContent, /cannot be recreated safely.*JSON/);
  assert.match(get("snapshot-design-help").textContent, /virtual table/);
  assert.equal(get("snapshot-design-editor").readOnly, true);
  assert.equal(get("snapshot-design-sql").disabled, true);
  assert.equal(get("snapshot-design-json").disabled, false);
  const download = t.mock.method(URL, "createObjectURL", () => "blob:design");
  const release = t.mock.method(URL, "revokeObjectURL", () => {});
  f.design = () => new Response("native bytes", { headers: { "Content-Disposition": "attachment", "Content-Type": "application/json" } });
  get("snapshot-design-json").click();
  await settle();
  assert.match(f.requests.at(-1).path, /design\/export.json\?expectedRevision=4$/);
  assert.equal(await download.mock.calls[0].arguments[0].text(), "native bytes");
  assert.equal(release.mock.callCount(), 1);
});

test("a locked design identifies the validator's object as text and still allows JSON", async t => {
  const f = await designFixture(t);
  const { get, version } = f;
  version.document.objects[1].name = 'my "<script>"';
  Object.assign(version, { canEdit: false, canExportSql: false, unavailableReason: "unresolved_dependency", unavailableOrdinal: 1 });
  await f.openDesign();
  const status = get("snapshot-design-status");
  assert.match(status.textContent, /Object 2.*trigger.*<script>.*references.*JSON/);
  assert.equal(status.querySelectorAll("script").length, 0);
  assert.match(get("snapshot-design-object").textContent, /2\. trigger/);
  assert.equal(get("snapshot-design-editor").readOnly, true);
  assert.equal(get("snapshot-design-json").disabled, false);
  assert.equal(get("snapshot-design-sql").disabled, true);
  for (const ordinal of [null, -1, 3, "1"]) {
    version.unavailableOrdinal = ordinal;
    get("snapshot-design-reload").click();
    await settle();
    assert.doesNotMatch(status.textContent, /Object \d|<script>/);
    assert.match(status.textContent, /references.*JSON/);
  }
});

test("uncertain line endings require a visible choice before keyboard or button save", async t => {
  const f = await designFixture(t);
  const { get, version, requests } = f;
  version.document.objects[0].sql = `CREATE TABLE "order.detail" (a DEFAULT 'same\r\nsame\rsame')`;
  await f.openDesign();
  const editor = get("snapshot-design-editor");
  const initial = editor.value;
  const draft = initial.replace("same\nsame\nsame", "same\nsame");
  edit(editor, draft);
  assert.match(get("snapshot-design-status").textContent, /line endings.*LF/);
  const accept = get("snapshot-design-keep");
  assert.equal(accept.hidden, false);
  assert.match(accept.textContent, /LF/);
  assert.equal(get("snapshot-design-save").disabled, true);
  get("snapshot-design").dispatchEvent(Object.assign(new Event("keydown", { cancelable: true }), { key: "s", ctrlKey: true }));
  await settle();
  assert.equal(requests.length, 1);
  edit(editor, initial);
  assert.equal(accept.hidden, true);
  assert.equal(get("snapshot-design-json").disabled, false);
  edit(editor, draft);
  accept.click();
  assert.equal(get("snapshot-design-save").disabled, false);
  get("snapshot-design-save").click();
  await settle();
  assert.equal(requests[1].body.edits[0].sql, draft);
});

test("definition validation and conflicting reloads leave SQL visible until explicit recovery", async t => {
  const f = await designFixture(t);
  const { get, version, manager } = f;
  const editor = get("snapshot-design-editor");
  await f.openDesign();
  edit(editor, "draft");
  const normal = f.design;
  f.design = () => Response.json({ error: { code: "definition_identity", details: { ordinal: 0 }, message: "private" } }, { status: 422 });
  get("snapshot-design-save").click();
  await settle();
  assert.match(get("snapshot-design-status").textContent, /original object kind/);
  assert.doesNotMatch(get("snapshot-design-status").textContent, /private/);
  assert.equal(editor.attributes["aria-invalid"], "true");
  assert.equal(editor.value, "draft");
  f.design = () => Response.json({}, { status: 409 });
  get("snapshot-design-save").click();
  await settle();
  assert.equal(get("snapshot-design-save").disabled, true);
  f.design = normal;
  f.index.workspaces[0].revision = ++version.revision;
  version.saved = true;
  version.document.objects[0].sql = "remote";
  get("snapshot-design-reload").click();
  await settle();
  assert.equal(editor.value, "draft");
  assert.equal(get("snapshot-design-reference").open, true);
  assert.equal(get("snapshot-design-source").textContent, "remote");
  get("snapshot-design-keep").click();
  assert.equal(get("snapshot-design-save").disabled, false);
  get("snapshot-design-reset").click();
  assert.match(f.confirm.title, /this definition/);
  f.confirm.callback();
  assert.equal(editor.value, "remote");
  assert.equal(manager.hasDraft, false);
  assert.equal(get("snapshot-design-save").disabled, true);
});

for (const loss of ["schemii:sessionchange", "schemii:logout", "revocation"]) {
  test(`${loss} purges definition, explorer, confirmation and concurrent drafts`, async t => {
    const f = await designFixture(t);
    const { get, manager } = f;
    get("snapshot-cards").children[0].dispatchEvent(Object.assign(new Event("keydown"), { key: "ArrowRight" }));
    get("snapshot-query").click();
    edit(get("snapshot-sql"), "SELECT 'private'");
    get("snapshot-back").click();
    await f.openDesign();
    f.selectObject(child);
    edit(get("snapshot-design-editor"), "private");
    get("snapshot-close").click();
    assert.match(f.confirm.title, /layout, query, and design/);
    get("confirm-dialog").open = true;
    get("confirm-message").textContent = f.confirm.message;
    if (loss === "revocation") {
      document.hidden = true;
      document.dispatchEvent(new Event("visibilitychange"));
      assert.equal(get("snapshot-design").hidden, true);
      f.index.workspaces = [];
      document.hidden = false;
      document.dispatchEvent(new Event("visibilitychange"));
      await settle();
    } else window.dispatchEvent(new Event(loss));
    assert.equal(manager.hasDraft, false);
    assert.equal(get("confirm-dialog").open, false);
    assert.equal(get("snapshot-design").hidden, true);
    for (const id of ["sql", "design-editor", "design-table-search"]) assert.equal(get("snapshot-" + id).value, "");
    for (const id of ["design-object", "design-source", "design-metadata", "design-table-matches", "details", "cards"]) {
      assert.doesNotMatch(get("snapshot-" + id).textContent, /private|order.detail|CREATE/);
    }
    assert.equal(get("sql-draft").value, "SELECT postgres_draft");
  });
}
