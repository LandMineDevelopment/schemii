import test from "node:test";
import assert from "node:assert/strict";
import { modelFromCatalog } from "#model/model-draft.js";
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
async function editor() {
  const session = createModelSession();
  await session.open(created.id, { created, inspected, description });
  session.captureLayout();
  session.track();
  return session;
}

test("a superseded source lookup cannot replace the selected model or its permissions", async t => {
  let deliver;
  const transport = t.mock.method(globalThis, "fetch", path => path.endsWith(created.id)
    ? Promise.resolve(Response.json(created)) : new Promise(resolve => { deliver = resolve; }));
  const session = await editor();
  assert.equal(transport.mock.callCount(), 0);
  const old = session.open(created.id, { description });
  assert.equal(transport.mock.callCount(), 2);
  const other = { ...created, id: "restricted" };
  await session.open(other.id, { created: other, inspected, description: { ...description, actions: [] } });
  deliver(Response.json(inspected));
  await old;
  assert.equal(session.model.id, other.id);
  assert.equal(session.catalog.previewAccess.canExplain, false);
});

test("a layout save keeps the live editor, a later Explore conflict keeps the accepted definition and unsaved draft", async t => {
  const session = await editor();
  const { draft } = session;
  const writes = [];
  let saved = created;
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
  assert.equal(session.model.definition.exposedFields.length, 1);
  assert.equal(session.definitionDirty("Public notes"), false);
  assert.equal(session.conflicted, true);
  assert.equal(session.dirty("Public notes"), true);
  assert.equal(session.draft.limit, 5);
});

test("clearing outputs supersedes a delayed plan even when the transport ignores cancellation", async t => {
  const { model, draft } = await editor();
  const results = [];
  const validation = createPreviewValidation(result => results.push(result));
  let deliver;
  const transport = t.mock.method(globalThis, "fetch", () => new Promise(resolve => { deliver = resolve; }));
  const stale = validation.schedule(model, draft, true);
  draft.fields = [];
  await validation.schedule(model, draft);
  deliver(Response.json({ sql: "old" }));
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
  let deliver;
  const transport = t.mock.method(globalThis, "fetch", (path, options) => options.method === "PUT"
    ? new Promise(resolve => { deliver = resolve; }) : Promise.resolve(Response.json({}, { status: 503 })));
  await assert.rejects(session.open("other", { description }), { status: 503 });
  assert.equal(session.opening, false);
  assert.equal(session.draft, draft);
  assert.equal(session.dirty(created.name), true);
  const pending = session.save("Rename");
  session.clear();
  deliver(Response.json({ ...created, name: "Rename", revision: 4 }));
  await assert.rejects(pending, { name: "AbortError" });
  assert.deepEqual(transport.mock.calls.map(call => call.arguments[1].method), ["GET", "PUT"]);
  assert.equal(session.model, null);
});
