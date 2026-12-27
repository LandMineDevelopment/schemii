import { element, replace } from "#common/dom.js";
import { SNAPSHOT_PAGE_SIZE } from "./api.js";

export function validInteger(text) {
  if (typeof text !== "string" || !/^(0|-?[1-9]\d{0,18})$/.test(text)) return false;
  const value = BigInt(text);
  return value >= -(2n ** 63n) && value < 2n ** 63n;
}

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
    && (!previous || (page.version === previous.version
      && page.totalRows === previous.totalRows && page.columns.length === previous.columns.length
      && page.columns.every((name, i) => name === previous.columns[i])
      && page.possiblyIncomplete === previous.possiblyIncomplete && page.stableKey === previous.stableKey));
}

export function cellNode(cell, tag = "td", columnType) {
  const type = cell.storageClass;
  const node = element(tag, { dataset: { type } });
  if (type === "null") {
    node.append(element("em", { text: "NULL" }));
    return node;
  }
  const binary = type === "blob";
  const value = (binary ? `0x${cell.previewHex}` : cell.value) + (cell.truncated ? "…" : "");
  const labels = [];
  if (type !== columnType) labels.push(binary ? "BLOB" : type);
  if (binary) labels.push(`${cell.byteLength} ${cell.byteLength === 1 ? "byte" : "bytes"}`);
  if (cell.truncated) labels.push("preview");
  node.append(element("span", { text: value }));
  if (labels.length) node.append(element("small", { text: labels.join(" · ") }));
  return node;
}

// Summarize only this page. A SQLite column can hold several storage classes.
function pageType(rows, index) {
  const types = new Set(rows.map(row => row[index].storageClass));
  types.delete("null");
  return types.size === 1 ? [...types][0] : null;
}

export function renderSnapshotPage(grid, page, { compact = false, rowAction, label = "Query results" } = {}) {
  replace(grid);
  if (!page) return;
  const table = element("table", { attrs: { "aria-label": label } });
  const head = element("thead");
  const header = element("tr");
  header.append(element("th", { text: "Row", attrs: { scope: "col" } }));
  const types = compact ? page.columns.map((_, i) => pageType(page.rows, i)) : [];
  page.columns.forEach((name, index) => {
    const th = element("th", { attrs: { scope: "col" } });
    if (!compact) th.append(element("small", { text: `#${index + 1}` }));
    th.append(element("span", { text: name }));
    if (types[index]) th.append(element("small", { text: types[index], title: "Values on this page" }));
    header.append(th);
  });
  head.append(header);
  const body = element("tbody");
  page.rows.forEach((row, index) => {
    const tr = element("tr");
    const heading = rowAction ? rowAction(row, index) : page.offset + index + 1;
    tr.append(element("th", { attrs: { scope: "row" } }, [heading]));
    row.forEach((cell, i) => tr.append(cellNode(cell, "td", types[i])));
    body.append(tr);
  });
  table.append(head, body);
  grid.append(table);
  grid.scrollTop = 0;
  if (!page.offset) grid.scrollLeft = 0;
}
