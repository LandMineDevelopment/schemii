import { element } from "#common/dom.js";
import { createIconButton } from "#common/ui.js";
import { helpHeading } from "./help.js";
import { nodeColumns } from "./model-columns.js";
import { setFieldExposure } from "./model-state.js";
import { indexColumnBindings, describeFilterCondition } from "./model-filter-links.js";
import { createColumnFilterEditor } from "./column-filter-editor.js";
import { disposeSelects } from "./select.js";

function icon(type, label, action) {
  const button = createIconButton({ icon: type, label, className: "ui-button" });
  button.onclick = action;
  return button;
}

export function createColumnInspector({ onChange, onLoadDomain, onOpenFilters, onOpenBinding, refreshColumns }) {
  const expandedFilterColumns = new Set();
  let columnEditor = null;

  function discardEditor() {
    if (columnEditor) disposeSelects(columnEditor.element);
    columnEditor = null;
  }

  function reset() {
    discardEditor();
    expandedFilterColumns.clear();
  }

  // Move a pending binding out of the old selection before its selects are destroyed.
  function detachEditor(nextNodeId) {
    if (columnEditor && columnEditor.nodeId === nextNodeId) columnEditor.element.remove();
    else discardEditor();
  }

  function render({ host, node, draft, catalog }) {
    host.replaceChildren(helpHeading("Exposed columns", "fields"), element("p", {className:"hint", text:"Hiding a field removes it from preview outputs. Check any filters that still use it."}));
    const bindingsFor = indexColumnBindings(draft);
    const exposed = draft.exposedFields && new Set(draft.exposedFields.filter(f => f.table === node.id).map(f => f.column));
    for (const column of nodeColumns(draft, catalog, node)) {
      const toggle = element("input", {attrs:{type:"checkbox", "aria-label":`Expose ${node.label}.${column.name}`}});
      toggle.checked = !exposed || exposed.has(column.name);
      toggle.onchange = () => {
        setFieldExposure(draft, catalog, node.id, column.name, toggle.checked);
        onChange({ exposure: true, inspector: true, key, checked: toggle.checked });
      };
      const key = JSON.stringify([node.id, column.name]);
      const bindings = bindingsFor(node.id, column.name);
      const details = element("div", {className:"column-filter-details", attrs:{id:`column-filters-${crypto.randomUUID()}`}});
      details.hidden = !expandedFilterColumns.has(key);
      const expand = icon("expand", `Show filters for ${node.label}.${column.name}`, () => {
        if (expandedFilterColumns.has(key)) expandedFilterColumns.delete(key); else expandedFilterColumns.add(key);
        details.hidden = !expandedFilterColumns.has(key);
        expand.setAttribute("aria-expanded", String(!details.hidden));
      });
      expand.classList.add("column-filter-chevron");
      expand.setAttribute("aria-expanded", String(!details.hidden));
      expand.setAttribute("aria-controls", details.id);
      function editBinding(binding) {
        discardEditor();
        expandedFilterColumns.add(key);
        const editor = createColumnFilterEditor({
          draft, catalog, nodeId: node.id, column, binding, onLoadDomain, onChange, onOpenFilters,
          onClose() { columnEditor = null; refreshColumns(); },
        });
        columnEditor = { nodeId: node.id, column: column.name, element: editor };
        refreshColumns();
        editor.scrollIntoView({ block: "nearest" });
      }
      const add = icon("add", `Add filter to ${node.label}.${column.name}`, () => editBinding());
      add.disabled = !!node.derivation;
      if (node.derivation) add.dataset.uiTooltip = "Bind model filters to the calculation's source columns, not its calculated outputs.";
      const label = element("label", {className:"table-column-toggle"}, [toggle,element("span", {text:column.label || column.name}),element("small", {text:column.dataType})]);
      const row = element("section", {className:`table-filter-column${bindings.length ? " has-filters" : ""}`}, [element("div", {className:"table-filter-column__header"}, [expand,label,add]),details]);
      if (!bindings.length) details.append(element("p", {className:"hint", text:node.derivation ? "Model rules apply to this calculation through its source columns." : "No model filter conditions are bound to this column."}));
      for (const binding of bindings) {
          const { scope, alternative } = binding;
          const link=element("button", {className:"column-filter-binding__name",text:scope.label,attrs:{type:"button","aria-label":`Open filter ${scope.label}`}});
          link.onclick=()=>onOpenBinding(scope, link);
          const group=element("div",{className:"column-filter-option"},[element("div",{className:"column-filter-binding__header"},[
            link,
            ...(scope.alternatives.length>1 ? [element("small",{className:"column-filter-binding__option",text:alternative.label})] : []),
            element("small",{className:"column-filter-binding__kind",text:scope.kind==="required" ? "Required" : "Conditional"})])]);
          binding.conditions.forEach((condition,index)=>{
            const predicate=describeFilterCondition(condition,alternative,draft,{table:node.id,column:column.name});
            const edit = icon("edit", `Edit binding ${scope.label} for ${node.label}.${column.name}`, () => editBinding({
              scopeId: scope.id, alternativeId: alternative.id, conditionIndex: binding.conditionIndexes[index],
            }));
            edit.classList.add("column-filter-binding__edit");
            group.append(element("div",{className:"column-filter-binding__condition"},[
              element("p",{className:"column-filter-predicate matches-column",text:predicate}),edit]));
          });
          details.append(group);
      }
      if (columnEditor?.column===column.name) details.append(columnEditor.element);
      host.append(row);
    }
  }
  return { reset, detachEditor, render };
}
