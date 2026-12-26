import assert from "node:assert/strict";
import { test } from "node:test";
import { parseQueryPlan } from "#common/query-plan.js";

const columns = ["id", "parent", "notused", "detail"];
const postgres = value => parseQueryPlan({ columns: [{ name: "QUERY PLAN" }], rows: [[value]] }, "postgresql");

test("PostgreSQL preserves zero estimates and distinguishes an unexecuted node", () => {
  const raw = [{ "Planning Time": 0, Plan: {
    "Node Type": "Limit", "Total Cost": 0, "Plan Rows": 0,
    Plans: [{ "Node Type": "Seq Scan", "Actual Loops": 0, "Actual Rows": 0 }],
  } }];
  const plan = postgres(JSON.stringify(raw));
  assert.equal(plan.version, 1);
  assert.deepEqual(JSON.parse(plan.raw), raw);
  assert.equal(plan.planningMs, 0);
  assert.deepEqual(plan.nodes.map(node => node.metrics), [{ Cost: 0, "Est. rows": 0 }, { Loops: 0 }]);
});

test("SQLite orders parents before children and preserves sibling order and opaque labels", () => {
  const rows = [[7, 2, 0, "first"], [2, 0, 0, "parent"], [9, 0, 0, "root"], [5, 2, 0, "SCAN <name>"]];
  const plan = parseQueryPlan({ columns, rows }, "sqlite");
  assert.deepEqual(plan.nodes.map(node => [node.id, node.parent]), [[2, null], [7, 2], [5, 2], [9, null]]);
  assert.equal(plan.nodes[2].label, "SCAN <name>");
  assert.ok(plan.nodes.every(node => node.metrics === undefined));
});

test("Unrecognized formats and disconnected nodes expose raw data without a partial tree", () => {
  const root = [1, 0, 0, "root"];
  for (const plan of [
    postgres("invalid JSON"),
    parseQueryPlan({ columns, rows: [root], version: 2 }, "sqlite"),
    parseQueryPlan({ columns: [...columns, "extra"], rows: [[...root, 1]] }, "sqlite"),
    parseQueryPlan({ columns, rows: [root, [2, 3, 0, "orphan"]] }, "sqlite"),
    parseQueryPlan({ columns, rows: [root, [2, 3, 0, "a"], [3, 2, 0, "b"]] }, "sqlite"),
  ]) {
    assert.deepEqual(plan.nodes, []);
    assert.ok(plan.raw);
    assert.equal(plan.truncated, false);
  }
});

test("Incomplete, deep, wide and oversized plans keep only bounded UTF-8 output", () => {
  for (const page of [
    { rows: [[1, 0, 0, "root"]], truncated: true },
    { rows: Array.from({ length: 33 }, (_, i) => [i + 1, i, 0, "child"]) },
    { rows: Array.from({ length: 501 }, (_, i) => [i + 1, 0, 0, "root"]) },
    { rows: [[1, 0, 0, "🪷".repeat(65536)]] },
  ]) {
    const plan = parseQueryPlan({ columns, ...page }, "sqlite");
    assert.equal(plan.truncated, true);
    assert.deepEqual(plan.nodes, []);
    assert.ok(plan.raw && Buffer.byteLength(plan.raw) <= 256 * 1024);
    assert.equal(Buffer.from(plan.raw).toString(), plan.raw);
  }
});
