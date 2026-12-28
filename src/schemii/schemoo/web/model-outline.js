import { element } from "#common/dom.js";
import { createIconElement } from "#common/ui.js";
import { columnPairs, edgeRelationship, mappingLabel, needsRole } from "./relationships.js";
import { nodeColumns } from "./model-columns.js";
import { exposedFields } from "./model-state.js";
import { isAlias } from "./alias-model.js";

const $ = id => document.getElementById(id);

export function createModelOutline({ onLocate, onInspect, onToggle }) {
  const search = $("find-source");
  const empty = element("p", { className: "hint", text: "No matching sources. Clear the search to see all tables." });
  const sources = new Map();
  const rows = new Map();
  const connections = new Map();

  function filter() {
    const query = search.value.trim().toLocaleLowerCase();
    let matches = 0;
    for (const { button, text } of sources.values()) {
      const hidden = !text.includes(query);
      if (button.hidden !== hidden) button.hidden = hidden;
      if (!button.hidden) matches++;
    }
    empty.hidden = matches > 0;
  }
  search.oninput = filter;
  search.onkeydown = event => {
    if (event.key === "Enter") $("sources").querySelector("button:not([hidden])")?.click();
  };

  function updateCounts(draft, catalog) {
    const counts = new Map();
    for (const field of exposedFields(draft, catalog)) counts.set(field.table, (counts.get(field.table) || 0) + 1);
    for (const [id, { count, total }] of sources) {
      count.textContent = `${counts.get(id) || 0} / ${total}`;
      count.title = `${counts.get(id) || 0} of ${total} fields exposed to reports`;
    }
  }

  function render(draft, catalog) {
    sources.clear();
    $("source-count").textContent = draft.nodes.length;
    search.hidden = draft.nodes.length < 5;
    if (search.hidden) search.value = "";
    for (const node of draft.nodes) {
      const count = element("small");
      const label = node.label || node.table;
      const kind = node.derivation ? "schemas" : isAlias(node) ? "copy" : "tables";
      const button = element("button", { type: "button", title: label, attrs: { "aria-label": `Locate ${label} on canvas` } }, [
        createIconElement(kind), element("span", { text: label }), count,
      ]);
      button.onclick = () => onLocate(node.id);
      sources.set(node.id, { button, count, text: `${label} ${node.table}`.toLocaleLowerCase(), total: nodeColumns(draft, catalog, node).length });
    }
    $("sources").replaceChildren(...Array.from(sources.values(), s => s.button), empty);
    filter();
    updateCounts(draft, catalog);
    renderRelationships(draft, catalog);
  }

  function renderRelationships(draft, catalog) {
    connections.clear();
    rows.clear();
    const nodes = new Map(draft.nodes.map(node => [node.id, node]));
    for (const edge of draft.edges) {
      const source = nodes.get(edge.source), target = nodes.get(edge.target);
      const relation = edgeRelationship(edge, catalog, source, target);
      const mapping = mappingLabel(source?.label || source?.table || edge.source, target?.label || target?.table || edge.target, columnPairs(relation));
      const text = edge.kind === "logical" ? `${mapping} · Logical` : mapping;
      rows.set(edge.id, makeRow(edge, text, false));
    }
    $("relationships").replaceChildren(...Array.from(rows.values(), r => r.row));
    if (draft.edges.some(edge => needsRole(edge, draft.edges))) $("relationships").prepend(element("p", {
      className: "hint", text: "Enable one connection per pair. Choose an alias for a second role or a self-reference.",
    }));
    if (!rows.size) $("relationships").append(element("p", { className: "hint", text: "Connect compatible columns to query several sources together." }));
  }

  function makeRow(edge, text, local) {
    const checkbox = element("input", { type: "checkbox", attrs: { "aria-label": `Enable connection ${text}` } });
    checkbox.onchange = () => { edge.enabled = checkbox.checked; onToggle(); };
    const edit = element("button", { type: "button", className: local ? "node-edge-name" : "edge-name" });
    edit.onclick = () => onInspect({ edge: edge.id });
    const row = element("div", { className: "relationship" }, [checkbox, edit]);
    return { edge, text, row, checkbox, edit };
  }

  function inspectNode(id) {
    connections.clear();
    const host = $("node-connections");
    if (!host) return;
    for (const { edge, text } of rows.values()) {
      if (edge.source === id || edge.target === id) connections.set(edge.id, makeRow(edge, text, true));
    }
    host.replaceChildren(element("h3", { text: `Connections · ${connections.size}` }), ...Array.from(connections.values(), r => r.row));
  }

  function update(draft, cycles, used) {
    $("relationship-count").textContent = `${draft.edges.filter(e => e.enabled).length} / ${draft.edges.length} enabled`;
    for (const group of [rows, connections]) {
      for (const { edge, row, text, edit, checkbox } of group.values()) {
        const cycle = edge.enabled && cycles.has(edge.id);
        const label = cycle ? `${text} · CYCLE` : text;
        if (edit.textContent !== label) edit.textContent = label;
        if (checkbox.checked !== edge.enabled) checkbox.checked = edge.enabled;
        row.classList.toggle("cyclic", cycle);
        row.classList.toggle("in-preview", edge.enabled && used.has(edge.id));
        const title = !edge.enabled ? "Disabled" : cycle ? "Cycle" : used.has(edge.id) ? "Current preview path" : "Enabled";
        if (edit.title !== title) edit.title = title;
      }
    }
  }

  function clear() {
    sources.clear();
    rows.clear();
    connections.clear();
  }

  return { render, renderRelationships, update, updateCounts, inspectNode, clear };
}
