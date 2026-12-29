import { element } from "#common/dom.js";
import { createIconButton } from "/assets/common/ui.js";
import { installSortableList, reorderedValues } from "/assets/common/sortable.js";
import { modelSelect, disposeSelects, modelPickerFor } from "./select.js";
import { exposedFields } from "./model-state.js";
import { aggregateChoices, nodeColumns } from "./model-columns.js";
import { tablePreviewAdditions, fieldKey } from "./preview-state.js";

const additions = new WeakMap();
const sorters = new WeakMap();
const sameOutput = (a, b) => a.table === b.table && a.column === b.column && (a.aggregate || "none") === (b.aggregate || "none");
function action(icon, label, callback, disabled = false) {
  const button = createIconButton({ icon, label, className: "ui-button" });
  button.disabled = disabled; button.onclick = callback; return button;
}

/** Preview-only editing. Never mutates exposedFields or other model rules. */
export function renderPreviewFields(host, { draft, catalog, rules, onChange }) {
  sorters.get(host)?.destroy();
  disposeSelects(host); host.replaceChildren();
  const nodes = new Map(draft.nodes.map(node => [node.id, node]));
  const columns = new Map();
  const label = field => {
    const node = nodes.get(field.table);
    if (!columns.has(node)) columns.set(node, new Map(nodeColumns(draft, catalog, node).map(c => [c.name, c.label])));
    return `${node?.label || field.table} · ${columns.get(node).get(field.column) || field.column}`;
  };
  const grouping = !!draft.measure;
  if (rules.stale) {
    sorters.delete(host);
    host.append(draft.fields.length
      ? element("ol", { className: "stale-groups", attrs: { "aria-label": "Saved grouping fields" } },
          draft.fields.map(field => element("li", { className: "preview-output", text: label(field) })))
      : element("p", { className: "hint", text: "No saved grouping fields." }));
    return () => {};
  }
  const available = exposedFields(draft, catalog).filter(rules.allows);
  let add = additions.get(host);
  if (!add || add.draft !== draft || add.grouping !== grouping) { add = { draft, grouping, field: "", aggregate: "none", table: draft.root }; additions.set(host, add); }
  const choices = new Map(available.map(f => [fieldKey(f), f]));
  if (!choices.has(add.field)) add.field = "";
  let chosen = choices.get(add.field);
  const output = () => chosen && { table: chosen.table, column: chosen.column, aggregate: add.aggregate };
  const appendField = action("add", grouping ? "Add grouping field" : "Add preview output", () => {
    draft.fields.push(output());
    if (grouping) {
      add.field = "";
      chosen = null;
      modelPickerFor(chooser.querySelector("input")).setValue("");
    }
    onChange();
    host.querySelector(".preview-add input")?.focus();
  });
  const hint = element("p", { className: "hint", attrs: { role: "status" } });
  function updateChoice() {
    const next = output();
    const duplicate = next && draft.fields.some(f => sameOutput(f, next));
    const full = draft.fields.length >= rules.limit;
    appendField.disabled = !next || duplicate || full;
    hint.textContent = grouping && !available.length ? ""
      : !available.length ? "Expose fields on the canvas to use them here."
      : full ? "Preview full. Remove an output to add another."
      : duplicate ? "Already included. Choose a different field." : "";
    hint.hidden = !hint.textContent;
  }
  const aggregate = () => modelSelect("Preview aggregation", aggregateChoices(draft, catalog, chosen), add.aggregate, value => {
    add.aggregate = value;
    updateChoice();
  });
  const chooser = element("div", { className: "preview-add" }, [
    modelSelect(grouping ? "Grouping field" : "Preview source field", Array.from(choices, ([key, f]) => [key, label(f)]), add.field, value => {
      add.field = value;
      add.aggregate = "none";
      chosen = choices.get(value);
      if (!grouping) {
        const previous = chooser.children[1];
        disposeSelects(previous);
        previous.replaceWith(aggregate());
      }
      updateChoice();
    }),
    grouping ? null : aggregate(), appendField,
  ]);
  chooser.classList.toggle("grouping", grouping);
  chooser.hidden = grouping && !available.length;
  host.append(chooser, hint);
  const list = element("div", { className: "preview-outputs", attrs: { "aria-label": "Ordered preview outputs" } });
  const empty = element("p", { className: "hint", text: grouping
    ? "One result across all matching facts."
    : "Select a field or use + on the canvas. Model exposure stays unchanged." });
  host.append(list, empty);
  let updateTable;
  if (!grouping) {
    const tableCounts = new Map();
    for (const field of available) tableCounts.set(field.table, (tableCounts.get(field.table) || 0) + 1);
    const tables = draft.nodes.filter(node => tableCounts.has(node.id));
    if (!tableCounts.has(add.table)) add.table = "";
    const appendTable = action("add", "Add table columns to preview", () => {
      const table = tablePreviewAdditions(draft, catalog, add.table);
      if (table.canAdd) { draft.fields.push(...table.fields); onChange(); }
    });
    const tableHint = element("p", { className: "hint", attrs: { role: "status" } });
    updateTable = value => {
      add.table = value;
      const table = tablePreviewAdditions(draft, catalog, value);
      appendTable.disabled = !table.canAdd;
      tableHint.textContent = !value ? "Choose a table to add all exposed fields."
        : !table.fields.length ? "All exposed columns from this table are already included."
        : !table.canAdd ? `Only ${table.remaining} outputs left. Add individual fields or remove outputs first.`
        : `Add ${table.fields.length} more column${table.fields.length === 1 ? "" : "s"} in table order.`;
    };
    const tableChooser = element("div", { className: "preview-add-table" }, [
      modelSelect("Preview table", tables.map(node => [node.id, `${node.label || node.table} · ${tableCounts.get(node.id)} exposed`]), add.table, updateTable),
      appendTable,
    ]);
    host.append(element("div", { className: "preview-table-section" }, [tableChooser, tableHint]));
  }

  // Output changes cannot change the source or table choices. Preserve their
  // controls (including focus and typed search) and update only the ordered list.
  function updateOutputs() {
    updateChoice();
    updateTable?.(add.table);
    empty.hidden = !!draft.fields.length || (grouping ? !rules.measure : !available.length);
    disposeSelects(list);
    list.replaceChildren();
    draft.fields.forEach((field, index) => {
      const options = !grouping && aggregateChoices(draft, catalog, field).filter(([aggregate]) => !draft.fields.some((other, i) => i !== index && sameOutput(other, { ...field, aggregate })));
      const handle = action("drag", `Reorder preview column ${index + 1}`, () => {});
      handle.dataset.sortHandle = "";
      handle.classList.add("preview-output-handle");
      const row = element("div", { className: "preview-output", dataset: { outputIndex: index, sortKey: JSON.stringify([field.table, field.column, field.aggregate || "none"]) } }, [
        handle,
        element("div", { className: "field-name", text: label(field) }),
        grouping ? null : modelSelect(`Preview column ${index + 1} aggregation`, options, field.aggregate || "none", value => { field.aggregate = value; onChange(); }),
        element("div", { className: "preview-output-actions" }, [
          action("earlier", `Move preview column ${index + 1} earlier`, () => { draft.fields = reorderedValues(draft.fields, index, index - 1); onChange(); }, index === 0),
          action("later", `Move preview column ${index + 1} later`, () => { draft.fields = reorderedValues(draft.fields, index, index + 1); onChange(); }, index === draft.fields.length - 1),
          action("close", `Remove preview column ${index + 1}`, () => { draft.fields.splice(index, 1); onChange(); }),
        ]),
      ]);
      row.classList.toggle("grouping", grouping);
      if (rules.measure && !rules.allows(field)) row.querySelector(".field-name").append(" · Incompatible");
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
