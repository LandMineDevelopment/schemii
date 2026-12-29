import assert from "node:assert/strict";
import { test } from "node:test";
import { designToCatalog } from "../src/schemii/schemii/web/assets/design-projection.js";
import { createDesignTable } from "../src/schemii/schemii/web/assets/design.js";
import { migrationCanApply } from "../src/schemii/schemii/web/assets/migration-review.js";
import { reviewAdoption } from "../src/schemii/schemii/web/assets/migration-adoption.js";
import {
  comparisonStatus, migrationConfirmation, migrationDestination, migrationReceipt,
} from "../src/schemii/schemii/web/assets/migration-status.js";

test("desired checks and indexes do not claim PostgreSQL validation", () => {
  const table = { id: "t", name: "items", columns: [], keys: [],
    checks: [{ expression: "missing > 0" }], indexes: [{ columnIds: [], predicate: "missing > 0" }] };
  const content = { tables: [table], views: [], functions: [], relationships: [] };
  const [projected] = designToCatalog({}, { content }).tables;
  assert.equal(projected.checks[0].validated, undefined);
  assert.equal(projected.indexes[0].valid, undefined);
});

test("changing a column type cannot silently save an incompatible identity", () => {
  for (const identity of ["always", "by_default"]) {
    const create = dataType => createDesignTable("items", [{ name: "id", dataType, identity }]);
    for (const kind of ["text", "bigint[]", "serial", '"INT4"']) assert.throws(() => create(kind), /Identity/);
    for (const kind of ["smallint", "integer", "INT", "bigint", "pg_catalog.int4", "int8"]) {
      assert.equal(create(kind).columns[0].identity, identity);
    }
  }
});

test("one-step migration approvals name the reviewed destination, operation and object", () => {
  const workspace = { connectionId: "test", database: "books", namespace: "public" };
  const connections = [{ id: "test", name: "Library" }];
  const destination = migrationDestination({ workspace, connections });
  assert.equal(destination, "Library · books.public");
  connections.push({ id: "other", name: "Library" });
  assert.equal(migrationDestination({ workspace, connections }), "Library · test · books.public");
  for (const [objectKind, objectPath] of [["table", "tables.items"], ["index", "tables.items.indexes.tag_idx"]]) {
    const steps = [{ operation: "create", objectKind, objectPath }];
    const plan = { status: "reviewable", applyCapable: true, steps, destination };
    const prompt = migrationConfirmation(plan);
    assert.ok(prompt.includes(destination) && prompt.includes(`Create ${objectKind} · ${objectPath}`));
    assert.equal(migrationCanApply({ plan }), true);
    plan.blockingDifferences = [{ code: "recursive_reference" }];
    assert.equal(migrationCanApply({ plan }), false);
  }
});

test("multiple changes keep destination, count and risk acknowledgements visible", () => {
  const destination = migrationDestination({ workspace: { connectionId: "private", database: "a.b", namespace: "c" } });
  const prompt = migrationConfirmation({ destination, steps: [{}, {}], destructive: true,
    requiresExternalChangeAcknowledgement: true, columnOrderRebuilds: [{ selected: true }] });
  assert.match(prompt, /private · "a\.b"\.c/);
  assert.match(prompt, /2 reviewed changes/);
  assert.match(prompt, /destructive changes.*preserved external changes.*physical column reconstruction/);
});

test("the comparison distinguishes pending, submitted and synchronized states", () => {
  const plan = { id: "initial", status: "reviewable", complete: true, steps: [{}] };
  const execution = { id: "run", planId: "initial", status: "reserved" };
  assert.equal(comparisonStatus(plan, false, null)[0], "Reviewable");
  assert.equal(comparisonStatus(plan, true, null)[0], "Submitting");
  assert.deepEqual(comparisonStatus(plan, false, execution), ["Submitted", "1 change submitted for execution", "active"]);
  const refreshed = { ...plan, id: "updated", steps: [] };
  assert.deepEqual(comparisonStatus(refreshed, false, execution), ["No changes", "PostgreSQL is up to date", ""]);
  assert.equal(comparisonStatus({ ...refreshed, columnOrderRebuilds: [{}] }, false, execution)[0], "Optional");
  assert.equal(comparisonStatus({ ...refreshed, status: "blocked" }, false, execution)[0], "Blocked");
});

test("only the matching committed receipt keeps a read-only change and destination", () => {
  const steps = [{ operation: "create", objectKind: "table", objectPath: "tables.items", sql: "CREATE TABLE ..." }];
  const plan = { id: "initial", steps, destination: "Library · books.public", reviewDigest: "digest" };
  const execution = { id: "run", planId: "initial", commitOutcome: "committed" };
  assert.deepEqual(migrationReceipt(plan, execution), {
    id: "run", change: "Create table · tables.items", destination: plan.destination,
  });
  assert.equal(migrationReceipt(plan, { ...execution, commitOutcome: "rolled_back" }), null);
  assert.equal(migrationReceipt({ ...plan, id: "other" }, execution), null);
});

test("only a fresh, compatible review of this destination can offer workspace adoption", () => {
  const target = { connectionId: "books", database: "library", namespace: "inventory" };
  const context = { workspace: { ...target, id: "catalog", revision: 1 }, design: { revision: 3 } };
  const adoption = { ...target, designChanges: [], baselineChanges: [{ objectPath: "item.price", before: null, after: 0 }] };
  const plan = { id: "review", workspaceId: "catalog", workspaceRevision: 1, designRevision: 3, adoption,
    complete: true, applyCapable: false, status: "reviewable", driftStatus: "compatible", reviewDigest: "reviewed",
    expiresAt: new Date(Date.now() + 60_000).toISOString(), steps: [], conflicts: [], blockingDifferences: [] };
  assert.equal(reviewAdoption(plan, context), adoption);
  assert.equal(migrationCanApply({ plan, confirmExternalChanges: true }), false);
  assert.equal(comparisonStatus(plan, true)[0], "Saving");
  for (const patch of [
    { status: "blocked" }, { status: "claimed" }, { complete: false }, { steps: [{}] }, { conflicts: [{}] },
    { blockingDifferences: [{}] }, { driftStatus: "conflicting" }, { reviewDigest: "" }, { adoption: undefined },
    { adoption: null }, { adoption: { ...adoption, baselineChanges: [] } }, { driftStatus: "none" },
    { adoption: { ...adoption, baselineChanges: [{ objectPath: "item.price", after: 0 }] } },
  ]) assert.equal(reviewAdoption({ ...plan, ...patch }, context), null);
  for (const patch of [{ expiresAt: "invalid" }, { expiresAt: new Date(0).toISOString() },
    { designRevision: 4 }, { designFingerprint: "changed" }, { workspaceRevision: 2 }, { workspaceId: "other" },
    ...Object.keys(target).map(key => ({ adoption: { ...adoption, [key]: "other" } })),
  ]) assert.throws(() => reviewAdoption({ ...plan, ...patch }, context), /expired|changed/);
  // A legacy review can report compatible drift without a save contract.
  assert.equal(comparisonStatus({ ...plan, adoption: null })[0], "Live changes");
});
