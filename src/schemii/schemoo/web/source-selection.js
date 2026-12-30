import { element } from "#common/dom.js";
import { createIconElement } from "#common/ui.js";
import { inspectSelection } from "./model-draft.js";

const action = (text, onclick) => {
  const button = element("button", { type: "button", className: "ui-button", text });
  button.onclick = onclick;
  return button;
};
const allFields = table => new Set(table.columns.map(c => c.name));
const count = (n, unit) => `${n.toLocaleString()} ${unit}${n === 1 ? "" : "s"}`;

// The library owns the inspection and write. This step owns only the choices
// from that one snapshot. Searching and moving between levels retain them.
export function sourceSelection({ catalog, name, source, initialSelection, onBack, onCreate }) {
  const available = inspectSelection(catalog);
  const selection = initialSelection ?? new Map();
  if (!initialSelection && !available.problem) {
    for (const table of available.tables) selection.set(table.name, allFields(table));
  }
  const host = element("section", { className: "source-selection", attrs: { "aria-label": "Choose tables and fields" } });
  const heading = element("h3");
  const back = action("Back", goBack);
  const search = element("input", { type: "search" });
  const list = element("div", { className: "source-choices" });
  const total = element("strong", { attrs: { role: "status" } });
  const hint = element("p", { className: "hint" });
  const create = action("Create model", () => onCreate(selection));
  create.classList.add("primary");
  const toggle = action("", () => {
    if (table) {
      if (selection.get(table.name)?.size) selection.delete(table.name);
      else selection.set(table.name, allFields(table));
    } else {
      selection.clear();
    }
    render();
    if (toggle.disabled) search.focus();
  });
  let table, previous, matches;
  const title = element("div", { className: "source-heading" }, [back, heading, toggle]);
  host.append(element("p", { className: "hint", text: `${name} · ${source}` }), title, search, list, total, hint, create);

  function sync() {
    const { tables, fields, relationships, problem } = inspectSelection(catalog, selection);
    total.textContent = [count(tables.length, "table"), count(fields, "field"), count(relationships.length, "connection")].join(" · ");
    toggle.textContent = table ? selection.get(table.name)?.size ? "Clear fields" : "All fields" : "Clear all";
    toggle.disabled = !table && !selection.size;
    hint.textContent = !selection.size && available.problem
      ? "This schema is too large to import in full. Choose tables or open a field count to select individual fields."
      : problem || "Only selected fields are exposed to reports. Required keys stay in the model.";
    hint.className = problem && selection.size ? "warning" : "hint";
    create.disabled = Boolean(problem);
  }

  function goBack() {
    if (!table) return onBack(selection);
    table = null;
    search.value = previous.query;
    render(previous.limit, previous.matches);
    list.scrollTop = previous.scroll;
    list.querySelectorAll("button")[previous.index]?.focus({ preventScroll: true });
  }

  function row(item, index, limit) {
    const check = element("input", { type: "checkbox" });
    const label = element("label", {}, [check, element("span", { text: item.name })]);
    const entry = element("div", { className: "source-choice" }, [label]);
    if (table) {
      const fields = selection.get(table.name);
      check.checked = fields?.has(item.name) ?? false;
      entry.append(element("small", { text: item.dataType }));
      check.onchange = () => {
        const selected = selection.get(table.name) || new Set();
        if (check.checked) selected.add(item.name);
        else selected.delete(item.name);
        if (selected.size) selection.set(table.name, selected);
        else selection.delete(table.name);
        sync();
      };
    } else {
      check.setAttribute("aria-label", `All fields in ${item.name}`);
      const selected = selection.get(item.name)?.size || 0;
      check.checked = selected === item.columns.length;
      check.indeterminate = selected > 0 && !check.checked;
      const fieldCount = () => `${selection.get(item.name)?.size || 0} / ${count(item.columns.length, "field")}`;
      const details = action(fieldCount(), () => {
        previous = { query: search.value, scroll: list.scrollTop, index, limit, matches };
        table = item;
        search.value = "";
        render();
        search.focus();
      });
      details.setAttribute("aria-label", `Choose fields in ${item.name}`);
      details.append(createIconElement("expand"));
      entry.append(details);
      check.onchange = () => {
        if (check.checked) selection.set(item.name, allFields(item));
        else selection.delete(item.name);
        details.firstChild.textContent = fieldCount();
        sync();
      };
    }
    return entry;
  }

  function render(limit = 50, retained) {
    const items = table ? table.columns : available.tables;
    heading.textContent = table ? table.name : `Tables and views (${items.length})`;
    search.placeholder = table ? "Find fields" : "Find tables and views";
    search.setAttribute("aria-label", search.placeholder);
    const text = search.value.trim().toLocaleLowerCase();
    matches = retained || items.filter(item => item.name.toLocaleLowerCase().includes(text));
    // When search clears, bring choices back into view. Keep a stable order
    // while ticking boxes, paging and returning from a field list.
    if (!retained && !text) {
      const chosen = table ? selection.get(table.name) : selection;
      if (chosen?.size) matches.sort((a, b) => Number(chosen.has(b.name)) - Number(chosen.has(a.name)));
    }
    list.replaceChildren(...matches.slice(0, limit).map((item, index) => row(item, index, limit)));
    if (!matches.length) list.append(element("p", { className: "hint", attrs: { role: "status" },
      text: table ? "No matching fields. Clear the search to see all fields." : "No matching tables or views. Clear the search to see all sources." }));
    if (matches.length > limit) list.append(action(`Show more (${matches.length - limit} remaining)`, () => {
      render(limit + 50, matches);
      list.children[limit].querySelector("input").focus();
    }));
    list.scrollTop = 0;
    sync();
  }
  search.oninput = () => render();
  render();
  return host;
}
