import assert from "node:assert/strict";
import { test } from "node:test";
import { canReadSnapshot, createSnapshotSession, snapshotReadGranted, snapshotStatus } from "../src/schemii/schemii/web/assets/snapshot-workspaces.js";
import { resizeSnapshotCanvas } from "../src/schemii/schemii/web/assets/snapshot-diagram.js";
import { coverageWarnings } from "../src/schemii/schemii/web/assets/snapshot-coverage.js";
import { typedBatch } from "../src/schemii/schemii/web/assets/working-import.js";

const workspace = {
  id: "sw_test", name: "Archive", access: "granted", revision: 1, updatedAt: "2026-01-01T00:00:00Z",
  connectionId: "file_notes", connectionRevision: 1, mode: "read_only", generation: "1",
  backend: "sqlite", namespace: "main", database: "notes", fingerprint: "schema",
};
const profile = { ...workspace, id: workspace.connectionId, canQuery: true };
const catalog = {
  version: 1, namespace: "main", fingerprint: workspace.fingerprint, objects: [], relationships: [],
  warnings: ["table_constraints_in_sql"],
};
const view = { workspace, catalog, canDesign: true, tables: [] };

async function openDiagram(api) {
  const session = createSnapshotSession({
    list: () => ({ profiles: [profile], workspaces: [workspace] }), open: () => view, ...api,
  }, () => {});
  await session.refresh();
  await session.open(workspace);
  assert.equal(session.state.view, view);
  return session;
}

test("a failed comparison explains the fallback once and a single retry restores live reads", async () => {
  let attempts = 0;
  const session = await openDiagram({
    compare() {
      if (++attempts === 1) throw new Error("Unavailable");
      return { state: "current", savedFingerprint: workspace.fingerprint };
    },
  });
  await session.compare();
  const message = snapshotStatus(session.state);
  assert.equal(message.match(/Showing the saved diagram/g)?.length, 1);
  assert.match(message, /1 coverage warning in Details/);
  assert.match(coverageWarnings.get(catalog.warnings[0]), /CREATE TABLE.*Explorer.*Native SQL/);
  assert.equal(canReadSnapshot(session.state), false);
  assert.equal(snapshotReadGranted(session.state), true);
  assert.equal(snapshotReadGranted({ ...session.state, live: { ...profile, canQuery: false } }), false);
  const retry = session.compare();
  assert.equal(snapshotReadGranted(session.state), true);
  assert.equal(session.compare(), undefined);
  assert.equal(canReadSnapshot(session.state), false);
  await retry;
  assert.equal(attempts, 2);
  assert.equal(canReadSnapshot(session.state), true);
  assert.doesNotMatch(snapshotStatus(session.state), /unavailable/);
});

test("design and layout saves share server timestamps without replacing the displayed catalog", async () => {
  const updatedAt = "2026-01-01T00:02:00Z";
  const layoutTime = "2026-01-01T00:03:00Z";
  const sql = "CREATE TABLE notes(id INTEGER, memo TEXT)";
  const original = {
    workspaceId: workspace.id, sourceFingerprint: workspace.fingerprint, revision: 1, saved: false,
    unavailableReason: null, canEdit: true, canExportSql: true, updatedAt: workspace.updatedAt,
    document: { version: 1, engine: "sqlite", namespace: "main",
      objects: [{ kind: "table", name: "notes", sql: "CREATE TABLE notes(id INTEGER)" }] },
    eligibility: [{ ordinal: 0, role: "definition", editable: true, reason: null }],
  };
  const session = await openDiagram({
    design: () => original,
    saveDesign: (_, body) => ({ ...original, saved: true, revision: 2, updatedAt,
      document: { ...original.document, objects: body.edits } }),
    saveLayout: (_, body) => ({ ...view, catalog: { ...catalog }, tables: body.tables,
      workspace: { ...workspace, revision: body.expectedRevision + 1, updatedAt: layoutTime } }),
  });
  await session.openDesign();
  session.design.edit(sql);
  await session.design.save();
  session.closeDesign();
  assert.equal(session.state.view.workspace.updatedAt, updatedAt);
  assert.equal(session.state.view.catalog, catalog);
  session.move();
  await session.save([{ name: "notes", x: 10, y: 20 }]);
  assert.equal(session.state.view.workspace.revision, 3);
  assert.equal(session.state.view.workspace.updatedAt, layoutTime);
  assert.equal(session.state.view.catalog, catalog);
});

test("a narrower viewport refits offscreen cards and preserves a visible manual camera", () => {
  let fits = 0;
  let width = 1440;
  let right = 0;
  const canvas = {
    canvas: { getBoundingClientRect: () => ({ width, height: 600, left: 0, right: width, top: 0, bottom: 600 }) },
    cards: new Map([["notes", { getBoundingClientRect: () => ({ left: 640, right: 940, top: 80, bottom: 150 }) }]]),
    getViewportInsets: () => ({ right }), viewport: { flushView() {} }, refreshGeometry() {}, fit() { fits++; },
  };
  resizeSnapshotCanvas(canvas);
  assert.equal(fits, 0);
  width = 390;
  resizeSnapshotCanvas(canvas);
  assert.equal(fits, 1);
  width = 960;
  right = 360;
  resizeSnapshotCanvas(canvas);
  assert.equal(fits, 2);
  width = 0;
  resizeSnapshotCanvas(canvas);
  assert.equal(fits, 2);
});

test("the import budget includes an eight-byte row ID and counts UTF-8 bytes", () => {
  const columns = [{ name: "text", affinity: "TEXT" }];
  const parse = text => typedBatch({ name: "notes", columns }, columns, text);
  const limit = "é".repeat(32764);
  assert.equal(parse(limit).rows[0][0].value, limit);
  assert.throws(() => parse(limit + "a"), /64 KiB limit including its row ID/);
});
