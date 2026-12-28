import assert from "node:assert/strict";
import { test } from "node:test";
import { createDesignTable, designToCatalog } from "../src/schemii/schemii/web/assets/design.js";
import {
  migrationCanApply, migrationConfirmation, migrationDestination,
} from "../src/schemii/schemii/web/assets/migration-review.js";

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
