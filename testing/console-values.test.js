import assert from "node:assert/strict";
import { test } from "node:test";
import { serializeCsv } from "#common/csv.js";
import { displayDataCell } from "#common/data-grid.js";
import { timeoutText } from "#common/elapsed-time.js";

test("ambiguous text remains distinct in the grid and unmodified in CSV", () => {
  const values = [null, "", "   ", "a b", "a  b", "a\nb", "a\tb", "\\N", { ok: true }];
  assert.equal(new Set(values.map(displayDataCell)).size, values.length);
  assert.equal(displayDataCell("a\nb"), '"a\\nb"');
  assert.equal(serializeCsv(values.map((_, i) => i), [values]).split("\r\n")[1],
    '\\N,"","   ","a b","a  b","a\nb","a\tb","\\\\N","{""ok"":true}"');
});

test("activity shows readable durations without rounding away the exact limit", () => {
  assert.equal(timeoutText("Statement", null, 900000), "Configured statement timeout: 15m 0.0s (900000 ms)");
  assert.equal(timeoutText("Lock", 0, 30000), "Lock timeout: unlimited");
  assert.equal(timeoutText("Lock", 125), "Lock timeout: 125 ms");
});
