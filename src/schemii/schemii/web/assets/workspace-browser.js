import { element, replace } from "#common/dom.js";
import { createIconElement } from "./ui.js";
import { catalogTableId } from "./workspace-state.js";

export function createTableBrowser({ root, panel, toggle, summary, onLocate }) {
  const bindings = new AbortController();
  const options = { signal: bindings.signal };
  const compact = window.matchMedia("(max-width: 1100px)");
  const search = root.querySelector("#table-search");
  const results = root.querySelector("#table-matches");
  const count = root.querySelector("#table-match-count");
  const buttons = new Map();
  let entries = [];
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
    if (!root.hidden && !panel.hidden && !root.contains(document.activeElement)) current.scrollIntoView({ block: "nearest" });
  }

  function filter() {
    const term = search.value.trim().toLowerCase();
    const list = document.createDocumentFragment();
    buttons.clear();
    for (const { table, id, name, columns } of entries) {
      const tableMatch = name.includes(term);
      const column = tableMatch ? -1 : columns.findIndex(value => value.includes(term));
      if (!tableMatch && column < 0) continue;
      const button = element("button", {
        type: "button", dataset: { tableId: id },
        attrs: { "aria-label": `Locate ${table.name}`, title: table.name },
      });
      const label = element("span", { text: table.name });
      if (column >= 0) label.append(element("small", { text: table.columns[column].name }));
      button.append(createIconElement("tables"), label, element("small", { text: table.columns.length }));
      buttons.set(id, button);
      list.append(button);
    }
    if (!buttons.size) list.append(element("p", { text: "No matching tables or columns." }));
    replace(results, list);
    count.textContent = term ? `${buttons.size} of ${entries.length}` : String(entries.length);
    setSelection(selectedId);
  }

  function setCatalog(catalog, nextWorkspaceId) {
    if (nextWorkspaceId !== workspaceId) search.value = "";
    workspaceId = nextWorkspaceId;
    entries = (catalog?.tables || []).map(table => ({
      table, id: catalogTableId(table), name: table.name.toLowerCase(),
      columns: table.columns.map(column => column.name.toLowerCase()),
    }));
    const links = catalog?.relationships.length || 0;
    const size = entries.length;
    summary.textContent = size
      ? `${size} ${size === 1 ? "table" : "tables"} · ${links} ${links === 1 ? "relationship" : "relationships"}`
      : "";
    toggle.disabled = !size;
    show(expanded);
    filter();
  }

  toggle.addEventListener("click", () => show(root.hidden, { focus: true }), options);
  root.querySelector("#hide-table-browser").addEventListener("click", close, options);
  results.addEventListener("click", event => {
    const button = event.target.closest("button[data-table-id]");
    if (button) locate(button.dataset.tableId);
  }, options);
  search.addEventListener("input", filter, options);
  search.addEventListener("keydown", event => {
    if (event.key === "Enter" && buttons.size) {
      event.preventDefault();
      locate(buttons.keys().next().value);
    }
    if (event.key === "ArrowDown") {
      event.preventDefault();
      results.querySelector("button")?.focus();
    }
  }, options);
  document.addEventListener("keydown", event => {
    if (event.key !== "/" && event.key !== "Escape") return;
    if (panel.hidden || !entries.length || event.defaultPrevented || document.querySelector("dialog[open]")) return;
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
