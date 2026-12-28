import { element, replace } from "#common/dom.js";
import { createIconElement } from "#common/ui.js";
import { catalogTableId } from "./workspace-state.js";

const objectIcons = new Map([
  ["table", "tables"], ["partitioned_table", "tables"], ["foreign_table", "tables"],
  ["view", "views"], ["index", "index"],
]);

export function createTableBrowser({ root, panel, toggle, summary, onLocate, prefix = "" }) {
  const bindings = new AbortController();
  const options = { signal: bindings.signal };
  const compact = window.matchMedia("(max-width: 1100px)");
  const control = id => root.querySelector(`#${prefix}${id}`);
  const search = control("table-search");
  const results = control("table-matches");
  const count = control("table-match-count");
  const dialog = root.closest("dialog");
  const buttons = new Map();
  const empty = element("p", { text: "No matching tables or columns." });
  let entries = [];
  let firstMatch = null;
  let workspaceId = null;
  let selectedId = null;
  let expanded = !compact.matches;

  function show(open, { focus = false } = {}) {
    expanded = open;
    root.hidden = !open || !entries.length;
    toggle.setAttribute("aria-expanded", String(!root.hidden));
    if (focus && !root.hidden) search.focus();
  }

  function close() {
    show(false);
    toggle.focus();
  }

  function locate(id) {
    if (compact.matches) show(false);
    onLocate(id);
  }

  function setSelection(id) {
    buttons.get(selectedId)?.removeAttribute("aria-current");
    selectedId = id;
    const current = buttons.get(id);
    if (!current) return;
    current.setAttribute("aria-current", "true");
    if (!current.hidden && !root.hidden && !panel.hidden && !root.contains(document.activeElement)) current.scrollIntoView({ block: "nearest" });
  }

  function filter() {
    const term = search.value.trim().toLowerCase();
    firstMatch = null;
    let matches = 0;
    for (const entry of entries) {
      const { table, name, columns, button, label } = entry;
      const tableMatch = name.includes(term);
      const column = tableMatch ? -1 : columns.findIndex(value => value.includes(term));
      const hidden = !tableMatch && column < 0;
      if (button.hidden !== hidden) button.hidden = hidden;
      if (hidden) continue;
      firstMatch ||= button;
      matches += 1;
      if (entry.column !== column) {
        entry.column = column;
        if (column >= 0) {
          entry.hint ||= element("small");
          entry.hint.textContent = table.columns[column].name;
          label.append(entry.hint);
        } else entry.hint.remove();
      }
    }
    empty.hidden = matches > 0;
    count.textContent = term ? `${matches} of ${entries.length}` : String(entries.length);
  }

  function setCatalog(catalog, nextWorkspaceId, objects = null) {
    if (nextWorkspaceId !== workspaceId) search.value = "";
    workspaceId = nextWorkspaceId;
    buttons.clear();
    const list = document.createDocumentFragment();
    empty.textContent = objects ? "No matching objects or columns." : "No matching tables or columns.";
    entries = (objects || catalog?.tables || []).map(table => {
      const id = objects ? table.id : catalogTableId(table);
      const button = element("button", {
        className: objects ? "view-list-button" : "",
        type: "button", dataset: { tableId: id },
        attrs: { "aria-label": objects ? `Inspect ${table.kind} ${table.name}` : `Locate ${table.name}`, title: table.name },
      });
      const label = element("span", { text: table.name });
      const icon = objects ? objectIcons.get(table.kind) ?? "objects" : "tables";
      button.append(createIconElement(icon), label, element("small", { text: objects ? table.kind : table.columns.length }));
      buttons.set(id, button);
      list.append(button);
      return {
        table, button, label, column: -1, name: table.name.toLowerCase(),
        columns: table.columns.map(column => column.name.toLowerCase()),
      };
    });
    list.append(empty);
    replace(results, list);
    const links = catalog?.relationships.length || 0;
    const size = entries.length;
    const noun = objects ? "object" : "table";
    summary.textContent = size
      ? `${size} ${noun}${size === 1 ? "" : "s"} · ${links} ${links === 1 ? "relationship" : "relationships"}`
      : "";
    toggle.disabled = !size;
    show(expanded);
    filter();
    setSelection(selectedId);
  }

  toggle.addEventListener("click", () => show(root.hidden, { focus: true }), options);
  control("hide-table-browser").addEventListener("click", close, options);
  results.addEventListener("click", event => {
    const button = event.target.closest("button[data-table-id]");
    if (button) locate(button.dataset.tableId);
  }, options);
  search.addEventListener("input", filter, options);
  search.addEventListener("keydown", event => {
    if (event.key === "Enter" && firstMatch) {
      event.preventDefault();
      locate(firstMatch.dataset.tableId);
    }
    if (event.key === "ArrowDown") {
      event.preventDefault();
      firstMatch?.focus();
    }
  }, options);
  document.addEventListener("keydown", event => {
    if (event.key !== "/" && event.key !== "Escape") return;
    if (panel.hidden || !entries.length || event.defaultPrevented) return;
    if (dialog ? !dialog.open || !dialog.contains(event.target) : document.querySelector("dialog:modal, dialog:focus-within")) return;
    if (event.key === "Escape" && root.contains(event.target)) {
      event.preventDefault();
      if (search.value) {
        search.value = "";
        filter();
        search.focus();
      } else close();
    }
    if (event.key !== "/" || event.altKey || event.ctrlKey || event.metaKey
        || event.target.matches("input, textarea, select") || event.target.isContentEditable) return;
    event.preventDefault();
    show(true, { focus: true });
    search.select();
  }, options);
  for (const type of ["pointerdown", "focusin"]) {
    document.addEventListener(type, event => {
      if (compact.matches && !root.hidden && !root.contains(event.target) && !toggle.contains(event.target)) show(false);
    }, options);
  }
  compact.addEventListener("change", () => show(!compact.matches), options);

  return { setCatalog, setSelection, destroy: () => bindings.abort() };
}
