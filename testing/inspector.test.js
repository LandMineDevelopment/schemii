import assert from "node:assert/strict";
import { test } from "node:test";
import { expressionRange, resultGrain } from "../src/schemii/common/web/assets/query-story.js";
import { createConsolePaging } from "../src/schemii/schemii/web/assets/console-paging.js";
import { createRelationDataSource } from "../src/schemii/schemii/web/assets/relation-data-source.js";
import { createRelationPages } from "../src/schemii/schemii/web/assets/relation-preview.js";

test("view outputs highlight complete expressions across line breaks and quoted spaces", () => {
  const value = "STRING_AGG(\n    terms.name,\n    ',  ' ORDER BY terms.name\n  )";
  const sql = `SELECT other_id, id, ${value} AS names FROM terms`;
  assert.equal(sql.slice(...expressionRange(sql, "string_agg(terms.name, ',  ' ORDER BY terms.name)")), value);
  assert.equal(expressionRange(sql, "id")[0], sql.indexOf("id, STRING_AGG"));
  assert.equal(expressionRange(sql, "', '"), null);
  assert.equal(resultGrain({ grouping: ["a", "b", "c", "d"].map(expression => ({ expression })) }), "One row per a + b + c + d");
});

test("a late Stop explains released pages without hiding available rows or unrelated failures", async () => {
  const page = { columns: [{ name: "id" }], rows: [[1]] };
  const errors = [];
  let current;
  const paging = createConsolePaging({
    api: { async getConsoleResultPage() { if (current.failure) throw current.failure; return page; } },
    results: new EventTarget(), request: (_, callback) => callback(),
    isCurrent: tab => tab === current, activeTab: () => current, display() {}, onError: error => errors.push(error),
  });
  async function read(stopped, failure) {
    current = { info: { stopped }, failure, summary: { id: "result" }, resultSet: {} };
    await paging.first(current);
    return current;
  }
  for (const code of ["console_result_replay_required", "console_result_gone"]) {
    const failure = { code };
    const stopped = await read(Promise.resolve(true), failure);
    assert.equal(stopped.resultSet.cancellation?.code, "console_result_released", code);
    assert.deepEqual(errors, []);
    await read(undefined, failure);
    await read(Promise.resolve(false), failure);
    assert.deepEqual(errors.splice(0), [failure, failure]);
  }
  assert.equal((await read(Promise.resolve(true))).page, page);
  assert.deepEqual(errors, []);
  const denied = { code: "denied" };
  await read(Promise.resolve(true), denied);
  assert.deepEqual(errors, [denied]);
});

function inspectorRows(api, getWorkspace) {
  const source = createRelationDataSource({ api, getWorkspace });
  const body = Object.assign(new EventTarget(), { querySelector: () => null });
  return createRelationPages({ body, source, visible: () => true, onChange() {} });
}

test("switching tables cancels both discovery and row requests, even if replies still arrive", async () => {
  const workspace = { id: "one", connectionId: "db", namespace: "demo" };
  const waiting = [];
  const pending = signal => new Promise(resolve => waiting.push({ signal, resolve }));
  const api = {
    listRelations: (_, { signal }) => pending(signal),
    getRelationRows: (_, ref, { signal }) => pending(signal),
  };
  const rows = inspectorRows(api, () => workspace);
  rows.reset({ name: "old" });
  const discover = rows.load();
  const first = { ref: "first", name: "first" };
  rows.reset(first);
  const page = rows.load();
  const next = { ref: "next", name: "next" };
  rows.reset(next);
  const current = rows.load();
  assert.deepEqual(waiting.map(job => job.signal.aborted), [true, true, false]);
  waiting[0].resolve({ relations: [{ name: "old", ref: "old" }] });
  waiting[1].resolve({ rows: [["stale"]] });
  await Promise.all([discover, page]);
  assert.equal(waiting.length, 3);
  assert.equal(rows.loading, true);
  waiting[2].resolve({ rows: [["fresh"]] });
  await current;
  assert.deepEqual(rows.page.rows, [["fresh"]]);
  assert.equal(rows.relation, next);
});

test("schema-only inspection reads nothing, retries missing relations and keeps pages on interruption", async () => {
  let workspace;
  const calls = [];
  const api = {
    listRelations: async () => ({ relations: calls.push("search") === 1 ? [] : [{ name: "items", ref: "ref" }] }),
    async getRelationRows(id, ref, { cursor }) {
      calls.push([id, ref, cursor]);
      if (calls.length === 4) throw new Error("Interrupted");
      return cursor ? { rows: [[2]] } : { rows: [[1]], nextCursor: "more" };
    },
  };
  const rows = inspectorRows(api, () => workspace);
  rows.reset({ name: "items" });
  await rows.load();
  assert.deepEqual(calls, []);
  workspace = { id: "one", connectionId: "db", namespace: "demo" };
  await rows.load();
  assert.equal(rows.page, null);
  await rows.load();
  const first = rows.page;
  const preview = inspectorRows(api, () => workspace);
  preview.reset(rows.relation, first);
  await preview.load();
  assert.equal(preview.page, first);
  await preview.load();
  assert.deepEqual(preview.page.rows, [[1], [2]]);
  assert.deepEqual(rows.page.rows, [[1]]);
  assert.deepEqual(calls, ["search", "search", ["one", "ref", null], ["one", "ref", "more"], ["one", "ref", "more"]]);
});
