import { validateLogicalRelationship } from "./logical-relationships.js";
import { columnPairs, mappingLabel } from "./relationships.js";
import { element } from "#common/dom.js";
import { helpButton, helpHeading } from "./help.js";
import { modelSelect, disposeSelects } from "./select.js";
import { isAlias, ensureAliasConnections, removeModelNode, aliasImpact, suggestedAliasLabel } from "./alias-model.js";
import { createColumnInspector } from "./column-inspector.js";
import { nodeColumns } from "./model-columns.js";
import { openDerivedSource } from "./derived-dialog.js";
import { conditionSummary } from "./derived-conditions.js";
import { createIconButton } from "#common/ui.js";
import { filtersAffectingNode } from "./model-filter-links.js";
import { exposedFields, setFieldExposure, inheritAliasExposure } from "./model-state.js";
import { acceptSourceIssue, ensureSourceConnections, reconcileSourceCatalog } from "./source-reconciliation.js";

const $ = id => document.getElementById(id);

export function createModelInspector({ draft, catalog, canvas, outline, validation }, {
  changed, loadDomainOptions, openContextFilter, showError, refreshForms, panel, reveal, selection,
}) {
  let selected = selection;
  const columnInspector = createColumnInspector({
    refreshColumns: renderTableColumns,
    onChange: changed, onLoadDomain: loadDomainOptions, onOpenFilters: () => panel("filters"),
    onOpenBinding: (scope, link) => openContextFilter(scope, null, link),
  });
  const name = id => draft.nodes.find(n => n.id === id)?.label || id;
  const columns = id => nodeColumns(draft, catalog, draft.nodes.find(n => n.id === id));
  function icon(type, label, action) { const b = createIconButton({ icon: type, label }); b.onclick = action; return b; }
  function sourceIssueNotice(issue) {
    const notice=element("div",{className:`warning source-drift-${issue.severity || "breaking"}`},[element("span",{text:issue.message})]);
    if(issue.acknowledge) {
      const accept=element("button",{type:"button",className:"ui-button",text:"Accept current source"});
      accept.onclick=()=>{
        if(!confirm(`${issue.message}\n\nAccept the current database definition as the model baseline? Changed foreign-key connections will be disabled and must be explicitly re-enabled.`))return;
        if(acceptSourceIssue(draft,catalog,issue)){
          showError(); refreshForms(); changed();
        }
      };
      notice.append(accept);
    }
    return notice;
  }
  function renderObjectSourceIssues(){
    $("object-source-issues")?.remove();
    if($("table-inspector").hidden||!selected)return;
    const node=draft.nodes.find(candidate=>candidate.id===selected.node);
    const edge=draft.edges.find(candidate=>candidate.id===selected.edge);
    const relevant=validation.issues.filter(issue=>
      (node&&(issue.nodeId===node.id||(issue.nodeIds||[]).includes(node.id)||issue.table===node.table))||
      (edge&&(issue.edgeId===edge.id||(issue.edgeIds||[]).includes(edge.id)||(issue.relationshipId && issue.relationshipId===edge.relationshipId))));
    if(!relevant.length)return;
    const section=element("section",{className:"editor-section source-change-section",attrs:{id:"object-source-issues"}},[helpHeading("Source changes","drift"),...relevant.map(sourceIssueNotice)]);
    $("selection-inspector").prepend(section);
  }

  function inspectSelection(next = selected) {
    selected = next;
    reveal(selected);
    renderSelection();
    renderObjectFilters();
    renderObjectSourceIssues();
    $("table-pane").scrollTop = 0;
  }

  function renderObjectFilters() {
    const previous=$("object-filters");previous?.remove();
    const node=draft?.nodes.find(n=>n.id===selected?.node);if(!node)return;
    const section=element("section",{className:"editor-section",attrs:{id:"object-filters","aria-label":"Filters affecting this object"}},[helpHeading("Filters affecting this object","scopes")]);
    const relevant=filtersAffectingNode(draft,node.id);
    if(!relevant.length)section.append(element("p",{className:"hint",text:"No model filters affect this object yet."}));
    for(const {scope,direct} of relevant){
      const link=element("button",{type:"button",className:"ui-button object-filter-link",text:scope.label});
      link.onclick=()=>openContextFilter(scope,null,link);
      section.append(link,element("small",{className:"hint",text:`${scope.kind==="required"?"Always evaluate":"Source-conditional"} · ${scope.requirement==="optional"?"Optional":"Required"} · ${direct?"bound to this source or its calculation inputs":"applies across the model"}`}));
    }
    if (relevant.length && $("table-columns")) $("table-columns").before(section);
    else $("selection-inspector").append(section);
  }
  function refreshRelationships(next) {
    outline.renderRelationships(draft, catalog);
    canvas.rebuildLinks();
    changed();
    if (next) inspectSelection(next);
    else panel("model");
  }
  function editLogicalRelationship(existing) {
    const nodes = draft.nodes.filter(node => !node.derivation && catalog.tables.some(table => table.name === node.table));
    if (!nodes.length) return;
    const value = { ...existing };
    const host = $("selection-inspector");
    $("table-inspector-title").textContent = "Logical relationship";
    const render = () => {
      disposeSelects(host); host.replaceChildren(element("h3",{text:"Edit logical relationship"}),element("p",{className:"hint",text:"Join two columns by equality. This relationship belongs to the model and does not create a database constraint. Query traversal follows the model’s starting object."}));
      for (const side of ["source","target"]) {
        host.append(labeled(side === "source" ? "From object" : "To object", modelSelect(`${side} object`,nodes.map(node=>[node.id,node.label]),value[side],id=>{value[side]=id;value[`${side}Column`]="";render();})));
        host.append(labeled("Column",modelSelect(`${side} column`,[["","Choose column"],...columns(value[side]).map(column=>[column.name,column.name])],value[`${side}Column`],column=>{value[`${side}Column`]=column;})));
      }
      const error=element("p",{className:"warning",attrs:{role:"alert"}});
      const save=element("button",{type:"button",className:"ui-button primary",text:"Save relationship"});
      save.onclick = () => {
        error.textContent = validateLogicalRelationship(value, draft, catalog);
        if (error.textContent) return;
        Object.assign(existing, value);
        refreshRelationships(selected);
      };
      const cancel = element("button", { type: "button", className: "ui-button", text: "Cancel" });
      cancel.onclick = () => inspectSelection();
      host.append(error,element("div",{className:"actions"},[save,cancel]));
    };
    render(); host.scrollIntoView({block:"nearest"});
  }
  function labeled(text, control) { return element("label", { className: "stack" }, [text,control]); }
  function nextAliasLabel(node) {
    return suggestedAliasLabel(draft.nodes, node);
  }
  function editDerived(owner, existing, initial) {
    openDerivedSource({draft,catalog,owner,existing,initial,onLoadDomain:loadDomainOptions,onApply:node=>{
      const exposure=exposedFields(draft,catalog);
      const previous=new Set(existing?.derivation.outputs.map(output=>output.id) || []);
      if(existing) draft.nodes[draft.nodes.indexOf(existing)]=node;
      else { canvas?.placeNode(node, draft.nodes.find(candidate => candidate.id === node.derivation.source)); draft.nodes.push(node); }
      const available=new Set(nodeColumns(draft,catalog,node).map(c=>c.name));
      draft.fields=draft.fields.filter(f=>f.table!==node.id || available.has(f.column));
      draft.exposedFields=exposure.filter(f=>f.table!==node.id || available.has(f.column));
      for(const output of node.derivation.outputs) if(!previous.has(output.id)) setFieldExposure(draft,catalog,node.id,output.id,true);
      selected={node:node.id}; refreshForms(); changed(); if ($("table-inspector").hidden) inspectSelection();
    }});
  }
  function renderSelection() {
    const selectedNode = draft.nodes.find(n => n.id === selected?.node);
    columnInspector.detachEditor(selectedNode?.id);
    const host = $("selection-inspector");
    host.hidden = false;
    disposeSelects(host);
    host.replaceChildren();
    $("table-inspector-title").textContent = selectedNode?.label || (selected?.edge ? "Relationship" : "Select a table");
    $("table-inspector-kind").textContent = selectedNode ? (isAlias(selectedNode) ? "TABLE ALIAS" : "MODEL TABLE") : "MODEL CONNECTION";
    $("alias-tools").hidden = Boolean(selected);
    if (selected?.node) {
      const node = draft.nodes.find(n => n.id === selected.node); if (!node) return;
      if(node.derivation) {
        $("table-inspector-kind").textContent=node.derivation.kind==="row" ? "ROW CALCULATION" : "RELATED SUMMARY";
        host.append(element("h3",{text:node.label}),element("p",{className:"hint",text:`Source: ${name(node.derivation.source)}. ${node.derivation.kind==="row" ? "Calculated directly in SELECT; no extra join." : `One row per ${node.derivation.groupBy.join(" + ")}. Connects to ${name(node.derivation.connection?.target || node.derivation.source)}${node.derivation.connection ? ` (${node.derivation.connection.columns.map(p=>`${p.source} → ${p.target}`).join(", ")})` : ""}.`}`}),icon("edit","Edit calculated source",()=>editDerived(null,node)),icon("delete","Delete calculated source",()=>{
          if(!confirm(`Remove “${node.label}” and its output selections from this model? No database data is deleted.`))return;
          try { removeModelNode(draft,node.id);selected=null;refreshForms();changed(); } catch(error) {showError(error.message);}
        }));
        for(const output of node.derivation.outputs) {
          host.append(element("p",{className:"hint",text:`${output.label}: ${output.operation}(${name(output.nodeId || node.derivation.source)}.${output.column}${output.operand ? `, ${output.operand}` : ""})`}));
          if(output.conditions?.length) host.append(element("p",{className:"hint",text:`Only when: ${output.conditions.map(c=>`(${conditionSummary(c,draft)})`).join(" AND ")}`}));
        }
        host.append(element("section",{attrs:{id:"table-columns"}}));renderTableColumns();return;
      }
      host.append(element("div", { className: "section-heading" }, [
        element("code", { text: node.table }), helpButton("aliases"),
      ]));
      if (!catalog.tables.some(t => t.name === node.table)) {
        host.append(element("p", { className:"warning", text:"This source table is unavailable. Choose its intended replacement; columns and relationships will be validated, not guessed." }),
          modelSelect("Replacement source table", [["", "Choose replacement source"], ...catalog.tables.map(t => [t.name,t.name])], "", value => {
            if (!value) return;
            node.table = value;
            const notice = reconcileSourceCatalog(draft, catalog, node.id);
            ensureAliasConnections(draft, catalog, node.id);
            refreshForms();
            changed();
            showError(notice);
          }));
      }
      const label = element("input", { attrs: { "aria-label": "Object label", maxlength: 100 } }); label.value = node.label;
      label.onchange = () => {
        label.value = label.value.trim() || node.table;
        if (label.value === node.label) return;
        node.label = label.value;
        aliasName.setAttribute("aria-label", `Alias name for ${node.label}`);
        if (aliasForm.hidden) aliasName.value = nextAliasLabel(node);
        const action = `${missingSource ? "Remove missing object" : "Remove from model"} ${node.label}`;
        remove.setAttribute("aria-label", action);
        remove.dataset.uiTooltip = action;
        refreshForms(node);
        changed();
      };
      const alias = element("button", { type: "button", className: "ui-button", text: "Create alias" });
      const aliasForm = element("form", { className: "selected-alias-form" }); aliasForm.hidden = true;
      const aliasName = element("input", { attrs: { "aria-label": `Alias name for ${node.label}`, maxlength: 100 } });
      aliasName.value = nextAliasLabel(node);
      const createAlias = element("button", { type: "submit", className: "ui-button primary", text: "Add alias to model" });
      const cancelAlias = element("button", { type: "button", className: "ui-button", text: "Cancel" });
      aliasName.oninput = () => { createAlias.disabled = !aliasName.value.trim(); };
      aliasForm.onsubmit = event => { event.preventDefault(); if (aliasName.value.trim()) addAlias(node.table, aliasName.value.trim(), node); };
      cancelAlias.onclick = () => { aliasForm.hidden = true; alias.hidden = false; alias.focus(); };
      aliasForm.append(labeled("Alias / role name", aliasName), element("div", { className: "actions" }, [createAlias,cancelAlias]));
      alias.onclick = () => {
        alias.hidden = true; aliasForm.hidden = false; aliasName.focus(); aliasName.select();
      };
      aliasForm.prepend(element("p", { className: "hint", text: "Enable only the connections needed for this role." }));
      const missingSource=!catalog.tables.some(t=>t.name===node.table);
      const remove = icon("delete",`${missingSource ? "Remove missing object" : "Remove from model"} ${node.label}`,()=>{
        const impact=aliasImpact(draft,node.id);
        if(!confirm(`Remove model object “${node.label}”? This removes ${impact.connections} connections and ${impact.fields} selected output fields. ${impact.bindings} filter conditions will need a new source binding. ${impact.isRoot?"Another available object becomes the starting object. ":""}The physical table or view and its data are not deleted.`))return;
        try {removeModelNode(draft,node.id);} catch(error) {showError(error.message);return;}
        selected=null;validation.clear();refreshForms();changed();
        showError(impact.bindings ? "Object removed. Rebind its affected filter conditions before running the model." : "");
      });
      const calculation=element("button",{type:"button",className:"ui-button",text:"Add calculated source",attrs:{"data-ui-tooltip":"Define row calculations or summarize related records without changing the database."}});
      calculation.onclick=()=>editDerived(node);
      host.append(labeled("Business label", label), element("div", { className: "source-actions" }, [alias, calculation, remove]), aliasForm,
        element("section", { attrs: { id: "table-columns" } }), element("div", { attrs: { id: "node-connections" } }));
      renderTableColumns();
      outline.inspectNode(node.id);
      outline.update(draft, new Set(validation.diagnostics.cycleEdges), new Set(validation.plan?.usedRelationships));
    } else if (selected?.edge) {
      const edge = draft.edges.find(e => e.id === selected.edge); if (!edge) return;
      if (edge.kind === "logical") {
        host.append(element("h3",{text:"Logical relationship"}),element("p",{className:"hint",text:`${name(edge.source)}.${edge.sourceColumn} = ${name(edge.target)}.${edge.targetColumn}`}),element("p",{className:"hint",text:"Model equality join; no database constraint is created."}),icon("edit","Edit logical relationship",()=>editLogicalRelationship(edge)),icon("delete","Delete logical relationship",()=>{if(!confirm("Remove this logical relationship from the model?"))return;draft.edges=draft.edges.filter(other=>other.id!==edge.id);selected=null;refreshRelationships();}));
        const enabled=element("input",{attrs:{type:"checkbox","aria-label":"Relationship enabled"}});enabled.checked=edge.enabled;enabled.onchange=()=>{edge.enabled=enabled.checked;changed();};host.append(labeled("Enabled",enabled));
        return;
      }
      const r = catalog.relationships.find(relation => relation.id === edge.relationshipId);
      if (!r) {
        const source = draft.nodes.find(n => n.id === edge.source), target = draft.nodes.find(n => n.id === edge.target);
        const replacements=catalog.relationships.filter(relation=>relation.sourceTable===source?.table && relation.targetTable===target?.table && !draft.edges.some(other=>other.id!==edge.id && other.relationshipId===relation.id && other.source===edge.source && other.target===edge.target));
        host.append(element("p", { className:"warning", text:"This foreign key no longer connects these objects. Choose a replacement and enable it after review, or remove this relationship." }),
          modelSelect("Replacement foreign key", [["","Choose replacement foreign key"],...replacements.map(relation=>[relation.id,mappingLabel(name(edge.source),name(edge.target),columnPairs(relation))])],"",value=>{
            if(!value)return;edge.relationshipId=value;edge.enabled=false;refreshRelationships(selected);
          }),
          icon("delete", "Remove missing relationship", () => { if(!confirm("Remove this missing relationship from the model? No database objects or data will be changed."))return;draft.edges = draft.edges.filter(e => e.id !== edge.id); selected = null; refreshRelationships(); }));
        if(!replacements.length)host.append(element("p",{className:"hint",text:"No unused foreign key connects these physical source tables. Repair missing tables first or remove this connection."}));
        return;
      }
      host.append(helpHeading("Relationship role", "aliases"),
        element("p", { className: "hint", text: mappingLabel(r.sourceTable, r.targetTable, columnPairs(r)) }),
        element("p", { className: "hint", text: "The database defines these columns. Choose the model object for each role." }));
      for (const side of ["source","target"]) {
        const select = modelSelect(`${side} occurrence`, draft.nodes.filter(n => !n.derivation && n.table === r[`${side}Table`]).map(n => [n.id,n.label]), edge[side], value => {
          const next={...edge,[side]:value};
          if(draft.edges.some(e=>e.id!==edge.id && e.relationshipId===edge.relationshipId && e.source===next.source && e.target===next.target)) {
            showError("That connection is already available. Toggle the existing connection instead.");renderSelection();return;
          }
          edge[side]=value;showError();refreshRelationships(selected);
        });
        host.append(labeled(`${side === "source" ? "From" : "To"} object`,select));
      }
      const checkbox = element("input", { attrs: { type:"checkbox","aria-label":"Relationship enabled" } }); checkbox.checked = edge.enabled;
      checkbox.onchange = () => { edge.enabled = checkbox.checked; changed(); };
      host.append(labeled("Enabled",checkbox));
    }
  }
  function renderTableColumns() {
    const node = draft.nodes.find(n => n.id === selected?.node);
    const host = $("table-columns");
    if (host && node) columnInspector.render({ host, node, draft, catalog });
  }
  function addAlias(table, label, source = draft.nodes.find(n => n.table === table)) {
    const copy = { id: `alias_${crypto.randomUUID().replaceAll("-","").slice(0,12)}`, table, label };
    canvas?.placeNode(copy, source);
    draft.nodes.push(copy); inheritAliasExposure(draft, source?.id, copy.id); ensureAliasConnections(draft,catalog,copy.id); selected={node:copy.id}; refreshForms(); changed();
    $("table-pane").scrollTop=0;
  }
  function addTable(table) {
    if (draft.nodes.some(node => !node.derivation && node.id === table && node.table === table)) {
      showError(`“${table}” is already in this model.`); return;
    }
    const source = catalog.tables.find(candidate => candidate.name === table);
    if (!source) { showError(`“${table}” is not available from this source.`); return; }
    const position = catalog.positions?.find(candidate => candidate.name === table);
    const node = { id: table, table, label: table,
      ...(Number.isFinite(position?.x) && Number.isFinite(position?.y) ? { x: position.x, y: position.y } : {}) };
    draft.nodes.push(node);
    const canonical = new Map(draft.nodes.filter(candidate => !candidate.derivation && candidate.id === candidate.table)
      .map(candidate => [candidate.table, candidate.id]));
    ensureSourceConnections(draft, catalog, canonical, node.id);
    selected = { node: node.id }; validation.clear(); refreshForms(); changed();
    $("table-pane").scrollTop = 0;
  }
  function renderAliasTools() {
    const host = $("alias-tools"); disposeSelects(host);
    host.replaceChildren(element("h3", { text: "Add table or view" }));
    let table = "";
    const existingSource = () => draft.nodes.find(node => !node.derivation && node.table === table);
    const alias = element("input", { attrs: { type: "checkbox", "aria-label": "Add as alias" } });
    const aliasName = element("input", { attrs: { "aria-label": "Alias name", maxlength: 100 } });
    const nameField = labeled("Alias name", aliasName);
    const hint = element("p", { className: "hint" });
    const create = element("button", { type: "button", className: "ui-button primary", text: "Add table to model" });
    const update = () => {
      const existing = existingSource();
      alias.disabled = Boolean(existing) || !table;
      const asAlias = Boolean(existing) || alias.checked;
      nameField.hidden = !asAlias;
      create.textContent = asAlias ? "Add alias to model" : "Add table to model";
      create.disabled = !table || (asAlias && !aliasName.value.trim());
      hint.textContent = existing ? "This source is already in the model, so it will be added as an alias."
        : "Choose Add as alias to give this source a separate role, even when it is not yet in the model.";
    };
    const source = modelSelect("Table to add", [["", "Choose a table or view"], ...catalog.tables.map(t => [t.name, t.name])], table, value => {
      table = value;
      alias.checked = Boolean(existingSource());
      aliasName.value = nextAliasLabel(existingSource() || { table, label: table });
      update();
    });
    alias.onchange = update;
    aliasName.oninput = update;
    create.onclick = () => {
      if (create.disabled) return;
      if (existingSource() || alias.checked) addAlias(table, aliasName.value.trim(), existingSource());
      else addTable(table);
    };
    host.append(labeled("Database table or view", source), labeled("Add as alias", alias), nameField, hint, create);
    update();
    if (!catalog.tables.length) hint.textContent = "No tables or views are available in this schema.";
  }
  function openAddTable() {
    if (!draft) return;
    inspectSelection(null);
    renderAliasTools();
    $("table-inspector-title").textContent = "Add table";
    $("table-inspector-kind").textContent = "MODEL SOURCE";
    $("selection-inspector").hidden = true;
    $("alias-tools").hidden = false;
    $("alias-tools").querySelector("input")?.focus();
  }

  return {
    inspectSelection, renderObjectFilters, renderObjectSourceIssues, renderTableColumns,
    editDerived, sourceIssueNotice, openAddTable, refreshRelationships,
    get selected() { return selected; },
    destroy: columnInspector.reset,
  };
}
