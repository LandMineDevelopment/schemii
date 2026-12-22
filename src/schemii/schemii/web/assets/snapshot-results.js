import { element, replace } from "#common/dom.js";
import { SNAPSHOT_PAGE_SIZE } from "./api.js";

function validCell(cell) {
  switch (cell?.storageClass) {
    case "integer":
    case "real":
    case "text":
      return typeof cell.value === "string" && cell.value.length <= 65536;
    case "null":
      return cell.value === null;
    case "blob":
      return Number.isInteger(cell.byteLength) && cell.byteLength >= 0 && cell.byteLength <= 65536
        && typeof cell.previewHex === "string" && cell.previewHex.length === Math.min(cell.byteLength, 32) * 2
        && /^[a-f0-9]*$/i.test(cell.previewHex) && cell.truncated === (cell.byteLength > 32);
    default:
      return false;
  }
}

// Pages belong to one immutable result. Never merge columns by name or
// append pages to a client-side collection.
export function validSnapshotPage(page, offset, previous) {
  return page?.offset === offset && page.limit === SNAPSHOT_PAGE_SIZE
    && Number.isInteger(page.totalRows) && page.totalRows >= 0 && page.totalRows <= 1000
    && (offset === 0 || offset < page.totalRows)
    && Array.isArray(page.columns) && page.columns.length > 0 && page.columns.length <= 64
    && page.columns.every(name => typeof name === "string")
    && Array.isArray(page.rows) && page.rows.length === Math.min(page.limit, page.totalRows - offset)
    && page.rows.every(row => Array.isArray(row) && row.length === page.columns.length && row.every(validCell))
    && page.hasMore === (offset + page.rows.length < page.totalRows)
    && typeof page.possiblyIncomplete === "boolean" && typeof page.stableKey === "boolean"
    && (!previous || (page.totalRows === previous.totalRows && page.columns.length === previous.columns.length
      && page.columns.every((name, i) => name === previous.columns[i])
      && page.possiblyIncomplete === previous.possiblyIncomplete && page.stableKey === previous.stableKey));
}

export function cellNode(cell, tag = "td") {
  const type = cell.storageClass;
  const node = element(tag, { dataset: { type } });
  if (type === "null") {
    node.append(element("em", { text: "NULL" }));
    return node;
  }
  const binary = type === "blob";
  const value = (binary ? `0x${cell.previewHex}` : cell.value) + (cell.truncated ? "…" : "");
  const description = binary ? `BLOB · ${cell.byteLength} ${cell.byteLength === 1 ? "byte" : "bytes"}` : type;
  const label = cell.truncated ? `${description} · preview` : description;
  node.append(element("span", { text: value }), element("small", { text: label }));
  return node;
}

export function renderSnapshotPage(grid, page, rowAction) {
  replace(grid);
  if (!page) return;
  const table = element("table", { attrs: { "aria-label": "SQLite results" } });
  const head = element("thead");
  const header = element("tr");
  header.append(element("th", { text: "Row", attrs: { scope: "col" } }));
  page.columns.forEach((name, index) => {
    const th = element("th", { attrs: { scope: "col" } });
    th.append(element("small", { text: `#${index + 1}` }), element("span", { text: name }));
    header.append(th);
  });
  head.append(header);
  const body = element("tbody");
  page.rows.forEach((row, index) => {
    const tr = element("tr");
    const heading = element("th", { text: page.offset + index + 1, attrs: { scope: "row" } });
    if (rowAction) heading.append(rowAction(row, index));
    tr.append(heading);
    for (const cell of row) tr.append(cellNode(cell));
    body.append(tr);
  });
  table.append(head, body);
  grid.append(table);
  grid.scrollTop = 0;
  if (!page.offset) grid.scrollLeft = 0;
}
