import test from "node:test";
import assert from "node:assert/strict";
import { modelFromCatalog } from "#model/model-draft.js";
import { ensureSourceConnections, reconcileSourceCatalog } from "#model/source-reconciliation.js";
import { createModelSession } from "#model/model-session.js";
import { createPreviewValidation } from "#model/preview-validation.js";

const inspected = {
  sourceToken: "inspected", fingerprint: "v1", connectionId: "a", connectionRevision: 2, namespace: "main",
  database: "archive", relationships: [], tables: [{ name: "notes", columns: [{ name: "id" }, { name: "title" }] }],
};
const description = {
  profile: { id: "a", revision: 2 }, available: true, database: "archive", namespace: "main", actions: ["model_read", "explain"],
};
const created = {
  ...modelFromCatalog("Notes", "a", "main", inspected),
  id: "current", revision: 3, layoutRevision: 5, exploreRevision: 7, database: "archive",
};
async function editor(current = created, options) {
  const session = createModelSession(options);
  await session.open(current.id, { created: current, inspected, description });
  session.captureLayout();
  session.track();
  return session;
}

// Owner placement precedes fetch. Supersede only after the request reaches
// the transport so these checks actually exercise late responses.
function delayedRequest() {
  const started = Promise.withResolvers(), response = Promise.withResolvers();
  return {
    started: started.promise, deliver: response.resolve,
    fetch() { started.resolve(); return response.promise; },
  };
}

test("a superseded source lookup cannot replace the selected model or its permissions", async t => {
  const delayed = delayedRequest();
  const transport = t.mock.method(globalThis, "fetch", path => path.endsWith(created.id)
    ? Promise.resolve(Response.json(created)) : delayed.fetch());
  const session = await editor();
  assert.equal(transport.mock.callCount(), 0);
  const old = session.open(created.id, { description });
  await delayed.started;
  assert.equal(transport.mock.callCount(), 2);
  const other = { ...created, id: "restricted" };
  await session.open(other.id, { created: other, inspected, description: { ...description, actions: [] } });
  delayed.deliver(Response.json(inspected));
  await old;
  assert.equal(session.model.id, other.id);
  assert.equal(session.catalog.previewAccess.canExplain, false);
});

test("a layout save keeps the live editor, a later Explore conflict keeps the accepted definition and unsaved draft", async t => {
  const measures = [{ id: "notes", label: "Notes", visibility: "visible", aggregate: "count",
    input: { table: "notes", column: "id", family: "integer" }, factKey: ["id"], additivity: "additive" }];
  const calculations = [{ id: "share", label: "Share of notes", visibility: "visible",
    operation: "percent_of_total", numeratorId: "notes", denominatorId: "notes",
    denominatorGrain: "total", filterScope: "filtered", displayFormat: "percent", units: "" }];
  let saved = { ...created, definition: { ...created.definition, measures, calculations } };
  const session = await editor(saved);
  assert.equal(session.dirty(saved.name), false);
  const { draft } = session;
  const writes = [];
  t.mock.method(globalThis, "fetch", async (path, options) => {
    const { expectedRevision, ...body } = JSON.parse(options.body);
    writes.push([path.split("/").at(-1), expectedRevision]);
    if (body.explore) return Response.json({ message: "Changed" }, { status: 409 });
    const key = body.layout ? "layoutRevision" : "revision";
    saved = { ...saved, ...body, [key]: saved[key] + 1 };
    return Response.json(saved);
  });
  Object.assign(draft.nodes[0], { x: 10, y: 12 });
  session.track({ layoutOnly: true });
  assert.equal(session.dirty(created.name), true);
  assert.equal(await session.save(created.name), false);
  assert.equal(session.draft, draft);
  assert.equal(session.dirty(created.name), false);
  draft.exposedFields.pop();
  draft.limit = 5;
  session.track();
  await assert.rejects(session.save("Public notes"), { status: 409 });
  assert.deepEqual(writes, [["layout", 5], ["current", 3], ["explore", 7]]);
  assert.equal(session.model.revision, 4);
  assert.deepEqual(session.model.definition.measures, measures);
  assert.deepEqual(session.model.definition.calculations, calculations);
  assert.equal(session.model.definition.exposedFields.length, 1);
  assert.equal(session.definitionDirty("Public notes"), false);
  assert.equal(session.conflicted, true);
  assert.equal(session.dirty("Public notes"), true);
  assert.equal(session.draft.limit, 5);
});

