import { element, errorPanel, replace } from "#common/dom.js";
import { byId } from "./workspace-elements.js";
import { createStatePanel, closeDetailsMenus, downloadContent } from "#common/ui.js";
import { syncWorkspaceToolbar } from "./workspace-toolbar.js";
import { catalogTableId, catalogViewId, selectedCatalogTable } from "./workspace-state.js";
import { renderCatalogStats } from "./catalog.js";
import { renderInspector } from "./catalog-inspector.js";

export function stateCard(mark, title, copy, actionLabel, onAction, loading = false) {
  let action = null;
  if (actionLabel && onAction) {
    action = element("button", { className: "ui-button primary", type: "button", text: actionLabel });
    action.addEventListener("click", onAction);
  }
  return createStatePanel({
    mark,
    title,
    message: copy,
    action,
    variant: loading ? "loading" : null,
    surface: true,
    className: "state-card",
  });
}

export function bindWorkspaceDisplay({
  api, elements, signal, state, commitWorkspaceState, canvas, camera, inspectorPane, inspectorData, tableEditor,
  tableBrowser, views, browsers, relationPreview, identity, workspaceLayout, layoutControls, migrationReview,
  authoring, designEditors, designControls, renderSqlTarget, openConnections, openWorkspaces,
  showToast, errorToast, syncWorkspaceNavigation, setLayer, refreshCatalog, bootstrap, isMutating,
}) {
  let frame = null;
  const updateDesignControls = designControls.update;
  const { openDesignTriggerEditor, confirmDeleteDesignTrigger } = designEditors;
  const {
    browseViewsTool, canvas: canvasElement, catalogState, catalogStats, downloadCatalogButton,
    downloadCatalogLabel, exportDesignSqlButton, inspector, inspectorContent, inspectorEmpty,
    inspectorEmptyCopy, inspectorEyebrow, inspectorTableName, inspectorTitle, refreshCatalogButton,
    reviewMigrationButton, toolRail, viewsSearch,
  } = elements;

  function notifyWorkspaceTransition(transition, metadata = {}) {
    if (transition.changed.catalog || transition.changed.activeWorkspace) {
      tableBrowser.setCatalog(state.catalog, state.activeWorkspace?.id);
    }
    if (transition.changed.selectedTableId) {
      relationPreview.close();
      tableBrowser.setSelection(state.selectedTableId);
    }
    if (transition.changed.selectedViewId) views.resetOutput();
    const catalogSurfaceChanged = transition.changed.catalog || transition.changed.designLayout;
    if (metadata.canvas !== false && (catalogSurfaceChanged || metadata.canvasPositions)) {
      if (state.catalog) {
        const positions = metadata.canvasPositions ?? workspaceLayout.positions();
        if (metadata.canvasMode === "positions") canvas.setPositions(positions);
        else canvas.setCatalog(state.catalog, positions, state.selectedTableId);
      } else canvas.clear();
    }
    if (transition.changed.catalog || transition.changed.activeWorkspace || transition.changed.selectedViewId) {
      void views.sync();
    }
    if (metadata.render === false) {
      updateHeader();
      return;
    }
    renderCatalogSurfaces();
    renderCatalogState();
    updateHeader();
  }

  function updateHeader() {
    camera.updateFit();
    const designWorkspace = Boolean(state.activeWorkspace);
    identity.update({ ...state, ...workspaceLayout.status });
    layoutControls.update();
    refreshCatalogButton.disabled = state.catalogLoading
      || state.designSubmitting
      || state.historySubmitting
      || isMutating();
    refreshCatalogButton.dataset.uiTooltip = designWorkspace ? "Refresh saved design" : "Open workspaces";
    refreshCatalogButton.setAttribute("aria-label", refreshCatalogButton.dataset.uiTooltip);
    updateDesignControls();
    tableEditor.updateActions();
    downloadCatalogLabel.textContent = designWorkspace ? "Download desired design JSON" : "Download live catalog JSON";
    exportDesignSqlButton.disabled = !designWorkspace || !state.design || state.catalogLoading;
    reviewMigrationButton.disabled = !migrationReview.available()
      || state.catalogLoading
      || state.designSubmitting
      || state.historySubmitting
      || tableEditor.hasDraft;
    reviewMigrationButton.dataset.uiTooltip = migrationReview.available()
      ? "Compare this saved design with its live PostgreSQL target"
      : "Migration review requires a database-backed design workspace";
    inspectorEyebrow.textContent = designWorkspace ? "Edit designed table" : "Read-only table inspector";
    inspectorEmptyCopy.textContent = designWorkspace
      ? "Select a designed table to inspect its columns, constraints, indexes, and relationships."
      : "Select a live table to inspect columns, constraints, indexes, triggers, and relationships.";
    canvasElement.setAttribute("aria-label", designWorkspace ? "Desired schema table diagram canvas" : "Live table diagram canvas");
    inspectorData.syncWorkspace(state.activeWorkspace);
    renderSqlTarget();
  }

  function renderCatalogState() {
    replace(catalogState);
    if (!state.startupComplete) {
      catalogState.append(stateCard("…", "Loading active server state", "Checking your connection and loading workspaces.", null, null, true));
      return;
    }
    if (state.runtimeError) {
      catalogState.append(errorPanel(state.runtimeError, { retryLabel: "Retry server checks", onRetry: bootstrap }));
      return;
    }
    if (!state.activeWorkspace) {
      const welcome = byId("workspace-welcome").content.cloneNode(true);
      welcome.querySelector("[data-open]").addEventListener("click", openWorkspaces);
      welcome.querySelector("[data-connect]").addEventListener("click", openConnections);
      catalogState.append(welcome);
      return;
    }
    if (state.catalogLoading) {
      catalogState.append(stateCard("…", "Loading saved design", state.activeWorkspace.name, null, null, true));
      return;
    }
    if (state.catalogError) {
      const panel = errorPanel(state.catalogError, { retryLabel: "Retry catalog", onRetry: refreshCatalog });
      if (workspaceLayout.hasDraft()) {
        panel.append(element("p", { text: "Your unsaved positions are still here. Retry to review them on the refreshed design." }));
      }
      catalogState.append(panel);
      return;
    }
    const failure = layoutControls.failurePanel();
    if (failure) {
      catalogState.append(failure);
      return;
    }
    if (state.catalog && !state.catalog.tables.length) {
      catalogState.append(stateCard("+", "Start with a table", "Add columns and choose a primary key to start your diagram.", "Create table", designControls.openDesignTableEditor));
    }
  }

  function renderActiveInspector(table) {
    const desired = state.catalog?.source === "design";
    renderInspector({
      inspector,
      empty: inspectorEmpty,
      content: inspectorContent,
      title: inspectorTitle,
      table,
      catalog: state.catalog,
      onAddKey: desired && table ? () => authoring.startKeyAuthoring({ tableId: table.designId }) : null,
      onEditKey: desired ? authoring.editDesignKey : null,
      onDeleteKey: desired ? authoring.confirmDeleteDesignKey : null,
      onAddCheck: desired && table ? () => authoring.openDesignCheckEditor({ tableId: table.designId }) : null,
      onEditCheck: desired ? authoring.editDesignCheck : null,
      onDeleteCheck: desired ? authoring.confirmDeleteDesignCheck : null,
      onAddIndex: desired && table ? () => authoring.startIndexAuthoring({ tableId: table.designId }) : null,
      onEditIndex: desired ? authoring.editDesignIndex : null,
      onDeleteIndex: desired ? authoring.confirmDeleteDesignIndex : null,
      onAddTrigger: desired && table ? () => openDesignTriggerEditor(null, table.name) : null,
      onEditTrigger: desired ? trigger => openDesignTriggerEditor(trigger.designId) : null,
      onDeleteTrigger: desired ? confirmDeleteDesignTrigger : null,
      onAddRelationship: desired && table ? () => authoring.startRelationshipAuthoring() : null,
      onEditRelationship: desired ? authoring.editDesignRelationship : null,
      onDeleteRelationship: desired ? authoring.confirmDeleteDesignRelationship : null,
      showTableDetails: !desired,
      onPreviewRows: !desired && table && state.activeWorkspace?.connectionId ? () => relationPreview.open(table) : null,
    });
    tableEditor.render(desired ? table : null);
    inspectorData.syncContext(table);
  }

  function selectTable(value, { historyMode = "push" } = {}) {
    const table = value && typeof value === "object"
      ? state.catalog?.tables.find(item => catalogTableId(item) === catalogTableId(value)) || null
      : state.catalog?.tables.find(item => (
        catalogTableId(item) === value || item.name === value
      )) || null;
    const tableId = catalogTableId(table);
    if (tableEditor.hasDraft && tableId !== state.selectedTableId) {
      showToast("Save or discard the current table changes before selecting another table.");
      if (state.selectedTableId) canvas.select(state.selectedTableId, { focus: true });
      inspectorPane.reveal();
      inspectorTableName.focus();
      return;
    }
    if (table && tableId === state.selectedTableId && inspectorPane.available) {
      inspectorPane.reveal();
      return;
    }
    if (tableId !== state.selectedTableId) inspectorData.close();
    commitWorkspaceState({ selectedTableId: tableId }, { render: false, canvas: false });
    renderActiveInspector(table);
    if (table) inspectorPane.reveal();
    else inspectorPane.setAvailable(false, { reset: true });
    updateDesignControls();
    syncWorkspaceNavigation(historyMode);
  }

  function renderCatalogSurfaces() {
    renderCatalogStats(catalogStats, state.catalog);
    const selectedTable = selectedCatalogTable(state.catalog, state.selectedTableId);
    renderActiveInspector(selectedTable);
    if (selectedTable) {
      if (!inspectorPane.available) inspectorPane.reveal();
    } else inspectorPane.setAvailable(false, { reset: true });
    updateDesignControls();
    views.render();
    browsers.sync();
  }

  function selectView(view, { historyMode = "push" } = {}) {
    commitWorkspaceState({ selectedViewId: catalogViewId(view) }, { render: false, canvas: false });
    views.resetOutput();
    views.render();
    syncWorkspaceNavigation(historyMode);
  }

  function setLayerState(layer) {
    if (layer !== "tables" && authoring.active) authoring.cancelColumnAuthoring();
    if (layer !== "tables") inspectorData.close();
    state.activeLayer = layer;
    syncWorkspaceToolbar(toolRail, layer);
    for (const button of document.querySelectorAll("[data-layer]")) {
      const active = button.dataset.layer === layer;
      button.classList.toggle("active", active);
      button.setAttribute("aria-pressed", active ? "true" : "false");
    }
    for (const panel of document.querySelectorAll("[data-layer-panel]")) panel.hidden = panel.dataset.layerPanel !== layer;
  }

  function activateLayer(layer) {
    setLayerState(layer);
    if (layer === "views") views.render();
    if (frame !== null) cancelAnimationFrame(frame);
    frame = layer === "tables" ? requestAnimationFrame(() => {
      frame = null;
      if (state.activeLayer === "tables") canvas.refreshGeometry();
    }) : null;
  }

  async function download(format) {
    closeDetailsMenus();
    const workspace = state.activeWorkspace;
    const design = state.design;
    if (!workspace || !design) {
      showToast("No schema workspace is loaded. Open a workspace first.");
      return;
    }
    try {
      const exported = await api.exportDesign(workspace.id, { expectedDesignRevision: design.revision, format });
      if (signal.aborted) return;
      downloadContent(exported.content, exported.fileName, exported.mediaType);
      showToast(format === "schemii_json"
        ? `Desired design revision ${exported.designRevision} downloaded.`
        : `PostgreSQL SQL for design revision ${exported.designRevision} downloaded.`);
    } catch (error) {
      errorToast(error);
    }
  }

  reviewMigrationButton.addEventListener("click", () => {
    byId("objects-dialog").close();
    void migrationReview.open();
  }, { signal });
  byId("migration-dialog").addEventListener("close", migrationReview.close, { signal });
  refreshCatalogButton.addEventListener("click", refreshCatalog, { signal });
  downloadCatalogButton.addEventListener("click", () => download("schemii_json"), { signal });
  exportDesignSqlButton.addEventListener("click", () => download("postgresql_sql"), { signal });
  for (const button of document.querySelectorAll("[data-layer]")) {
    button.addEventListener("click", () => setLayer(button.dataset.layer), { signal });
  }
  browseViewsTool.addEventListener("click", () => {
    viewsSearch.scrollIntoView({ behavior: "smooth", block: "center" });
    viewsSearch.focus({ preventScroll: true });
  }, { signal });
  signal.addEventListener("abort", () => {
    if (frame !== null) cancelAnimationFrame(frame);
  }, { once: true });

  function renderStatus() {
    renderCatalogState();
    updateHeader();
  }

  return {
    updateHeader, renderStatus, renderCatalogSurfaces, renderCatalogState, notifyWorkspaceTransition,
    selectTable, selectView, setLayerState, activateLayer,
  };
}
