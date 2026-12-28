import assert from "node:assert/strict";
import { test } from "node:test";
import { serializeCsv } from "#common/csv.js";
import { displayDataCell } from "#common/data-grid.js";
import { timeoutText } from "#common/elapsed-time.js";
import { createResultView } from "../src/schemii/schemii/web/assets/console-results.js";

test("another statement fetching a page blocks managed CSV but not local download", () => {
  let ready = false;
  const view = createResultView({ managedAvailable: () => ready });
  const tab = { page: {}, resultSet: {}, executionId: "run", summary: { id: "result" } };
  assert.equal(view.canDownload(tab), false);
  assert.equal(view.canDownload({ ...tab, rawSessionId: "session" }), true);
  ready = true;
  assert.equal(view.canDownload(tab), true);
  assert.equal(view.canDownload({ ...tab, loadingMore: true }), false);
  tab.resultSet.cancellation = {};
  assert.equal(view.canDownload(tab), false);
});

test("ambiguous text remains distinct in the grid and unmodified in CSV", () => {
  const values = [null, "", "   ", "a b", "a  b", "a\nb", "a\tb", "\\N", { ok: true }];
  const distinct = [...values, '""', '"a\\nb"', "NULL"];
  assert.equal(new Set(distinct.map(displayDataCell)).size, distinct.length);
  assert.equal(displayDataCell("a\nb"), '"a\\nb"');
  assert.equal(serializeCsv(values.map((_, i) => i), [values]).split("\r\n")[1],
    '\\N,"","   ","a b","a  b","a\nb","a\tb","\\\\N","{""ok"":true}"');
});

test("activity shows readable durations without rounding away the exact limit", () => {
  assert.equal(timeoutText("Statement", null, 900000), "Configured statement timeout: 15m 0.0s (900000 ms)");
  assert.equal(timeoutText("Lock", 0, 30000), "Lock timeout: unlimited");
  assert.equal(timeoutText("Lock", 125), "Lock timeout: 125 ms");
});
