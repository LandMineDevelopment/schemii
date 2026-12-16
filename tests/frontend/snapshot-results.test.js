import assert from "node:assert/strict";
import test from "node:test";
import { renderSnapshotPage, validSnapshotPage } from "../../src/schemii/schemii/web/assets/snapshot-results.js";

const cells = [
  { storageClass: "integer", value: "-9223372036854775808" },
  { storageClass: "integer", value: "9223372036854775807" },
  { storageClass: "real", value: "1.0e+22" },
  { storageClass: "text", value: "NULL" },
  { storageClass: "null", value: null },
  { storageClass: "text", value: "  <script>\n hello\0 " },
  { storageClass: "text", value: "" },
  { storageClass: "blob", previewHex: "01ef".repeat(16), byteLength: 3000, truncated: true },
  { storageClass: "blob", previewHex: "", byteLength: 0, truncated: false },
];
const page = {
  columns: ["A", "A", "a", "  ", "", "<th>", "__proto__", "  中", "bytes"],
  rows: [cells], offset: 50, limit: 50, totalRows: 51, hasMore: false, stableKey: true, possiblyIncomplete: false,
};

class Node {
  children = [];
  attributes = {};
  dataset = {};
  constructor(tag) { this.tag = tag; }
  append(...nodes) { this.children.push(...nodes); }
  replaceChildren(...nodes) { this.children = nodes; }
  setAttribute(key, value) { this.attributes[key] = value; }
}

function fixture(t) {
  const previous = globalThis.document;
  globalThis.document = { createElement: tag => new Node(tag) };
  t.after(() => { if (previous) globalThis.document = previous; else delete globalThis.document; });
  return new Node("div");
}

test("semantic result cells retain exact duplicate and blank labels by position, storage class and wire spelling", t => {
  assert.equal(validSnapshotPage(page, 50), true);
  const grid = fixture(t);
  renderSnapshotPage(grid, page);
  const [head, body] = grid.children[0].children;
  const headers = head.children[0].children.slice(1);
  assert.deepEqual(headers.map(th => th.children[1].textContent), page.columns);
  assert.deepEqual(headers.map(th => th.children[0].textContent), page.columns.map((_, i) => `#${i + 1}`));
  assert.ok(headers.every(th => th.attributes.scope === "col"));
  const [number, ...values] = body.children[0].children;
  assert.equal(number.attributes.scope, "row");
  assert.equal(number.textContent, "51");
  assert.deepEqual(values.map(td => td.dataset.type), cells.map(cell => cell.storageClass));
  assert.deepEqual(values.map(td => td.children[0].textContent), [
    "-9223372036854775808", "9223372036854775807", "1.0e+22", "NULL", "NULL", "  <script>\n hello\0 ", "",
    "0x" + "01ef".repeat(16) + "…", "0x",
  ]);
  assert.equal(values[3].children[1].textContent, "text");
  assert.equal(values[4].children[0].tag, "em");
  assert.match(values[7].children[1].textContent, /3000 bytes · preview/);
  assert.doesNotMatch(values[8].children[1].textContent, /preview/);
  renderSnapshotPage(grid, null);
  assert.equal(grid.children.length, 0);
});

test("a zero-row result keeps column evidence and replaces prior values", t => {
  const grid = fixture(t);
  renderSnapshotPage(grid, page);
  const empty = { ...page, offset: 0, totalRows: 0, rows: [] };
  assert.equal(validSnapshotPage(empty, 0), true);
  renderSnapshotPage(grid, empty);
  assert.equal(grid.children.length, 1);
  assert.equal(grid.children[0].children[0].children[0].children.length, page.columns.length + 1);
  assert.equal(grid.children[0].children[1].children.length, 0);
});

test("reject displaced, inconsistent, unbounded or malformed result deliveries before rendering", () => {
  for (const patch of [
    { offset: 51 }, { limit: 100 }, { totalRows: 1001 }, { totalRows: 52 }, { hasMore: true }, { stableKey: null },
    { rows: [] }, { rows: [cells, cells] }, { rows: [cells.slice(1)] }, { columns: [null, ...page.columns.slice(1)] },
    { columns: Array(65).fill("t"), rows: [Array(65).fill(cells[0])] },
  ]) assert.equal(validSnapshotPage({ ...page, ...patch }, 50), false);
  for (const cell of [null, {}, { storageClass: "integer", value: 9223372036854775807 },
    { storageClass: "text", value: "x".repeat(65537) }, { storageClass: "null", value: "NULL" },
    { ...cells[7], previewHex: "00".repeat(33) }, { ...cells[7], previewHex: "ZZ".repeat(32) },
    { ...cells[7], truncated: false }]) {
    assert.equal(validSnapshotPage({ ...page, rows: [[cell, ...cells.slice(1)]] }, 50), false);
  }
  assert.equal(validSnapshotPage(page, 50, { ...page, columns: [...page.columns].reverse() }), false);
  assert.equal(validSnapshotPage(page, 50, { ...page, totalRows: 50 }), false);
});
