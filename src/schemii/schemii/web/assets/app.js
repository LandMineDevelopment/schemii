import { createTableBrowser } from "./workspace-browser.js";
import { bindWorkingData } from "./working-data.js";
import { bindSnapshotWorkspaces } from "./snapshot-workspaces.js";
import { createConnectionManager } from "./workspace-connections.js";
import { createDesignImpactController } from "./workspace-impact.js";
import { createDesignAuthoring } from "./design-authoring.js";
import { mountAssistant } from "./ai-assistant.js";
import { createInspectorDataController } from "./inspector-data.js";
import { createDesignCommands } from "./design-commands.js";
import { createDesignReveal } from "./design-reveal.js";
import { bindDesignControls } from "./design-controls.js";
import { createTableEditor } from "./table-editor.js";
import { api } from "./api.js";
import { CatalogCanvas } from "./canvas.js";
import { designToCatalog } from "./design-projection.js";
import { createWorkspaceViews } from "./workspace-views.js";
import { createObjectBrowsers } from "./workspace-objects.js";
import { createChangeTransitionManager } from "#common/change-transition.js";
import { createTransientCueManager } from "/assets/common/transient-cue.js";
import { createWorkspacePicker } from "./workspace-picker.js";
import { DockPane, initializeUi } from "#common/ui.js";
import { takeLinkedSqlDraft, workspaceStorage } from "./workspace-navigation.js";
import { createRelationPreview } from "./relation-preview.js";
import { createRelationDataSource } from "./relation-data-source.js";
import { installProductNavigation } from "#common/product-navigation.js";
import {
  createWorkspaceState, createWorkspaceStateCommitter, selectedCatalogTable, selectedCatalogView,
} from "./workspace-state.js";
import { createMigrationReviewController } from "./migration-review.js";
import { bindDesignTransfer } from "./design-transfer.js";
import { adaptWorkspaceActions, bindWorkspaceIdentity, bindToolScrolling } from "./workspace-toolbar.js";
import { createDesignEditorControllers } from "./design-editors.js";
import { bindWorkspaceCamera } from "./canvas-controls.js";
import { bindLayoutControls } from "./layout-controls.js";
import { createWorkspaceLayout } from "./workspace-layout.js";
import { createWorkspaceSession } from "./workspace-session.js";
import { bindWorkspaceDisplay, stateCard } from "./workspace-display.js";
import { bindWorkspaceFeedback } from "./workspace-feedback.js";
import { mountWorkspaceConsole } from "./workspace-console.js";
import { byId, workspaceElements } from "./workspace-elements.js";

const page = new AbortController();
const { signal } = page;
const state = createWorkspaceState();
const linkedSqlDraft = takeLinkedSqlDraft();
const elements = workspaceElements();
const navigation = byId("product-navigation");
installProductNavigation(navigation, { activeProduct: "schemii" });
const ui = initializeUi();
const { openDialog, askConfirmation, showToast, errorToast } = bindWorkspaceFeedback({
  signal, requestCloseDialog: dialog => designEditors.requestCloseDialog(dialog),
});
const unbindScrolling = bindToolScrolling(elements.toolRail, byId("previous-tools"), byId("next-tools"));
const identity = bindWorkspaceIdentity(elements);
const unbindActions = adaptWorkspaceActions(document.querySelector(".top-actions"), byId("workspace-file-actions"));

// Late callbacks let the views issue commands without importing each other.
const loadActiveDesign = options => session.loadActiveDesign(options);
const openWorkspace = (...args) => session.openWorkspace(...args);
const refreshCatalog = () => session.refreshCatalog();
const setLayer = (...args) => session.setLayer(...args);
const selectView = (...args) => display.selectView(...args);
const syncWorkspaceNavigation = mode => session.syncNavigation(mode);
const updateHeader = () => display.updateHeader();
const updateDesignControls = () => designControls.update();
const isDesignWorkspace = (workspace = state.activeWorkspace) => Boolean(workspace);
const connectionById = id => state.connections.find(item => item.id === id) || null;
const selectedDesignTable = () => state.design?.content.tables.find(table => table.id === state.selectedTableId) || null;
const commitWorkspaceState = createWorkspaceStateCommitter({
  state,
  projectDesign: designToCatalog,
  notify(transition, metadata) {
    if (transition.changed.activeWorkspace) assistant.setWorkspace(state.activeWorkspace?.id ?? null);
    display.notifyWorkspaceTransition(transition, metadata);
  },
});

