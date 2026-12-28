import { element, replace } from "#common/dom.js";
import { renderSnapshotPage, validInteger } from "./snapshot-results.js";

const utf8 = new TextEncoder();
const required = column => column.not_null || column.primary_key_position > 0;
const label = column => `${JSON.stringify(column.name)} · ${column.affinity.toLowerCase()}${required(column) ? " · required" : ""}`;

function cell(column, value, row) {
  const at = `Row ${row}, ${JSON.stringify(column.name)}`;
  if (value === "\\N") {
    if (required(column)) throw new Error(`${at} requires a value.`);
    return Object.freeze({ storageClass: "null", value: null });
  }

  let storageClass = column.affinity.toLowerCase();
  if (storageClass === "numeric") storageClass = validInteger(value) ? "integer" : "real";
  switch (storageClass) {
    case "integer":
      if (!validInteger(value)) throw new Error(`${at} needs a signed 64-bit integer without leading zeros.`);
      break;
    case "real": {
      const real = Number(value);
      if (value.length > 64 || !/^-?(0|[1-9]\d*)(\.\d+)?([eE][+-]?\d+)?$/.test(value)
          || !Number.isFinite(real) || (!real && /[1-9]/.test(value.split(/[eE]/)[0]))
          || (column.affinity === "NUMERIC" && Number.isInteger(real)))
        throw new Error(`${at} needs a finite decimal. Use plain digits for whole numbers.`);
      // Preview and bind the same binary64 value. REAL storage normalizes -0 to 0.
      value = String(real);
      break;
    }
    case "blob":
      if (value.length % 2 || !/^[0-9a-f]*$/.test(value)) throw new Error(`${at} needs lowercase hex pairs.`);
      break;
    case "text":
      if (value.includes("\0") || /[\uD800-\uDFFF]/u.test(value)) throw new Error(`${at} contains invalid text.`);
      if (/^\\{2,}N$/.test(value)) value = value.slice(1);
      break;
    default:
      throw new Error(`${at} has an unsupported type.`);
  }
  return Object.freeze({ storageClass, value });
}

// Read a spreadsheet rectangle literally. Never infer types from its first row,
// round 64-bit keys through Number, or trim a text value or a trailing tab.
export function typedBatch(table, mapped, input) {
  if (!input) throw new Error("Paste at least one row.");
  if (input.length > 1024 * 1024 || utf8.encode(input).length > 1024 * 1024)
    throw new Error("Paste a smaller batch. Input is limited to 1 MiB.");
  const lines = input.replace(/\n$/, "").split("\n", 101);
  if (lines.length > 100 || mapped.length > 63) throw new Error("Use at most 100 rows and 63 columns.");
  if (!mapped.length || mapped.some(column => !column || !table.columns.includes(column))
      || new Set(mapped).size !== mapped.length) throw new Error("Choose a different destination for each input column.");
  const missing = table.columns.find(column => !mapped.includes(column) && (required(column) || column.default_sql != null));
  if (missing) throw new Error(`Map ${JSON.stringify(missing.name)}. Keys, required columns and columns with defaults need an explicit value.`);
  const columns = mapped.map(column => column.name);
  if ([table.name, ...columns].some(name => !name || utf8.encode(name).length > 200))
    throw new Error("Use a table and columns with names between 1 and 200 bytes.");
  let total = 0;
  const rows = lines.map((line, i) => {
    const fields = line.split("\t", 64);
    if (fields.length !== mapped.length) throw new Error(`Row ${i + 1} has a different number of columns. Check the tabs.`);
    let width = 0;
    const row = fields.map((text, j) => {
      const item = cell(mapped[j], text, i + 1);
      width += item.storageClass === "text" ? utf8.encode(item.value).length : item.storageClass === "blob" ? item.value.length / 2 : 8;
      return item;
    });
    total += width;
    if (width > 65528) throw new Error(`Row ${i + 1} exceeds the 64 KiB limit including its row ID.`);
    if (total > 262144) throw new Error("The batch exceeds 256 KiB. Split it into smaller batches.");
    return Object.freeze(row);
  });
  return Object.freeze({ table: table.name, columns: Object.freeze(columns), rows: Object.freeze(rows) });
}

export function importEditor(catalog) {
  const tables = catalog.objects.filter(item => item.kind === "table" && item.browsable && !item.virtual
    && item.without_rowid === false && item.columns?.length && item.columns.length <= 63
    && item.columns.every(column => column.hidden === 0 && column.affinity));
  if (!tables.length) return null;
  const table = element("select", { attrs: { "aria-label": "Destination table" } },
    tables.map((item, i) => new Option(JSON.stringify(item.name), i)));
  const rows = element("textarea", { attrs: {
    rows: 5, placeholder: "Paste cells from a spreadsheet", "aria-label": "Tab-separated rows",
    autocomplete: "off", spellcheck: false, autocapitalize: "off", autocorrect: "off", "aria-describedby": "batch-guide",
  } });
  const mapping = element("div", { className: "working-mapping" });
  const selects = [];
  const target = () => tables[table.selectedIndex];

  function mapColumns() {
    const columns = target().columns;
    const count = rows.value ? rows.value.split("\n", 1)[0].split("\t", 64).length : 0;
    if (selects.length === count) return;
    while (selects.length > count) selects.pop();
    while (selects.length < count) {
      const index = selects.length;
      const select = element("select", { attrs: { "aria-label": `Input column ${index + 1}` } },
        [new Option("Choose column", ""), ...columns.map((c, i) => new Option(label(c), i))]);
      if (columns[index]) select.value = String(index);
      selects.push(select);
    }
    replace(mapping, ...selects.map((select, i) => element("label", {}, [`Column ${i + 1}`, select])));
  }

  const order = element("small");
  function selectTable() {
    selects.length = 0;
    replace(mapping);
    order.textContent = `Table order · ${target().columns.map(label).join(", ")}`;
    mapColumns();
  }
  selectTable();
  table.addEventListener("change", selectTable);
  rows.addEventListener("input", mapColumns);
  return {
    node: element("div", { className: "working-import" }, [
      element("label", {}, ["Destination table", table]), order,
      element("label", {}, ["Tab-separated rows", rows]),
      element("small", { attrs: { id: "batch-guide" },
        text: "No header or quoting. Use \\N for NULL, \\\\N for literal \\N and lowercase hex for blobs. Up to 100 rows and 63 columns. Limit each row to 64 KiB including its row ID, and the batch to 256 KiB." }),
      mapping,
    ]),
    read: () => typedBatch(target(), selects.map(select => target().columns[select.value]), rows.value),
    get dirty() { return Boolean(rows.value); },
  };
}

export function importPreview(batch) {
  const grid = element("div", { className: "sqlite-grid", attrs: { tabindex: 0, role: "region", "aria-label": "Rows to insert" } });
  const rows = batch.rows.map(row => row.map(item => {
    if (item.storageClass === "blob") return { ...item, previewHex: item.value, byteLength: item.value.length / 2 };
    if (item.storageClass === "text") return { ...item, value: JSON.stringify(item.value) };
    return item;
  }));
  renderSnapshotPage(grid, { columns: batch.columns, rows, offset: 0 }, { compact: true, label: "Reviewed rows" });
  return grid;
}
