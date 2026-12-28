import assert from "node:assert/strict";
import test from "node:test";
import { executionFailure } from "../src/schemii/schemii/web/assets/sql-console.js";
import { createSnapshotReader } from "../src/schemii/schemii/web/assets/snapshot-reads.js";

test("capacity errors keep the server guidance and never override transaction warnings", () => {
  const receipt = { status: "failed", errorCode: "postgres_connection_capacity_reached", errorMessage: "Wait for a slot." };
  const busy = executionFailure(receipt);
  assert.equal(busy.title, "Schemii is busy");
  assert.equal(busy.message, receipt.errorMessage);
  for (const status of ["uncertain", "partial_committed"]) {
    assert.equal(executionFailure({ ...receipt, status }).mark, "CHECK TRANSACTION");
  }
  assert.equal(executionFailure({ ...receipt, status: "cancelled" }).cancelled, true);
  assert.equal(executionFailure({ status: "failed", errorStatementIndex: 1 }).message.startsWith("Statement 2."), true);
});

test("a busy file read retires its reservation and can run again without invalidating access", async () => {
  let state, attempts = 0;
  const retired = [];
  const workspace = { id: "diagram" };
  const reader = createSnapshotReader({
    reserve: async () => ({ readId: `read_${++attempts}`, expiresInSeconds: 10 }),
    run: async () => { throw Object.assign(new Error(), { status: 503, code: "snapshot_busy" }); },
    retire: async (_, id) => retired.push(id),
  }, { workspace: () => workspace, render: value => { state = value; }, invalidate: assert.fail });
  const body = { operation: "query", sql: "SELECT 1" };
  await reader.run(body);
  assert.equal(attempts, 1);
  assert.match(state.notice, /busy.*again/);
  assert.equal(state.busy, null);
  await reader.run(body);
  assert.deepEqual(retired, ["read_1", "read_2"]);
});