test("review gates the whole definition save, leaving independent layout and Explore writes alone", async t => {
  let saved = created;
  const reviewDefinition = t.mock.fn(() => false);
  const session = await editor(saved, { reviewDefinition });
  const writes = [];
  t.mock.method(globalThis, "fetch", (path, options) => {
    const { expectedRevision, ...body } = JSON.parse(options.body);
    const key = body.layout ? "layoutRevision" : "exploreRevision";
    writes.push(key);
    saved = { ...saved, ...body, [key]: expectedRevision + 1 };
    return Promise.resolve(Response.json(saved));
  });
  Object.assign(session.draft.nodes[0], { x: 1, y: 2 });
  session.track({ layoutOnly: true });
  await session.save(saved.name);
  session.draft.limit = 20;
  session.track({ exploreOnly: true });
  await session.save(saved.name);
  assert.equal(reviewDefinition.mock.callCount(), 0);
  const draft = session.draft;
  draft.nodes[0].x++;
  draft.limit = 30;
  draft.exposedFields.pop();
  session.track();
  assert.equal(await session.save(saved.name), null);
  assert.equal(reviewDefinition.mock.callCount(), 1);
  assert.deepEqual(writes, ["layoutRevision", "exploreRevision"]);
  assert.equal(session.draft, draft);
  assert.equal(session.pendingExplore() && session.pendingLayout() && session.definitionDirty(saved.name), true);
});

test("declining a legacy catalog refresh prevents layout and Explore writes", async t => {
  const current = { ...created, catalogFingerprint: "old" };
  const reviewDefinition = t.mock.fn(() => false);
  const transport = t.mock.method(globalThis, "fetch", async path => {
    assert.match(path, /\/catalog\?/);
    return Response.json(inspected);
  });
  const session = await editor(current, { reviewDefinition });
  Object.assign(session.draft.nodes[0], { x: 123, y: 45 });
  session.draft.limit = 20;
  session.track();
  assert.equal(session.definitionDirty(current.name), false);
  assert.equal(await session.save(current.name), null);
  assert.equal(reviewDefinition.mock.callCount(), 1);
  assert.equal(transport.mock.callCount(), 1); // Only the fresh catalog read.
  assert.equal(session.pendingExplore() && session.pendingLayout(), true);
});

test("a superseded review cannot write into another source even if it later approves", async t => {
  const pending = Promise.withResolvers();
  let reviewing;
  const session = await editor(created, { reviewDefinition(model, definition, signal) {
    reviewing = signal;
    return pending.promise;
  } });
  const transport = t.mock.method(globalThis, "fetch", assert.fail);
  const saving = session.save("Renamed");
  const other = { ...created, id: "another" };
  await session.open(other.id, { created: other, inspected, description });
  assert.equal(reviewing.aborted, true);
  pending.resolve(true);
  assert.equal(await saving, null);
  assert.equal(transport.mock.callCount(), 0);
  assert.equal(session.model.id, other.id);
  assert.equal(session.dirty(other.name), false);
});

test("clearing outputs supersedes a delayed plan even when the transport ignores cancellation", async t => {
  const { model, draft } = await editor();
  const results = [];
  const validation = createPreviewValidation(result => results.push(result));
  const delayed = delayedRequest();
  const transport = t.mock.method(globalThis, "fetch", () => delayed.fetch());
  const stale = validation.schedule(model, draft, true);
  await delayed.started;
  draft.fields = [];
  await validation.schedule(model, draft);
  delayed.deliver(Response.json({ sql: "old" }));
  await stale;
  assert.equal(transport.mock.callCount(), 1);
  assert.equal(transport.mock.calls[0].arguments[1].signal.aborted, true);
  assert.equal(results.length, 1);
  assert.match(results[0].message, /at least one/);
  assert.equal(validation.plan, null);
  assert.equal(validation.pending, false);
});

