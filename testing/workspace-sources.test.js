import assert from "node:assert/strict";
import { test } from "node:test";
import { sourceDescriptions, workspaceDiscovery } from "../src/schemii/schemii/web/assets/workspace-sources.js";
import { createSnapshotSession } from "../src/schemii/schemii/web/assets/snapshot-workspaces.js";

const server = {
  profile: { id: "pg_books", name: "Books", backend: "postgresql", revision: 1,
    host: "catalog.example", port: 5432, database: "books", username: "private_user", password: "private_password" },
  database: "books", namespace: null, mode: "server", available: true,
  actions: ["inspect_catalog", "list_namespaces", "test_connection"],
};
const file = {
  profile: { id: "file_books", name: "Books", backend: "duckdb", revision: 4,
    resourceId: "resource_notes", path: "/private_mount/notes", token: "private_token" },
  database: "resource_notes", namespace: "warehouse", generation: "9223372036854775807",
  mode: "read_only", available: true, actions: ["inspect_catalog", "console_read", "explain"],
};
const copy = {
  profile: { id: "work_books", name: "Books", backend: "sqlite", revision: 3, writableId: "writable_books" },
  database: "writable_books", namespace: "main", generation: null, canReview: true,
  mode: "read_write", available: true, actions: ["inspect_catalog", "migration_review", "browse_rows", "bulk_import"],
};
const discover = (...connections) => workspaceDiscovery({ actorId: "reader", connections });

test("one discovery preserves server and managed capabilities without granting unavailable operations", () => {
  const { connections, working } = discover(server, file, copy,
    { ...copy, profile: { ...copy.profile, id: "work_offline" }, available: false, canCheckOutcome: true },
    { ...server, profile: { ...server.profile, id: "pg_limited" }, actions: ["inspect_catalog"] },
    { ...file, database: "wrong_resource" }, { ...file, generation: "9223372036854775808" });
  assert.deepEqual(connections.map(item => item.id), ["pg_books", "file_books", "work_books", "work_offline", "pg_limited"]);
  const [schema, snapshot, editable, offline, limited] = connections;
  assert.ok(schema.canTest && schema.canInspect);
  assert.ok(snapshot.canQuery && snapshot.canExplain && !snapshot.canImport && !snapshot.canBrowse);
  assert.ok(editable.canPlan && editable.canImport && editable.canBrowse && !editable.canRebuild && !editable.allowRowUpdates);
  assert.ok(!offline.canInspect && !offline.canBrowse && !offline.canPlan && !offline.canImport);
  assert.ok(!limited.canInspect);
  assert.deepEqual(working, [editable, offline]);
  assert.doesNotMatch(JSON.stringify(connections), /private_(password|mount|token)/);
  const labels = sourceDescriptions(connections);
  for (const profile of connections) assert.equal(labels.get(profile.id).engine, profile.backend);
  assert.match(labels.get(snapshot.id).source, /Read-only · warehouse · Gen 9223372036854775807/);
  assert.match(labels.get(offline.id).reason, /Unavailable/);
  assert.match(labels.get(limited.id).reason, /No schema access/);
});

test("matching public labels remain distinct without credentials, URLs, private paths or raw host strings", () => {
  const url = "postgres://private_user:private_password@server/db?token=private_token";
  const { connections } = discover(server, { ...server, profile: { ...server.profile, id: "pg_twin" } },
    { ...server, database: url, profile: { ...server.profile, id: "pg_bad", database: url, name: url, host: url } }, file);
  const labels = sourceDescriptions(connections);
  assert.match(labels.get("pg_books").source, /catalog.example:5432 · books/);
  assert.notEqual(labels.get("pg_books").name, labels.get("pg_twin").name);
  assert.doesNotMatch(JSON.stringify([...labels.values()]), /private_|token=|:\/\//);
});

test("compact file details and duplicate profile references remain unique even with matching suffixes", () => {
  const ids = ["file_11111111111122222222", "file_33333333333322222222"];
  const descriptions = ids.map(id => ({ ...file, namespace: "main", generation: "3",
    profile: { ...file.profile, resourceId: "resource_222222222222", id }, database: "resource_222222222222" }));
  const labels = sourceDescriptions(discover(...descriptions).connections);
  assert.equal(labels.get(ids[0]).source, "Read-only · main · Gen 3 · …22222222");
  assert.notEqual(labels.get(ids[0]).name, labels.get(ids[1]).name);
});

test("a registered file adapter and a working copy open exact references through the existing diagram session", async t => {
  const storage = Object.getOwnPropertyDescriptor(globalThis, "localStorage");
  Object.defineProperty(globalThis, "localStorage", { configurable: true, value: {} });
  t.after(() => storage ? Object.defineProperty(globalThis, "localStorage", storage) : delete globalThis.localStorage);
  const extra = { ...file, profile: { ...file.profile, backend: "sample_engine" } };
  for (const profile of discover(extra, copy).connections) {
    let sent, finishListing;
    const session = createSnapshotSession({
      list: () => new Promise(resolve => { finishListing = resolve; }),
      inspect(body) {
        sent = body;
        return {
          workspace: { ...profile, id: "sw_books", access: "granted", connectionId: profile.id,
            connectionRevision: profile.revision, revision: 1, fingerprint: "v1" },
          catalog: { version: 1, namespace: profile.namespace, fingerprint: "v1", objects: [], relationships: [] },
          canDesign: false, tables: [],
        };
      },
    }, () => {});
    await session.inspect({ ...profile, canInspect: false });
    assert.equal(sent, undefined);
    const inventory = session.refresh();
    await session.inspect(profile);
    finishListing({ profiles: [], workspaces: [] });
    await inventory;
    assert.deepEqual(sent, { connectionId: profile.id, expectedConnectionRevision: profile.revision, generation: profile.generation });
    assert.equal(session.state.live, profile);
    assert.equal(session.state.actorId, "reader");
    assert.equal(session.state.view.canDesign, false);
  }
});

test("denied direct inspection clears the selected file and offers recovery", async () => {
  const session = createSnapshotSession({ inspect() { throw { status: 403 }; } }, () => {});
  await session.inspect(discover(file).connections[0]);
  assert.equal(session.state.view, null);
  assert.equal(session.state.live, null);
  assert.deepEqual(session.state.profiles, []);
  assert.match(session.state.notice, /Access.*Reload/);
});