let inspectorReady = false;
const inspectorPane = new DockPane({
  container: elements.mainLayout,
  pane: elements.inspector,
  body: elements.inspectorBody,
  toggle: elements.inspectorToggle,
  dismiss: elements.inspectorClose,
  side: "right",
  expandedLabel: "Minimize table inspector",
  minimizedLabel: "Expand table inspector",
  getRestoreFocusTarget: () => document.querySelector(`.table-card[data-table-id="${CSS.escape(state.selectedTableId || "")}"]`) || elements.canvas,
  onToggleRequest: () => inspectorData.handleHeaderGesture("left"),
  onStateChange: paneState => {
    if (!inspectorReady) return;
    session.persistInspector(paneState);
    if (paneState === "dismissed") inspectorData.close();
  },
});
inspectorPane.setAvailable(false);

const workspaceLayout = createWorkspaceLayout({
  state, api, commitWorkspaceState, askConfirmation, showToast,
  getPositions: () => canvas.getPositions(),
  loadConnections: () => connections.loadConnections(),
  onChange: () => display.renderStatus(),
});
const { flush: flushLayoutBeforeTransition } = workspaceLayout;
const designEditors = createDesignEditorControllers({
  api, state, elements, isDesignWorkspace, showToast, openDialog, askConfirmation, selectedDesignTable,
  updateDesignControls, updateHeader, syncWorkspaceNavigation,
  replaceActiveDesign: (...args) => commands.replaceActiveDesign(...args),
  requestDesignObjectDeletion: (...args) => impact.requestDesignObjectDeletion(...args),
  conflictPanel: error => commands.conflictPanel(error),
  resetViewOutput: () => views.resetOutput(),
  renderTypesBrowser: () => browsers.showTypes(),
  renderFunctionsBrowser: () => browsers.showFunctions(),
});

const assistant = mountAssistant({
  initialWorkspace: state.activeWorkspace?.id ?? null,
  openWorkspaces: () => picker.openWorkspaces(),
  onDesignSaved: id => state.activeWorkspace?.id === id ? loadActiveDesign() : undefined,
});
const changeCues = createTransientCueManager({ root: document });
const changeTransitions = createChangeTransitionManager({ root: document });
const migrationReview = createMigrationReviewController({
  api,
  elements: {
    dialog: byId("migration-dialog"),
    rebuildHelp: byId("migration-rebuild-help"),
    body: byId("migration-review-body"),
    status: byId("migration-status"),
    refresh: byId("refresh-migration-button"),
    resolve: byId("resolve-migration-button"),
    apply: byId("apply-migration-button"),
  },
  getContext: () => ({
    workspace: state.activeWorkspace, design: state.design, connections: state.connections, catalogError: state.catalogError,
  }),
  reloadWorkspace: loadActiveDesign,
  confirm: askConfirmation,
  notify: showToast,
  notifyError: errorToast,
});

const sqlConsole = mountWorkspaceConsole({
  api, signal, getWorkspace: () => state.activeWorkspace, linkedSqlDraft, changeCues,
  askConfirmation, showToast, errorToast, refreshCatalog, connectionById,
});
const relationDataSource = createRelationDataSource({
  api,
  getWorkspace: () => state.activeWorkspace,
});
const relationPreview = createRelationPreview({ signal, elements, source: relationDataSource, openDialog });
const inspectionContext = () => ({ workspace: state.activeWorkspace, catalog: state.catalog, design: state.design });
const views = createWorkspaceViews({
  signal,
  api, elements, source: relationDataSource,
  getContext: inspectionContext,
  getView: () => selectedCatalogView(state.catalog, state.selectedViewId),
  isActive: () => state.activeLayer === "views",
  onSelect: selectView,
  onEdit: designEditors.openDesignViewEditor,
  onDelete: designEditors.confirmDeleteDesignView,
  onSummary: (id, value) => browsers.updateSummary(id, value),
  updateDesignControls,
});
const browsers = createObjectBrowsers({
  signal,
  api, elements, getContext: inspectionContext, designEditors, views, openDialog,
  onPreview: relationPreview.open,
  onTable: name => {
    setLayer("tables", { historyMode: null });
    canvas.focusTable(name);
  },
  onView: view => {
    setLayer("views", { historyMode: null });
    selectView(view);
  },
  canReview: () => migrationReview.available() && !state.catalogLoading
    && !state.designSubmitting && !state.historySubmitting && !tableEditor.hasDraft,
  notify: showToast,
});
const inspectorData = createInspectorDataController({
  signal,
  api,
  elements,
  inspectorPane,
  getContext: () => ({
    workspace: state.activeWorkspace,
    table: selectedCatalogTable(state.catalog, state.selectedTableId),
    catalogSource: state.catalog?.source,
  }),
  relationDataSource,
  openRelationPreview: relationPreview.open,
  notify: showToast,
  notifyError: errorToast,
});