test("a failed model switch keeps the draft and a final close stops a multi-part save after the in-flight write", async t => {
  const session = await editor();
  const { draft } = session;
  draft.fields = [];
  session.track({ outputs: true });
  const delayed = delayedRequest();
  const transport = t.mock.method(globalThis, "fetch", (path, options) => options.method === "PUT"
    ? delayed.fetch() : Promise.resolve(Response.json({}, { status: 503 })));
  await assert.rejects(session.open("other", { description }), { status: 503 });
  assert.equal(session.opening, false);
  assert.equal(session.draft, draft);
  assert.equal(session.dirty(created.name), true);
  const pending = session.save("Rename");
  await delayed.started;
  session.clear();
  delayed.deliver(Response.json({ ...created, name: "Rename", revision: 4 }));
  await assert.rejects(pending, { name: "AbortError" });
  assert.deepEqual(transport.mock.calls.map(call => call.arguments[1].method), ["GET", "PUT"]);
  assert.equal(session.model, null);
});

test("only selected fields, positions and internal keys seed a model, and unrelated drift leaves saves independent", async t => {
  const live = structuredClone(inspected);
  live.tables.push({ name: "tags", columns: [{ name: "label" }] }, { name: "other", columns: [{ name: "id" }] });
  live.positions = live.tables.map(({ name }, i) => ({ name, x: i, y: -1 }));
  live.relationships.push({ id: "link", sourceTable: "notes", targetTable: "tags" },
    { id: "outside", sourceTable: "notes", targetTable: "other" });
  const selection = new Map([["notes", new Set(["title"])], ["tags", new Set(["label"])]]);
  const subset = modelFromCatalog("Notes", "a", "main", live, selection);
  assert.deepEqual(subset.definition.edges.map(edge => edge.id), ["link"]);
  assert.deepEqual(subset.layout.positions.map(item => item.id), ["notes", "tags"]);
  assert.equal(subset.explore.fields[0].column, "title");
  assert.throws(() => modelFromCatalog("Notes", "a", "main", live, new Map()), /Choose/);
  selection.get("notes").add("hidden");
  assert.throws(() => modelFromCatalog("Notes", "a", "main", live, selection), /unavailable/);
  const saved = { ...created, ...subset };
  saved.definition.sourceContract = { scope: "model", tables: [], relationships: [] };
  live.fingerprint = "v2";
  live.relationships.push({ ...live.relationships[0], id: "later" });
  const writes = [];
  t.mock.method(globalThis, "fetch", (path, options) => {
    if (options.method === "GET") return Promise.resolve(Response.json(path.includes("catalog") ? live : saved));
    writes.push(path.split("/").at(-1));
    return Promise.resolve(Response.json({ ...saved, layout: JSON.parse(options.body).layout, layoutRevision: 6 }));
  });
  const session = createModelSession();
  await session.open(saved.id, { description });
  session.captureLayout();
  session.track();
  assert.equal(session.dirty(saved.name), false);
  assert.deepEqual(session.draft.edges, subset.definition.edges);
  session.draft.nodes[0].x += 1;
  await session.save(saved.name);
  assert.deepEqual(writes, ["layout"]);
});

test("adding one table connects only its own paths and retains previously chosen roles", () => {
  const draft = {
    nodes: ["notes", "tags", "new"].map(id => ({ id, table: id })).concat({ id: "alias", table: "notes" }),
    edges: [], fields: [], exposedFields: [],
  };
  const catalog = {
    tables: [], relationships: ["tags", "new"].map(targetTable => ({ id: targetTable, sourceTable: "notes", targetTable })),
  };
  ensureSourceConnections(draft, catalog, new Map([["notes", "notes"], ["tags", "tags"], ["new", "new"]]), "new");
  assert.deepEqual(draft.edges.map(e => [e.source, e.target, e.enabled]), [["notes", "new", false], ["alias", "new", false]]);
  const before = structuredClone(draft);
  reconcileSourceCatalog(draft, catalog);
  assert.deepEqual(draft, before);
});
