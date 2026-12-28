import { element, replace } from "#common/dom.js";
import { createDesignTable } from "./design.js";
import { draftError } from "./draft-validation.js";

export function bindDesignControls({
  state, elements, commands, tableEditor, workspaceLayout, authoring, views, impact,
  inspectorPane, canvas, camera, isDesignWorkspace, selectedDesignTable, openDialog,
  updateHeader, showToast, fileDialogOpen,
}) {
  const bindings = new AbortController();
  const listen = (node, type, action) => node.addEventListener(type, action, { signal: bindings.signal });
  let tableSource = null;

  function update() {
    const designWorkspace = isDesignWorkspace();
    const busy = state.catalogLoading || state.designSubmitting || state.historySubmitting || workspaceLayout.status.layoutConflict || tableEditor.hasDraft;
    const selected = selectedDesignTable();
    const hasTargetKey = state.design?.content.tables.some(table => (
      table.keys.some(key => key.kind === "primary" || key.kind === "unique")
    ));
    elements.createTableButton.disabled = !designWorkspace || busy;
    elements.createRelationshipButton.disabled = !designWorkspace || busy || !hasTargetKey;
    for (const [button, active, action, cancel] of [
      [elements.createRelationshipButton, authoring.relationshipAuthoring, "Create relationship", "Cancel relationship selection"],
      [elements.createKeyButton, authoring.keyAuthoring, "Create primary or unique key", "Cancel key selection"],
      [elements.createIndexButton, authoring.indexAuthoring, "Create index", "Cancel index selection"],
    ]) {
      button.classList.toggle("active", active);
      button.setAttribute("aria-pressed", String(active));
      button.dataset.uiTooltip = active ? cancel : action;
    }
    elements.createKeyButton.disabled = !designWorkspace || busy || !state.design?.content.tables.length;
    elements.createIndexButton.disabled = !designWorkspace || busy || !state.design?.content.tables.length;
    elements.deleteTableButton.disabled = !selected || busy;
    elements.browseViewsTool.disabled = !designWorkspace || state.catalogLoading;
    elements.createViewTool.disabled = !designWorkspace || busy;
    views.syncActions();
    elements.createFunctionButton.disabled = !designWorkspace || busy;
    elements.typesButton.disabled = !designWorkspace || busy;
    elements.createTypeButton.disabled = !designWorkspace || busy;
    elements.createTriggerButton.disabled = !designWorkspace || busy || !(
      state.design?.content.tables.length || state.design?.content.views.length
    );
    elements.undoDesignButton.disabled = !designWorkspace || busy || !state.designHistory?.canUndo;
    elements.redoDesignButton.disabled = !designWorkspace || busy || !state.designHistory?.canRedo;
    elements.resetDesignButton.disabled = !designWorkspace || busy || !state.designHistory?.canResetToBaseline;
    elements.undoDesignButton.dataset.uiTooltip = state.designHistory?.undo
      ? `Undo: ${state.designHistory.undo.title}${state.designHistory.undo.crossesBaseline ? " · crosses the PostgreSQL baseline" : ""}`
      : "Nothing to undo";
    elements.redoDesignButton.dataset.uiTooltip = state.designHistory?.redo
      ? `Redo: ${state.designHistory.redo.title}${state.designHistory.redo.crossesBaseline ? " · crosses the PostgreSQL baseline" : ""}`
      : "Nothing to redo";
    elements.resetDesignButton.dataset.uiTooltip = state.designHistory?.canResetToBaseline
      ? `Reset desired design to ${state.designHistory.baseline.label}`
      : state.designHistory?.resetBlockedReason || "Design already matches its baseline";
    elements.undoDesignButton.setAttribute("aria-label", elements.undoDesignButton.dataset.uiTooltip);
    elements.redoDesignButton.setAttribute("aria-label", elements.redoDesignButton.dataset.uiTooltip);
    elements.resetDesignButton.setAttribute("aria-label", elements.resetDesignButton.dataset.uiTooltip);
  }


  function openDesignTableEditor() {
    if (!isDesignWorkspace() || !state.design || state.catalogLoading) return;
    authoring.cancelColumnAuthoring();
    tableSource = state.design;
    elements.designTableForm.reset();
    tableEditor.clearColumns(elements.designColumns);
    replace(elements.designTableStatus);
    elements.designTableTitle.textContent = "Create table";
    elements.designTableCopy.textContent = "Add a table and its initial columns. Saving replaces one exact design revision and never contacts PostgreSQL.";
    elements.saveDesignTableButton.textContent = "Create table";
    elements.designTableName.value = "";
    tableEditor.appendColumn({ name: "id", dataType: "bigint", nullable: false, primary: true });
    tableEditor.appendColumn({ name: "name", dataType: "text", nullable: false });
    openDialog(elements.designTableDialog);
    elements.designTableName.focus();
  }

  async function submitDesignTable(event) {
    event.preventDefault();
    if (state.designSubmitting || !isDesignWorkspace() || !state.design || !tableSource) return;
    let table;
    try {
      table = createDesignTable(elements.designTableName.value, tableEditor.columnValues());
      if (tableSource.content.tables.some(item => item.name === table.name)) {
        throw new Error("A table with this name already exists in the design.");
      }
    } catch (error) {
      replace(elements.designTableStatus, draftError("table", error));
      return;
    }
    const content = structuredClone(tableSource.content);
    content.tables.push(table);
    state.designSubmitting = true;
    elements.saveDesignTableButton.disabled = true;
    update();
    replace(elements.designTableStatus, element("span", { text: "Validating and saving the desired schema…" }));
    try {
      const design = await commands.replaceActiveDesign(content, { selectedTableId: table.id, source: tableSource });
      if (!design) return;
      inspectorPane.expand();
      // Measure the final dock inset while the create dialog still covers the canvas.
      for (const transition of elements.inspector.getAnimations()) {
        if (transition.transitionProperty === "height" || transition.transitionProperty === "width") transition.finish();
      }
      elements.designTableDialog.close();
      canvas.select(table.id, { notify: true });
      canvas.locateTable(table.id, { preserveView: true });
      camera.schedule();
      await workspaceLayout.saveNow();
      if (state.design !== design) return;
      showToast(`Created ${table.name} in design revision ${design.revision}.`);
    } catch (error) {
      replace(elements.designTableStatus, commands.conflictPanel(error));
    } finally {
      state.designSubmitting = false;
      elements.saveDesignTableButton.disabled = false;
      updateHeader();
    }
  }

  function confirmDeleteDesignTable() {
    const table = selectedDesignTable();
    if (table) impact.requestDesignObjectDeletion(table.id, { statusTarget: elements.inspectorTableStatus });
  }

  listen(document, "keydown", event => {
    if (event.defaultPrevented || fileDialogOpen()) return;
    if (event.key !== "Escape" && !event.ctrlKey && !event.metaKey) return;
    if (document.querySelector("dialog:modal, dialog:focus-within")) return;
    if (event.key === "Escape" && authoring.active) authoring.cancelColumnAuthoring();
    const target = event.target;
    const nativeEditor = target instanceof HTMLElement && (
      target.matches("input, textarea, select") || target.isContentEditable
    );
    const modifier = event.ctrlKey || event.metaKey;
    const key = event.key.toLowerCase();
    if (!nativeEditor && !event.altKey && modifier && (key === "z" || key === "y")) {
      const direction = key === "y" || (key === "z" && event.shiftKey) ? "redo" : "undo";
      event.preventDefault();
      void commands.move(direction);
    }
  });
  listen(elements.createTableButton, "click", openDesignTableEditor);
  listen(elements.deleteTableButton, "click", confirmDeleteDesignTable);
  listen(elements.undoDesignButton, "click", () => commands.move("undo"));
  listen(elements.redoDesignButton, "click", () => commands.move("redo"));
  listen(elements.resetDesignButton, "click", commands.reset);
  listen(elements.addDesignColumnButton, "click", () => tableEditor.appendColumn());
  listen(elements.designTableForm, "submit", submitDesignTable);
  listen(elements.designTableDialog, "close", () => {
    if (!elements.designTableDialog.open) tableSource = null;
  });

  return { update, openDesignTableEditor, destroy: () => bindings.abort() };
}
