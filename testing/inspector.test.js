import assert from "node:assert/strict";
import { test } from "node:test";
import { expressionRange, resultGrain } from "../src/schemii/common/web/assets/query-story.js";
import { createConsolePaging } from "../src/schemii/schemii/web/assets/console-paging.js";

test("view outputs highlight complete expressions across line breaks and quoted spaces", () => {
  const value = "STRING_AGG(\n    terms.name,\n    ',  ' ORDER BY terms.name\n  )";
  const sql = `SELECT other_id, id, ${value} AS names FROM terms`;
  assert.equal(sql.slice(...expressionRange(sql, "string_agg(terms.name, ',  ' ORDER BY terms.name)")), value);
  assert.equal(expressionRange(sql, "id")[0], sql.indexOf("id, STRING_AGG"));
  assert.equal(expressionRange(sql, "', '"), null);
  assert.equal(resultGrain({ grouping: ["a", "b", "c", "d"].map(expression => ({ expression })) }), "One row per a + b + c + d");
});

test("a late Stop explains released pages without hiding available rows or unrelated failures", async () => {
  const replay = { code: "console_result_replay_required" };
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
  assert.equal((await read(Promise.resolve(true), replay)).resultSet.cancellation.code, "console_result_released");
  assert.equal((await read(Promise.resolve(true))).page, page);
  assert.deepEqual(errors, []);
  await read(undefined, replay);
  await read(Promise.resolve(false), replay);
  const denied = { code: "denied" };
  await read(Promise.resolve(true), denied);
  assert.deepEqual(errors, [replay, replay, denied]);
});
