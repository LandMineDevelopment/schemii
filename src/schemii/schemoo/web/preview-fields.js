import { element } from "#common/dom.js";
import { createIconButton } from "/assets/common/ui.js";
import { installSortableList, reorderedValues } from "/assets/common/sortable.js";
import { modelSelect, disposeSelects } from "./select.js";
import { exposedFields } from "./model-state.js";
import { nodeColumns } from "./model-columns.js";
import { tablePreviewAdditions, PREVIEW_OUTPUT_LIMIT } from "./preview-state.js";

const additions = new WeakMap();
const sorters = new WeakMap();
const fieldKey = field => JSON.stringify([field.table, field.column]);
const sameOutput = (a, b) => a.table === b.table && a.column === b.column && (a.aggregate || "none") === (b.aggregate || "none");
function action(icon, label, callback, disabled = false) {
  const button = createIconButton({ icon, label, className: "ui-button" });
  button.disabled = disabled; button.onclick = callback; return button;
}
function aggregates(field, draft, catalog) {
  const node = draft.nodes.find(n => n.id === field?.table);
  const type = nodeColumns(draft, catalog, node).find(c => c.name === field?.column)?.dataType || "";
  if (node?.derivation?.kind === "aggregate") return [["none", "Summary value"]];
  const numeric = /^(smallint|integer|bigint|numeric|decimal|real|double precision)/.test(type);
  const comparable = numeric || /^(date|timestamp|time|text|character|varchar)/.test(type);
  return [["none", "Plain field"], ["count", "Count"], ["count_distinct", "Count distinct"],
    ...(numeric ? [["sum", "Sum"], ["avg", "Average"]] : []), ...(comparable ? [["min", "Minimum"], ["max", "Maximum"]] : [])];
}