const canvas = new CatalogCanvas({
  canvas: elements.canvas,
  stage: elements.canvasStage,
  layer: elements.tablesLayer,
  lines: elements.relationshipLines,
  zoomOutput: elements.zoomOutput,
  getViewportInsets: () => {
    const paneVisible = inspectorPane.containerState() === "expanded";
    const mobile = window.matchMedia("(max-width: 680px)").matches;
    return {
      right: paneVisible && !mobile ? elements.inspector.offsetWidth : 0,
      bottom: paneVisible && mobile ? elements.inspector.offsetHeight : 0,
    };
  },
  onSelect: (...args) => display.selectTable(...args),
  onRelationshipColumnSelect: (table, column) => authoring.handleRelationshipColumnSelection(table, column),
  onKeyColumnSelect: (table, column) => authoring.handleKeyColumnSelection(table, column),
  onIndexColumnSelect: (table, column) => authoring.handleIndexColumnSelection(table, column),
  onPositionsChanged: workspaceLayout.changed,
  onRelationshipVisibilityChanged: (shown, available) => {
    elements.relationshipOutput.hidden = shown === available;
    elements.relationshipOutput.textContent = shown === available
      ? ""
      : `${shown.toLocaleString()} of ${available.toLocaleString()} relationships shown`;
  },
});
const camera = bindWorkspaceCamera({
  elements, state, canvas, workspaceStorage, restoring: () => session.restoring(), showToast,
});
const layoutControls = bindLayoutControls({
  elements, state, canvas, layout: workspaceLayout, loadActiveDesign, showToast,
});

const changes = createDesignReveal({
  state, canvas, views, browsers, changeCues, changeTransitions,
  commitWorkspaceState, setLayerState: layer => display.setLayerState(layer), setLayer, syncWorkspaceNavigation,
  renderPreview() {
    authoring.cancelColumnAuthoring();
    display.renderCatalogSurfaces();
    display.renderCatalogState();
  },
});
const commands = createDesignCommands({
  state, api, workspaceLayout, changes, commitWorkspaceState,
  beginWorkspaceMutation: () => session.beginMutation(),
  hasTableDraft: () => tableEditor.hasDraft,
  syncTableRevision: () => tableEditor.syncRevision(),
  cancelAuthoring: () => authoring.cancelColumnAuthoring(),
  setLayer, loadActiveDesign, askConfirmation, showToast, errorToast, updateHeader,
});
const tableEditor = createTableEditor({
  signal,
  elements,
  getContext: () => ({
    activeWorkspace: state.activeWorkspace,
    catalog: state.catalog,
    design: state.design,
    designSubmitting: state.designSubmitting || state.historySubmitting,
    catalogLoading: state.catalogLoading,
    layoutConflict: workspaceLayout.status.layoutConflict,
    editable: isDesignWorkspace(),
  }),
  setSubmitting: value => { state.designSubmitting = value; },
  onDraftChange: updateHeader,
  onSettled: updateHeader,
  saveTable: commands.saveTable,
  onSaved: (table, design) => {
    canvas.select(table.id, { focus: true, notify: true });
    showToast(`Updated ${table.name} in design revision ${design.revision}.`);
  },
  conflictPanel: commands.conflictPanel,
  requestDesignObjectDeletion: (...args) => impact.requestDesignObjectDeletion(...args),
  changeTransitions,
  notify: showToast,
  showExpressionHelp: () => openDialog(elements.generatedExpressionHelpDialog),
  analyzeColumnType: (...args) => api.analyzeColumnType(...args),
});

const tableBrowser = createTableBrowser({
  root: byId("table-browser"),
  panel: byId("tables-workspace"),
  toggle: byId("toggle-table-browser"),
  summary: byId("diagram-summary"),
  onLocate(id) {
    if (state.catalogLoading) return;
    canvas.select(id, { notify: true });
    if (state.selectedTableId !== id) return;
    canvas.locateTable(id);
    camera.schedule();
  },
});

