import { element } from "./dom.js";

export function formatDataCell(value) {
  if (value === null) return "NULL";
  if (typeof value === "string") return value;
  if (typeof value === "object") return JSON.stringify(value);
  return String(value);
}

export function displayDataCell(value) {
  // Preserve the original for copy and download. Quote only ambiguous text.
  if (typeof value === "string" && (!value || value === "NULL" || /^"|^\s|\s$|\s{2}|[\t\r\n]/u.test(value))) {
    return JSON.stringify(value);
  }
  return formatDataCell(value);
}

const numericType = /^(?:smallint|integer|bigint|numeric|decimal|real|double precision|float\d*|int\d*)(?:\([\d, ]+\))?$/i;

function createDataRow(row, rowNumber, numeric) {
  const tableRow = element("tr");
  tableRow.append(element("th", { text: rowNumber, attrs: { scope: "row" } }));
  row.forEach((value, index) => {
    const text = displayDataCell(value);
    const cell = document.createElement("td");
    cell.textContent = text;
    if (text) cell.title = text;
    if (value === null) cell.className = "is-null";
    else if (numeric[index] || typeof value === "number") cell.className = "is-number";
    tableRow.append(cell);
  });
  return tableRow;
}

export function appendDataGridRows(viewport, rows, { rowOffset = 0 } = {}) {
  const body = viewport?.querySelector("tbody");
  if (!body) return 0;
  const fragment = viewport.ownerDocument.createDocumentFragment();
  const numeric = Array.from(viewport.querySelectorAll("thead small"), node => numericType.test(node.textContent));
  rows.forEach((row, rowIndex) => fragment.append(createDataRow(row, rowOffset + rowIndex + 1, numeric)));
  body.append(fragment);
  return rows.length;
}

export function mergeDataGridPages(currentPage, nextPage) {
  if (!currentPage) return nextPage;
  if (!nextPage) return currentPage;
  return {
    ...nextPage,
    columns: nextPage.columns?.length ? nextPage.columns : currentPage.columns,
    rows: [...currentPage.rows, ...nextPage.rows],
  };
}

export function appendDataGridPage(viewport, currentPage, nextPage) {
  const page = mergeDataGridPages(currentPage, nextPage);
  const expected = nextPage?.rows?.length || 0;
  const appended = expected > 0
    && appendDataGridRows(viewport, nextPage.rows, { rowOffset: currentPage?.rows?.length || 0 }) === expected;
  return { page, appended };
}

export function isNearScrollEnd(container, threshold = 120) {
  if (!container) return false;
  return container.scrollHeight - container.scrollTop - container.clientHeight <= threshold;
}

export function installAutoPageLoader({
  container,
  canLoad,
  loadNext,
  threshold = 120,
  schedule = callback => {
    if (globalThis.requestAnimationFrame) globalThis.requestAnimationFrame(callback);
    else globalThis.queueMicrotask(callback);
  },
}) {
  if (!container || typeof canLoad !== "function" || typeof loadNext !== "function") {
    throw new TypeError("Automatic paging requires a scroll container and paging callbacks");
  }
  let destroyed = false;
  let loading = false;
  let scheduled = false;

  const check = async () => {
    scheduled = false;
    if (destroyed || loading || !canLoad() || !isNearScrollEnd(container, threshold)) return;
    loading = true;
    container.setAttribute("aria-busy", "true");
    try {
      await loadNext();
    } finally {
      loading = false;
      container.removeAttribute("aria-busy");
      // Measure once on the next frame, after the appended rows can lay out.
      queueCheck();
    }
  };
  const queueCheck = () => {
    if (destroyed || scheduled) return;
    scheduled = true;
    schedule(check);
  };
  container.addEventListener("scroll", queueCheck, { passive: true });

  return Object.freeze({
    check: queueCheck,
    destroy() {
      destroyed = true;
      container.removeEventListener("scroll", queueCheck);
      container.removeAttribute("aria-busy");
    },
  });
}

export function createDataGrid({ columns, rows, rowOffset = 0, className = "" }) {
  const viewport = element("div", { className: `data-grid-viewport${className ? ` ${className}` : ""}` });
  const table = element("table", { className: "data-grid" });
  const head = element("thead");
  const headRow = element("tr");
  headRow.append(element("th", { text: "#", attrs: { scope: "col" } }));
  for (const column of columns) {
    headRow.append(element("th", { title: `${column.name} · ${column.dataType}`, attrs: { scope: "col" } }, [
      element("strong", { text: column.name }),
      element("small", { text: column.dataType }),
    ]));
  }
  head.append(headRow);

  const body = element("tbody");
  const numeric = columns.map(column => numericType.test(column.dataType));
  rows.forEach((row, rowIndex) => body.append(createDataRow(row, rowOffset + rowIndex + 1, numeric)));
  table.append(head, body);
  viewport.append(table);
  return viewport;
}

/** A single-line grid backed by the caller's append-only row buffer. */
export function createWindowedDataGrid({ columns, rows, className }) {
  const viewport = createDataGrid({ columns, rows: [], className });
  const table = viewport.querySelector("table");
  const body = table.tBodies[0];
  const header = table.tHead.rows[0];
  header.setAttribute("aria-rowindex", "1");
  const numeric = columns.map(column => numericType.test(column.dataType));
  // Size to a bounded sample once. A long value entering or leaving the window
  // must not move the columns underneath the user's horizontal scroll position.
  const sample = rows.slice(0, 32);
  columns.forEach(({ name, dataType }, index) => {
    const length = Math.max(name?.length ?? 0, dataType?.length ?? 0, ...sample.map(row => displayDataCell(row[index]).length));
    header.cells[index + 1].style.setProperty("--sample-width", `${length}ch`);
  });

  const above = element("tr", { attrs: { "aria-hidden": true } });
  const below = element("tr", { attrs: { "aria-hidden": true } });
  function insert(index, before) {
    const row = createDataRow(rows[index], index + 1, numeric);
    row.setAttribute("aria-rowindex", index + 2); // The heading is row 1.
    body.insertBefore(row, before);
  }
  let first = 0, end = 0, count = 0, height = 0;

  function draw(scrollTop, viewportHeight) {
    if (!rows.length) return;
    if (!end) {
      insert(0, null);
      end = 1;
    }
    const rowHeight = body.querySelector("th").getBoundingClientRect().height;
    if (!rowHeight) return;
    const margin = 12;
    // A saved offset may exceed the new extent after a responsive resize.
    const top = Math.min(Math.max(0, scrollTop), Math.max(0, rows.length * rowHeight - viewportHeight));
    const start = Math.max(0, Math.floor(top / rowHeight) - margin);
    const stop = Math.min(rows.length, Math.ceil((top + viewportHeight) / rowHeight) + margin);
    if (first === start && end === stop && count === rows.length && height === rowHeight) return;
    height = rowHeight;
    if (count !== rows.length) {
      count = rows.length;
      table.setAttribute("aria-rowcount", count + 1);
    }

    // Preserve overlapping rows, including any selection. Even a jump to the
    // opposite end of the result only inserts one window of new rows.
    if (!above.parentNode) body.prepend(above);
    if (!below.parentNode) body.append(below);
    for (let i = first; i < Math.min(start, end); i++) above.nextElementSibling.remove();
    for (let i = end; i > Math.max(stop, first); i--) below.previousElementSibling.remove();
    for (let i = Math.min(stop, first) - 1; i >= start; i--) insert(i, above.nextElementSibling);
    for (let i = Math.max(start, end); i < stop; i++) insert(i, below);
    first = start;
    end = stop;
    if (first) above.style.height = `${first * height}px`;
    else above.remove();
    if (end < count) below.style.height = `${(count - end) * height}px`;
    else below.remove();
  }

  return { viewport, draw };
}