/** Preview-only editing. Never mutates exposedFields or other model rules. */
export function renderPreviewFields(host, { draft, catalog, onChange }) {
  sorters.get(host)?.destroy();
  disposeSelects(host); host.replaceChildren();
  const nodes = new Map(draft.nodes.map(node => [node.id, node]));
  const columns = new Map();
  const label = field => {
    const node = nodes.get(field.table);
    if (!columns.has(node)) columns.set(node, new Map(nodeColumns(draft, catalog, node).map(c => [c.name, c.label])));
    return `${node?.label || field.table} · ${columns.get(node).get(field.column) || field.column}`;
  };
  const available = exposedFields(draft, catalog);
  let add = additions.get(host);
  if (!add || add.draft !== draft) { add = { draft, field: "", aggregate: "none", table: draft.root }; additions.set(host, add); }
  const choices = new Map(available.map(f => [fieldKey(f), f]));
  if (!choices.has(add.field)) add.field = "";
  const tableCounts = new Map();
  for (const field of available) tableCounts.set(field.table, (tableCounts.get(field.table) || 0) + 1);
  const tables = draft.nodes.filter(node => tableCounts.has(node.id));
  if (!tableCounts.has(add.table)) add.table = "";
  const appendTable = action("add", "Add table columns to preview", () => {
    const table = tablePreviewAdditions(draft, catalog, add.table);
    if (table.canAdd) { draft.fields.push(...table.fields); onChange(); }
  });
  const tableHint = element("p", { className: "hint", attrs: { role: "status" } });
  function updateTable(value) {
    add.table = value;
    const table = tablePreviewAdditions(draft, catalog, value);
    appendTable.disabled = !table.canAdd;
    tableHint.textContent = !value ? "Choose a table to add all exposed fields."
      : !table.fields.length ? "All exposed columns from this table are already included."
      : !table.canAdd ? `Only ${table.remaining} outputs left. Add individual fields or remove outputs first.`
      : `Add ${table.fields.length} more column${table.fields.length === 1 ? "" : "s"} in table order.`;
  }
  const tableChooser = element("div", { className: "preview-add-table" }, [
    modelSelect("Preview table", tables.map(node => [node.id, `${node.label || node.table} · ${tableCounts.get(node.id)} exposed`]), add.table, updateTable),
    appendTable,
  ]);

  let chosen = choices.get(add.field);
  const output = () => chosen && { table: chosen.table, column: chosen.column, aggregate: add.aggregate };
  const appendField = action("add", "Add preview output", () => {
    draft.fields.push(output());
    onChange();
    host.querySelector(".preview-add input")?.focus();
  });
  const hint = element("p", { className: "hint", attrs: { role: "status" } });
  function updateChoice() {
    const next = output();
    const duplicate = next && draft.fields.some(f => sameOutput(f, next));
    const full = draft.fields.length >= PREVIEW_OUTPUT_LIMIT;
    appendField.disabled = !next || duplicate || full;
    hint.textContent = !available.length ? "Expose fields on the canvas to use them here."
      : full ? "Preview full. Remove an output to add another."
      : duplicate ? "Already included. Choose a different field or aggregation." : "";
    hint.hidden = !hint.textContent;
  }
  const aggregate = () => modelSelect("Preview aggregation", aggregates(chosen, draft, catalog), add.aggregate, value => {
    add.aggregate = value;
    updateChoice();
  });
  const chooser = element("div", { className: "preview-add" }, [
    modelSelect("Preview source field", Array.from(choices, ([key, f]) => [key, label(f)]), add.field, value => {
      add.field = value;
      add.aggregate = "none";
      chosen = choices.get(value);
      const previous = chooser.children[1];
      disposeSelects(previous);
      previous.replaceWith(aggregate());
      updateChoice();
    }),
    aggregate(), appendField,
  ]);
  host.append(chooser, hint);
  const list = element("div", { className: "preview-outputs", attrs: { "aria-label": "Ordered preview outputs" } });
  const empty = element("p", { className: "hint", text: "Select a field or use + on the canvas. Model exposure stays unchanged." });
  host.append(list, empty, element("div", { className: "preview-table-section" }, [tableChooser, tableHint]));

  // Output changes cannot change the source or table choices. Preserve their
  // controls (including focus and typed search) and update only the ordered list.
  function updateOutputs() {
    updateChoice();
    updateTable(add.table);
    empty.hidden = !!draft.fields.length || !available.length;
    disposeSelects(list);
    list.replaceChildren();
    draft.fields.forEach((field, index) => {
      const options = aggregates(field, draft, catalog).filter(([aggregate]) => !draft.fields.some((other, i) => i !== index && sameOutput(other, { ...field, aggregate })));
      const handle = action("drag", `Reorder preview column ${index + 1}`, () => {});
      handle.dataset.sortHandle = "";
      handle.classList.add("preview-output-handle");
      const row = element("div", { className: "preview-output", dataset: { outputIndex: index, sortKey: JSON.stringify([field.table, field.column, field.aggregate || "none"]) } }, [
        handle,
        element("div", { className: "field-name", text: label(field) }),
        modelSelect(`Preview column ${index + 1} aggregation`, options, field.aggregate || "none", value => { field.aggregate = value; onChange(); }),
        element("div", { className: "preview-output-actions" }, [
          action("earlier", `Move preview column ${index + 1} earlier`, () => { draft.fields = reorderedValues(draft.fields, index, index - 1); onChange(); }, index === 0),
          action("later", `Move preview column ${index + 1} later`, () => { draft.fields = reorderedValues(draft.fields, index, index + 1); onChange(); }, index === draft.fields.length - 1),
          action("close", `Remove preview column ${index + 1}`, () => { draft.fields.splice(index, 1); onChange(); }),
        ]),
      ]);
      row.classList.toggle("measure", !!field.aggregate && field.aggregate !== "none");
      list.append(row);
    });
    sorters.get(host)?.refresh();
  }
  sorters.delete(host);
  updateOutputs();
  sorters.set(host, installSortableList(list, {
    itemSelector: ".preview-output",
    itemLabel: row => `${label(draft.fields[Number(row.dataset.outputIndex)])}, ${draft.fields[Number(row.dataset.outputIndex)].aggregate || "none"}`,
    onReorder: (from, to, { input }) => {
      draft.fields = reorderedValues(draft.fields, from, to);
      onChange();
      if (input === "keyboard") host.querySelectorAll("[data-sort-handle]")[to]?.focus();
    },
  }));
  return updateOutputs;
}