const working = bindWorkingData({ openDialog, askConfirmation });
const snapshots = bindSnapshotWorkspaces({
  openDialog, askConfirmation, workingAssistant: assistant.working,
  onInventory: inventory => picker.renderDiagrams(inventory),
});
const picker = createWorkspacePicker({
  api, signal, state, openDialog, askConfirmation, showToast, errorToast, snapshots, working,
  openWorkspace, flushLayoutBeforeTransition, navigationIssue: () => session.navigationIssue(),
  clearActiveWorkspace: () => session.clearActiveWorkspace(),
  openConnections: () => connections.openConnections(), loadConnections: () => connections.loadConnections(),
  onRename: activeWorkspace => commitWorkspaceState({ activeWorkspace }, { render: false, canvas: false }),
});
const connections = createConnectionManager({
  api, state, elements, connectionById, stateCard, openDialog, askConfirmation, showToast, errorToast,
  flushLayoutBeforeTransition, invalidateActiveCatalog: () => session.invalidateActiveCatalog(),
  loadActiveDesign, openWorkspace, deleteWorkspaceRecord: picker.deleteWorkspaceRecord,
  working, openWorkspaces: picker.openWorkspaces, renderWorkspaceConnectionOptions: picker.renderWorkspaceConnectionOptions,
  renderSqlTarget: sqlConsole.renderSqlTarget,
});
const impact = createDesignImpactController({
  api, state, elements, tableEditor, openDialog, askConfirmation,
  canvas, setLayer, selectView, designEditors, editConstraint: node => authoring.editConstraint(node),
  loadActiveDesign, replaceActiveDesign: commands.replaceActiveDesign, conflictPanel: commands.conflictPanel,
  updateDesignControls, updateHeader, showToast, errorToast,
});
const authoring = createDesignAuthoring({
  state, elements, canvas, tableEditor, isDesignWorkspace, selectedDesignTable, openDialog,
  showToast, conflictPanel: commands.conflictPanel, replaceActiveDesign: commands.replaceActiveDesign,
  requestDesignObjectDeletion: impact.requestDesignObjectDeletion, updateDesignControls, updateHeader,
});
const designControls = bindDesignControls({
  state, elements, commands, tableEditor, workspaceLayout, authoring, views, impact,
  inspectorPane, canvas, camera, isDesignWorkspace, selectedDesignTable, openDialog,
  updateHeader, showToast, fileDialogOpen: () => snapshots.isOpen || working.isOpen,
});
const designTransfer = bindDesignTransfer({
  api, state, signal, openDialog, showToast, openWorkspace, migrationReview,
  remember: picker.remember, loadConnections: connections.loadConnections,
  navigationIssue: () => session.navigationIssue()
    || ((designEditors.hasDraft || authoring.active) && "Finish editing the design before copying it.")
    || (workspaceLayout.hasDraft() && "Save or resolve the current layout before copying the design."),
});
const display = bindWorkspaceDisplay({
  api, elements, signal, state, commitWorkspaceState, canvas, camera, inspectorPane, inspectorData, tableEditor,
  tableBrowser, views, browsers, relationPreview, identity, workspaceLayout, layoutControls, migrationReview,
  authoring, designEditors, designControls, designTransfer, renderSqlTarget: sqlConsole.renderSqlTarget,
  openConnections: connections.openConnections, openWorkspaces: picker.openWorkspaces,
  showToast, errorToast, syncWorkspaceNavigation, setLayer, refreshCatalog,
  bootstrap: () => session.bootstrap(), isMutating: () => session.isMutating(),
});
function clearInspection() {
  changes.clear();
  views.clear();
  browsers.clear();
  relationPreview.close();
  authoring.cancelColumnAuthoring();
}
const session = createWorkspaceSession({
  signal, api, state, commitWorkspaceState, layout: workspaceLayout, camera, canvas, inspectorPane,
  display, picker, connections, designEditors, tableEditor, sqlConsole, working, snapshots,
  clearInspection, askConfirmation, confirmOpen: () => byId("confirm-dialog").open, showToast, errorToast,
});
inspectorReady = true;

navigation.addEventListener("click", event => {
  if (!designEditors.hasDraft || event.defaultPrevented || event.button !== 0
      || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
  const control = event.target.closest("a, button");
  if (!control || (control.tagName === "A" && (control.target === "_blank" || control.hasAttribute("download")))) return;
  event.preventDefault();
  event.stopImmediatePropagation();
  const href = control.tagName === "A" ? control.href : null;
  void designEditors.requestDiscardDrafts().then(discard => {
    if (!discard || signal.aborted) return;
    if (href) window.location.assign(href);
    else control.click();
  });
}, { capture: true, signal });

window.addEventListener("pagehide", event => {
  if (event.persisted) return;
  page.abort();
  clearInspection();
  migrationReview.close();
  inspectorPane.destroy();
  assistant.destroy();
  tableBrowser.destroy();
  unbindActions();
  identity.destroy();
  layoutControls.destroy();
  camera.destroy();
  unbindScrolling();
  connections.destroy();
  designControls.destroy();
  designEditors.destroy();
  impact.destroy();
  authoring.destroy();
  ui.destroy();
}, { signal });

display.renderCatalogSurfaces();
void session.bootstrap();
