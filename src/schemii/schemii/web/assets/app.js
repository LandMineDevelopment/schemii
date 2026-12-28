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
import { ApiError } from "#common/http.js";
import { CatalogCanvas } from "./canvas.js";
import { designToCatalog } from "./design-projection.js";
import { renderCatalogStats } from "./catalog.js";
import { renderInspector } from "./catalog-inspector.js";
import { createWorkspaceViews } from "./workspace-views.js";
import { createObjectBrowsers } from "./workspace-objects.js";
import { element, errorPanel, replace } from "#common/dom.js";
import {
  applyColumnDisplayOrders,
  removeColumnDisplayOrder,
  replaceColumnDisplayOrder,
} from "/assets/common/column-display-order.js";
import { createChangeTransitionManager } from "#common/change-transition.js";
import { createTransientCueManager } from "/assets/common/transient-cue.js";
import { createWorkspacePicker } from "./workspace-picker.js";
import { assertUnavailableControls, bindUnavailableControls } from "./unavailable.js";
import { closeDetailsMenus, createDialogFocusController, createStatePanel, DockPane, downloadContent, initializeUi } from "./ui.js";
import {
  takeLinkedSqlDraft,
  createWorkspaceNavigationHistory,
  createWorkspaceNavigationController,
  readWorkspaceNavigation,
  readWorkspacePreferences,
  updateWorkspacePreferences,
  workspaceNavigationHref,
} from "./workspace-navigation.js";
import { createRelationPreview } from "./relation-preview.js";
import { createRelationDataSource } from "./relation-data-source.js";
import { installProductNavigation } from "#common/product-navigation.js";
import {
  catalogTableId,
  catalogViewId,
  createWorkspaceStateCommitter,
  navigatedCatalogTable,
  navigatedCatalogView,
  selectedCatalogTable,
  selectedCatalogView,
} from "./workspace-state.js";
import {
  createLatestRequestController,
  createWorkspaceOperationController,
} from "./request-coordinator.js";
import { createMigrationReviewController } from "./migration-review.js";
import { createSqlConsole } from "./sql-console.js";
import { adaptWorkspaceActions, bindWorkspaceIdentity, bindToolScrolling, syncWorkspaceToolbar } from "./workspace-toolbar.js";
import { createDesignEditorControllers } from "./design-editors.js";
import { bindWorkspaceCamera } from "./canvas-controls.js";
import { bindLayoutControls } from "./layout-controls.js";
import { createWorkspaceLayout } from "./workspace-layout.js";

const byId = id => document.getElementById(id);
const dialogFocus = createDialogFocusController(document);
const linkedSqlDraft = takeLinkedSqlDraft();

const elements = {
  runtimeDot: byId("runtime-dot"),
  runtimeStatus: byId("runtime-status"),
  workspaceTitle: byId("workspace-title"),
  newWorkspaceButton: byId("new-workspace-button"),
  connectionsButton: byId("connections-button"),
  workspacesButton: byId("workspaces-button"),
  refreshCatalogButton: byId("refresh-catalog-button"),
  saveLayoutButton: byId("save-layout-button"),
  downloadCatalogButton: byId("download-catalog-button"),
  downloadCatalogLabel: byId("download-catalog-label"),
  exportDesignSqlButton: byId("export-design-sql-button"),
  mainLayout: byId("main-layout"),
  toolRail: byId("tool-rail"),
  canvas: byId("canvas"),
  canvasStage: byId("canvas-stage"),
  tablesLayer: byId("tables-layer"),
  relationshipLines: byId("relationship-lines"),
  catalogState: byId("catalog-state"),
  conflictBanner: byId("conflict-banner"),
  conflictMessage: byId("conflict-message"),
  applyConnectionLayoutButton: byId("apply-connection-layout-button"),
  reloadConflictButton: byId("reload-conflict-button"),
  zoomOutput: byId("zoom-output"),
  relationshipOutput: byId("relationship-output"),
  relationshipAuthoringBanner: byId("relationship-authoring-banner"),
  relationshipAuthoringStep: byId("relationship-authoring-step"),
  relationshipAuthoringInstruction: byId("relationship-authoring-instruction"),
  cancelRelationshipAuthoring: byId("cancel-relationship-authoring"),
  reviewKeyAuthoring: byId("review-key-authoring"),
  fitButton: byId("fit-button"),
  createTableButton: byId("create-table-button"),
  createRelationshipButton: byId("create-relationship-button"),
  createKeyButton: byId("create-key-button"),
  createIndexButton: byId("create-index-button"),
  zoomInButton: byId("zoom-in-button"),
  zoomOutButton: byId("zoom-out-button"),
  inspector: byId("inspector"),
  inspectorBody: byId("table-inspector-body"),
  inspectorToggle: byId("table-inspector-toggle"),
  inspectorClose: byId("table-inspector-close"),
  inspectorDataToolsButton: byId("table-data-tools-button"),
  inspectorStructurePanel: byId("inspector-structure-panel"),
  inspectorDataWorkspace: byId("inspector-data-workspace"),
  inspectorRowsHeader: byId("inspector-rows-header"),
  inspectorDataActions: byId("inspector-data-actions"),
  showInspectorRows: byId("show-inspector-rows"),
  showInspectorConsole: byId("show-inspector-console"),
  inspectorRowsContent: byId("inspector-rows-content"),
  inspectorConsoleContent: byId("inspector-console-content"),
  maximizeInspectorData: byId("maximize-inspector-data"),
  minimizeInspectorData: byId("minimize-inspector-data"),
  inspectorRowsTitle: byId("inspector-rows-title"),
  inspectorRowsBody: byId("inspector-rows-body"),
  inspectorRowsStatus: byId("inspector-rows-status"),
  refreshInspectorRows: byId("refresh-inspector-rows"),
  openFullRowPreview: byId("open-full-row-preview"),
  inspectorSqlDraft: byId("inspector-sql-draft"),
  clearInspectorSql: byId("clear-inspector-sql"),
  runInspectorSql: byId("run-inspector-sql"),
  cancelInspectorSql: byId("cancel-inspector-sql"),
  inspectorSqlStatus: byId("inspector-sql-status"),
  inspectorSqlResults: byId("inspector-sql-results"),
  inspectorTitle: byId("table-inspector-title"),
  inspectorEyebrow: byId("table-inspector-eyebrow"),
  inspectorEmptyCopy: byId("inspector-empty-copy"),
  inspectorEmpty: byId("inspector-empty"),
  inspectorContent: byId("inspector-content"),
  inspectorTableForm: byId("inspector-table-form"),
  inspectorTableName: byId("inspector-table-name"),
  inspectorDesignColumns: byId("inspector-design-columns"),
  inspectorColumnCount: byId("inspector-column-count"),
  addInspectorColumnButton: byId("add-inspector-column-button"),
  discardInspectorTableButton: byId("discard-inspector-table-button"),
  saveInspectorTableButton: byId("save-inspector-table-button"),
  inspectorTableStatus: byId("inspector-table-status"),
  deleteTableButton: byId("delete-table-button"),
  catalogStats: byId("catalog-stats"),
  viewsList: byId("views-list"),
  viewsSearch: byId("views-search"),
  viewDetail: byId("view-detail"),
  browseViewsTool: byId("browse-views-tool"),
  createViewTool: byId("create-view-tool"),
  viewsSourceLabel: byId("views-source-label"),
  sqlDraft: byId("sql-draft"),
  newSqlDraftButton: byId("new-sql-draft-button"),
  copySqlButton: byId("copy-sql-button"),
  runSqlButton: byId("run-sql-button"),
  runAllSqlButton: byId("run-all-sql-button"),
  cancelSqlButton: byId("cancel-sql-button"),
  newQueryTool: byId("new-query-tool"),
  savedQueriesTool: byId("saved-queries-tool"),
  saveQueryTool: byId("save-query-tool"),
  writeModeTool: byId("write-mode-tool"),
  sqlEditorStatus: byId("sql-editor-status"),
  sqlEditorSummary: byId("sql-editor-summary"),
  sqlResults: byId("sql-results"),
  sqlResultsSummary: byId("sql-results-summary"),
  sqlPanes: byId("sql-panes"),
  showSqlEditor: byId("show-sql-editor"),
  showSqlResults: byId("show-sql-results"),
  sqlWorkspace: byId("sql-workspace"),
  sqlTransactionBar: byId("sql-transaction-bar"),
  sqlTransactionStatus: byId("sql-transaction-status"),
  commitSqlButton: byId("commit-sql-button"),
  rollbackSqlButton: byId("rollback-sql-button"),
  sqlQueryTabs: byId("sql-query-tabs"),
  sqlResultTabs: byId("sql-result-tabs"),
  sqlQueryDrawer: byId("sql-query-drawer"),
  closeSqlQueryDrawer: byId("close-sql-query-drawer"),
  sqlSavedQueries: byId("sql-saved-queries"),
  sqlQueryHistory: byId("sql-query-history"),
  sqlHistoryCount: byId("sql-history-count"),
  sqlSaveDialog: byId("sql-save-dialog"),
  sqlSaveForm: byId("sql-save-form"),
  sqlSaveName: byId("sql-save-name"),
  sqlTarget: byId("sql-target"),
  sqlTargetConnection: byId("sql-target-connection"),
  sqlTargetDatabase: byId("sql-target-database"),
  sqlTargetNamespace: byId("sql-target-namespace"),
  connectionsDialog: byId("connections-dialog"),
  connectionsCount: byId("connections-count"),
  connectionsList: byId("connections-list"),
  connectionsStatus: byId("connections-status"),
  reloadConnectionsButton: byId("reload-connections-button"),
  addConnectionButton: byId("add-connection-button"),
  connectionEditorDialog: byId("connection-editor-dialog"),
  connectionForm: byId("connection-form"),
  connectionEditorTitle: byId("connection-editor-title"),
  connectionEditorCopy: byId("connection-editor-copy"),
  connectionName: byId("connection-name"),
  connectionHost: byId("connection-host"),
  connectionPort: byId("connection-port"),
  connectionDatabase: byId("connection-database"),
  connectionUsername: byId("connection-username"),
  connectionPassword: byId("connection-password"),
  connectionSslMode: byId("connection-ssl-mode"),
  connectionTimeout: byId("connection-timeout"),
  removeCredentialRow: byId("remove-credential-row"),
  removeCredential: byId("remove-credential"),
  connectionFormStatus: byId("connection-form-status"),
  saveConnectionButton: byId("save-connection-button"),
  reloadEditorConnection: byId("reload-editor-connection"),
  connectionImpactDialog: byId("connection-impact-dialog"),
  connectionImpactTitle: byId("connection-impact-title"),
  connectionImpactCopy: byId("connection-impact-copy"),
  connectionImpactStatus: byId("connection-impact-status"),
  connectionImpactList: byId("connection-impact-list"),
  refreshConnectionImpact: byId("refresh-connection-impact"),
  deleteReviewedConnection: byId("delete-reviewed-connection"),
  designTableDialog: byId("design-table-dialog"),
  designTableForm: byId("design-table-form"),
  designTableTitle: byId("design-table-title"),
  designTableCopy: byId("design-table-copy"),
  designTableName: byId("design-table-name"),
  designColumns: byId("design-columns"),
  addDesignColumnButton: byId("add-design-column-button"),
  designTableStatus: byId("design-table-status"),
  saveDesignTableButton: byId("save-design-table-button"),
  designViewDialog: byId("design-view-dialog"),
  designViewForm: byId("design-view-form"),
  designViewTitle: byId("design-view-title"),
  designViewCopy: byId("design-view-copy"),
  designViewName: byId("design-view-name"),
  designViewKind: byId("design-view-kind"),
  designViewPopulationRow: byId("design-view-population-row"),
  designViewPopulate: byId("design-view-populate"),
  designViewDefinition: byId("design-view-definition"),
  designViewPreview: byId("design-view-preview"),
  designViewStatus: byId("design-view-status"),
  saveDesignViewButton: byId("save-design-view-button"),
  generatedExpressionHelpDialog: byId("generated-expression-help-dialog"),
  designKeyDialog: byId("design-key-dialog"),
  designKeyForm: byId("design-key-form"),
  designKeyTitle: byId("design-key-title"),
  designKeyTable: byId("design-key-table"),
  designKeyKind: byId("design-key-kind"),
  designKeyName: byId("design-key-name"),
  designKeyColumns: byId("design-key-columns"),
  designKeyStatus: byId("design-key-status"),
  saveDesignKeyButton: byId("save-design-key-button"),
  designCheckDialog: byId("design-check-dialog"),
  designCheckForm: byId("design-check-form"),
  designCheckTitle: byId("design-check-title"),
  designCheckTable: byId("design-check-table"),
  designCheckName: byId("design-check-name"),
  designCheckExpression: byId("design-check-expression"),
  designCheckDependencies: byId("design-check-dependencies"),
  designCheckStatus: byId("design-check-status"),
  saveDesignCheckButton: byId("save-design-check-button"),
  designIndexDialog: byId("design-index-dialog"),
  designIndexForm: byId("design-index-form"),
  designIndexTitle: byId("design-index-title"),
  designIndexTable: byId("design-index-table"),
  designIndexName: byId("design-index-name"),
  designIndexMethod: byId("design-index-method"),
  designIndexUnique: byId("design-index-unique"),
  designIndexColumns: byId("design-index-columns"),
  designIndexExpression: byId("design-index-expression"),
  designIndexExpressionDependencies: byId("design-index-expression-dependencies"),
  designIndexPredicate: byId("design-index-predicate"),
  designIndexPredicateDependencies: byId("design-index-predicate-dependencies"),
  designIndexStatus: byId("design-index-status"),
  saveDesignIndexButton: byId("save-design-index-button"),
  designRelationshipDialog: byId("design-relationship-dialog"),
  designRelationshipForm: byId("design-relationship-form"),
  designRelationshipTitle: byId("design-relationship-title"),
  designRelationshipCopy: byId("design-relationship-copy"),
  designRelationshipName: byId("design-relationship-name"),
  designRelationshipSource: byId("design-relationship-source"),
  designRelationshipTarget: byId("design-relationship-target"),
  designRelationshipKey: byId("design-relationship-key"),
  designRelationshipMappings: byId("design-relationship-mappings"),
  reselectDesignRelationship: byId("reselect-design-relationship"),
  designRelationshipTypeAlignment: byId("design-relationship-type-alignment"),
  designRelationshipOnUpdate: byId("design-relationship-on-update"),
  designRelationshipOnDelete: byId("design-relationship-on-delete"),
  designRelationshipDeferrable: byId("design-relationship-deferrable"),
  designRelationshipDeferred: byId("design-relationship-deferred"),
  designRelationshipStatus: byId("design-relationship-status"),
  saveDesignRelationshipButton: byId("save-design-relationship-button"),
  functionsButton: byId("functions-button"),
  functionsDialog: byId("functions-dialog"),
  functionsSource: byId("functions-source"),
  functionsCopy: byId("functions-copy"),
  functionsSearch: byId("functions-search"),
  functionsCount: byId("functions-count"),
  functionsList: byId("functions-list"),
  createFunctionButton: byId("create-function-button"),
  designRoutineDialog: byId("design-routine-dialog"),
  designRoutineForm: byId("design-routine-form"),
  designRoutineTitle: byId("design-routine-title"),
  designRoutineDefinition: byId("design-routine-definition"),
  designRoutinePreview: byId("design-routine-preview"),
  designRoutineStatus: byId("design-routine-status"),
  saveDesignRoutineButton: byId("save-design-routine-button"),
  typesButton: byId("types-button"),
  typesDialog: byId("types-dialog"),
  typesSearch: byId("types-search"),
  typesCount: byId("types-count"),
  typesList: byId("types-list"),
  createTypeButton: byId("create-type-button"),
  designTypeDialog: byId("design-type-dialog"),
  designTypeForm: byId("design-type-form"),
  designTypeTitle: byId("design-type-title"),
  designTypeDefinition: byId("design-type-definition"),
  designTypePreview: byId("design-type-preview"),
  designTypeStatus: byId("design-type-status"),
  saveDesignTypeButton: byId("save-design-type-button"),
  designTriggerDialog: byId("design-trigger-dialog"),
  designTriggerForm: byId("design-trigger-form"),
  designTriggerTitle: byId("design-trigger-title"),
  designTriggerDefinition: byId("design-trigger-definition"),
  designTriggerPreview: byId("design-trigger-preview"),
  designTriggerStatus: byId("design-trigger-status"),
  saveDesignTriggerButton: byId("save-design-trigger-button"),
  deleteDesignTriggerButton: byId("delete-design-trigger-button"),
  objectsButton: byId("objects-button"),
  objectsDialog: byId("objects-dialog"),
  objectsSource: byId("objects-source"),
  objectsCopy: byId("objects-copy"),
  objectsSearch: byId("objects-search"),
  objectsCount: byId("objects-count"),
  objectsList: byId("objects-list"),
  relationPreviewDialog: byId("relation-preview-dialog"),
  relationPreviewTitle: byId("relation-preview-title"),
  relationPreviewCopy: byId("relation-preview-copy"),
  relationPreviewBody: byId("relation-preview-body"),
  relationPreviewStatus: byId("relation-preview-status"),
  createTriggerButton: byId("create-trigger-button"),
  reviewMigrationButton: byId("review-migration-button"),
  migrationDialog: byId("migration-dialog"),
  migrationRebuildHelp: byId("migration-rebuild-help"),
  migrationReviewBody: byId("migration-review-body"),
  migrationStatus: byId("migration-status"),
  refreshMigrationButton: byId("refresh-migration-button"),
  resolveMigrationButton: byId("resolve-migration-button"),
  applyMigrationButton: byId("apply-migration-button"),
  undoDesignButton: byId("undo-design-button"),
  redoDesignButton: byId("redo-design-button"),
  resetDesignButton: byId("reset-design-button"),
  unavailableDialog: byId("unavailable-dialog"),
  unavailableTitle: byId("unavailable-title"),
  unavailableDescription: byId("unavailable-description"),
  unavailableId: byId("unavailable-id"),
  confirmDialog: byId("confirm-dialog"),
  confirmTitle: byId("confirm-title"),
  confirmMessage: byId("confirm-message"),
  confirmAction: byId("confirm-action"),
  dependencyImpactDialog: byId("dependency-impact-dialog"),
  dependencyImpactTitle: byId("dependency-impact-title"),
  dependencyImpactCopy: byId("dependency-impact-copy"),
  dependencyImpactStatus: byId("dependency-impact-status"),
  dependencyImpactTree: byId("dependency-impact-tree"),
  toast: byId("toast"),
};


installProductNavigation(document.getElementById("product-navigation"), { activeProduct: "schemii" });
initializeUi();
const unbindScrolling = bindToolScrolling(elements.toolRail, byId("previous-tools"), byId("next-tools"));
const identity = bindWorkspaceIdentity(elements);
const unbindActions = adaptWorkspaceActions(document.querySelector(".top-actions"), byId("workspace-file-actions"));

let inspectorPreferenceReady = false;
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
    persistInspectorState(paneState);
    if (inspectorPreferenceReady && paneState === "dismissed") inspectorData.close();
  },
});
inspectorPane.setAvailable(false);

const state = {
  startupComplete: false,
  session: null,
  readiness: null,
  runtimeError: null,
  connections: [],
  workspaces: [],
  workspacesLoaded: false,
  activeWorkspace: null,
  design: null,
  designLayout: null,
  designHistory: null,
  designSubmitting: false,
  historySubmitting: false,
  catalog: null,
  databaseCatalog: null,
  columnOrderModes: new Map(),
  catalogLoading: false,
  catalogError: null,
  selectedTableId: null,
  selectedViewId: null,
  activeLayer: "tables",
  confirmCallback: null,
  confirmCancelCallback: null,
  confirmBusy: false,
  toastTimer: null,
  layerNavigationGeneration: 0,
  restoringNavigation: false,
};

const navigationHistory = createWorkspaceNavigationHistory(window.history);
const workspaceNavigation = createWorkspaceNavigationController();
const commitWorkspaceState = createWorkspaceStateCommitter({
  state,
  projectDesign: designToCatalog,
  notify: notifyWorkspaceTransition,
});

const workspaceLayout = createWorkspaceLayout({
  state, api, commitWorkspaceState, askConfirmation, showToast,
  getPositions: () => canvas.getPositions(),
  loadConnections: () => loadConnections(),
  onChange() {
    renderCatalogState();
    updateHeader();
  },
});
const { flush: flushLayoutBeforeTransition } = workspaceLayout;
const updateDesignControls = () => designControls.update();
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
const { openDesignViewEditor, confirmDeleteDesignView, openDesignTriggerEditor, confirmDeleteDesignTrigger } = designEditors;

syncWorkspaceToolbar(elements.toolRail, state.activeLayer);
inspectorPreferenceReady = true;

const workspaceOperations = createWorkspaceOperationController();
const assistant = mountAssistant({
  onDesignSaved: id => state.activeWorkspace?.id === id ? loadActiveDesign() : undefined,
});
const runtimeRequests = createLatestRequestController();
const changeCues = createTransientCueManager({ root: document });
const changeTransitions = createChangeTransitionManager({ root: document });
const migrationReview = createMigrationReviewController({
  api,
  elements: {
    dialog: elements.migrationDialog,
    rebuildHelp: elements.migrationRebuildHelp,
    body: elements.migrationReviewBody,
    status: elements.migrationStatus,
    refresh: elements.refreshMigrationButton,
    resolve: elements.resolveMigrationButton,
    apply: elements.applyMigrationButton,
  },
  getContext: () => ({ workspace: state.activeWorkspace, design: state.design, connections: state.connections }),
  reloadWorkspace: loadActiveDesign,
  confirm: askConfirmation,
  notify: showToast,
  notifyError: errorToast,
});
const relationDataSource = createRelationDataSource({
  api,
  getWorkspace: () => state.activeWorkspace,
});
const sqlConsole = createSqlConsole({
  api,
  draft: elements.sqlDraft,
  runButton: elements.runSqlButton,
  runAllButton: elements.runAllSqlButton,
  cancelButton: elements.cancelSqlButton,
  writeModeToggleButton: elements.writeModeTool,
  editorStatus: elements.sqlEditorStatus,
  results: elements.sqlResults,
  resultsSummary: elements.sqlResultsSummary,
  editorSummary: elements.sqlEditorSummary,
  modeRoot: elements.sqlWorkspace,
  transactionBar: elements.sqlTransactionBar,
  transactionStatus: elements.sqlTransactionStatus,
  commitButton: elements.commitSqlButton,
  rollbackButton: elements.rollbackSqlButton,
  confirm: askConfirmation,
  getWorkspace: () => state.activeWorkspace,
  showToast,
  onError: errorToast,
  onCommit: refreshCatalog,
  onRunStart: () => setSqlPane("results"),
  onPaneRequest: setSqlPane,
  queryTabs: elements.sqlQueryTabs,
  resultTabs: elements.sqlResultTabs,
  queryDrawer: elements.sqlQueryDrawer,
  queryDrawerToggle: elements.savedQueriesTool,
  queryDrawerClose: elements.closeSqlQueryDrawer,
  savedQueries: elements.sqlSavedQueries,
  queryHistory: elements.sqlQueryHistory,
  historyCount: elements.sqlHistoryCount,
  saveQueryButton: elements.saveQueryTool,
  saveDialog: elements.sqlSaveDialog,
  saveForm: elements.sqlSaveForm,
  saveName: elements.sqlSaveName,
  initialDraft: linkedSqlDraft,
  getRequestedWorkspaceId: () => readWorkspaceNavigation(window.location.href).workspaceId,
});
// Console setup adds activity, notices and preferences beside the results.
const compactSqlPanes = window.matchMedia("(max-height: 680px)");
compactSqlPanes.addEventListener("change", () => {
  // A resize must not hide the focused editor or reset its native selection.
  const editing = elements.sqlDraft.closest(".sql-editor-panel").contains(document.activeElement);
  const pane = compactSqlPanes.matches && editing ? "editor" : elements.sqlPanes.dataset.activePane;
  setSqlPane(pane, { focusEditor: false });
});
setSqlPane(elements.sqlPanes.dataset.activePane, { focusEditor: false });
const relationPreview = createRelationPreview({ elements, source: relationDataSource, openDialog });
const inspectionContext = () => ({ workspace: state.activeWorkspace, catalog: state.catalog, design: state.design });
const views = createWorkspaceViews({
  api, elements, source: relationDataSource,
  getContext: inspectionContext,
  getView: currentCatalogView,
  isActive: () => state.activeLayer === "views",
  onSelect: selectView,
  onEdit: openDesignViewEditor,
  onDelete: confirmDeleteDesignView,
  onSummary: (id, value) => browsers.updateSummary(id, value),
  updateDesignControls,
});
const browsers = createObjectBrowsers({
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
  api,
  elements,
  inspectorPane,
  getContext: () => ({
    workspace: state.activeWorkspace,
    table: currentCatalogTable(),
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
  onSelect: selectTable,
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
  elements, state, canvas, workspaceStorage, restoring: isRestoringWorkspaceNavigation, showToast,
});
const layoutControls = bindLayoutControls({
  elements, state, canvas, layout: workspaceLayout, loadActiveDesign, showToast,
});

function notifyWorkspaceTransition(transition, metadata = {}) {
  if (transition.changed.activeWorkspace) assistant.setWorkspace(state.activeWorkspace?.id ?? null);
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

function beginWorkspaceMutation() {
  const operation = workspaceOperations.beginMutation();
  if (operation.interruptedRead) {
    state.catalogLoading = false;
    canvas.setInteractive(true);
    renderCatalogState();
    updateHeader();
  }
  return operation;
}

function openDialog(dialog) {
  dialogFocus.open(dialog);
}

function showToast(message, { error = false } = {}) {
  window.clearTimeout(state.toastTimer);
  elements.toast.textContent = message;
  elements.toast.classList.toggle("error", error);
  elements.toast.hidden = false;
  state.toastTimer = window.setTimeout(() => {
    elements.toast.hidden = true;
  }, 4500);
}

function errorToast(error) {
  const suffix = error instanceof ApiError && error.requestId ? ` Request ID: ${error.requestId}` : "";
  showToast(`${error instanceof Error ? error.message : "The request failed"}.${suffix}`, { error: true });
}

function connectionById(id) {
  return state.connections.find(connection => connection.id === id) || null;
}

function isDesignWorkspace(workspace = state.activeWorkspace) {
  return Boolean(workspace);
}

function currentCatalogTable() {
  return selectedCatalogTable(state.catalog, state.selectedTableId);
}

function currentCatalogView() {
  return selectedCatalogView(state.catalog, state.selectedViewId);
}

function selectedDesignTable() {
  if (!isDesignWorkspace() || !state.design || !state.selectedTableId) return null;
  return state.design.content.tables.find(table => table.id === state.selectedTableId) || null;
}

function workspaceStorage() {
  try {
    return window.localStorage;
  } catch {
    return null;
  }
}

function currentWorkspaceNavigation() {
  const table = state.activeLayer === "tables" ? currentCatalogTable() : null;
  const view = state.activeLayer === "views" ? currentCatalogView() : null;
  return {
    workspaceId: state.activeWorkspace?.id || null,
    layer: state.activeLayer,
    tableId: state.activeLayer === "tables" ? table?.designId || null : null,
    table: state.activeLayer === "tables" ? table?.name || null : null,
    viewId: state.activeLayer === "views" ? view?.designId || null : null,
    view: state.activeLayer === "views" ? view?.name || null : null,
    viewKind: state.activeLayer === "views" ? view?.catalogKind || null : null,
  };
}

function isRestoringWorkspaceNavigation() {
  return state.restoringNavigation || workspaceNavigation.restoring;
}

function syncWorkspaceNavigation(historyMode = "replace") {
  if (!historyMode || isRestoringWorkspaceNavigation()) return;
  const next = workspaceNavigationHref(window.location.href, currentWorkspaceNavigation());
  const current = `${window.location.pathname}${window.location.search}${window.location.hash}`;
  if (next === current) return;
  navigationHistory.write(historyMode, next);
}

function persistInspectorState(paneState) {
  if (!inspectorPreferenceReady || isRestoringWorkspaceNavigation() || !state.activeWorkspace) return;
  if (!["expanded", "minimized", "dismissed"].includes(paneState)) return;
  updateWorkspacePreferences(workspaceStorage(), state.activeWorkspace.id, {
    inspector: paneState,
  });
}

function applyWorkspaceNavigation(navigation) {
  const wasRestoring = state.restoringNavigation;
  state.restoringNavigation = true;
  try {
    setLayer(navigation.layer, { historyMode: null });
    if (navigation.layer === "tables") {
      const table = navigatedCatalogTable(state.catalog, navigation);
      if (table) canvas.select(table, { notify: true });
      else {
        canvas.clearSelection();
        selectTable(null, { historyMode: null });
      }
      if (table) {
        const preferences = readWorkspacePreferences(workspaceStorage(), state.activeWorkspace?.id);
        if (preferences.inspector) inspectorPane.setState(preferences.inspector);
      }
    } else if (navigation.layer === "views") {
      const view = navigatedCatalogView(state.catalog, navigation);
      selectView(view, { historyMode: null });
    }
  } finally {
    state.restoringNavigation = wasRestoring;
  }
}

async function restoreWorkspaceNavigation(navigation, {
  notifyMissing = true,
  layerGeneration = state.layerNavigationGeneration,
  navigationRequest = null,
} = {}) {
  const request = navigationRequest || workspaceNavigation.begin({ restore: true });
  let restored = false;
  try {
    if (!request.isCurrent()) return false;
    if (!await designEditors.requestDiscardDrafts() || !request.isCurrent()) return false;
    if (!navigation.workspaceId) {
      if (state.activeWorkspace && !await flushLayoutBeforeTransition()) return false;
      if (!request.isCurrent()) return false;
      clearActiveWorkspace({ historyMode: null });
      if (layerGeneration === state.layerNavigationGeneration) setLayer("tables", { historyMode: null });
      restored = true;
      return true;
    }
    if (!state.workspacesLoaded) return false;
    const workspace = state.workspaces.find(item => item.id === navigation.workspaceId);
    if (!workspace) {
      if (state.activeWorkspace && !await flushLayoutBeforeTransition()) return false;
      if (!request.isCurrent()) return false;
      clearActiveWorkspace({ historyMode: null });
      if (layerGeneration === state.layerNavigationGeneration) setLayer("tables", { historyMode: null });
      if (notifyMissing) showToast("The workspace saved in this browser URL no longer exists.", { error: true });
      restored = true;
      return true;
    }
    if (state.activeWorkspace?.id !== workspace.id || !state.catalog) {
      if (!await openWorkspace(workspace, { historyMode: null, navigationRequest: request })) return false;
    }
    if (!request.isCurrent() || !state.catalog) return false;
    // A layer chosen during loading is newer than the URL being restored.
    applyWorkspaceNavigation(layerGeneration === state.layerNavigationGeneration
      ? navigation : { ...navigation, layer: state.activeLayer, tableId: null, table: null, viewId: null, view: null, viewKind: null });
    restored = true;
    return true;
  } finally {
    request.finish();
    if (restored && request.isCurrent()) syncWorkspaceNavigation("replace");
  }
}

function updateHeader() {
  camera.updateFit();
  const designWorkspace = isDesignWorkspace();
  identity.update({ ...state, ...workspaceLayout.status });
  layoutControls.update();
  elements.refreshCatalogButton.disabled = state.catalogLoading
    || state.designSubmitting
    || state.historySubmitting
    || workspaceOperations.isMutating();
  elements.refreshCatalogButton.dataset.uiTooltip = designWorkspace ? "Refresh saved design" : "Open workspaces";
  elements.refreshCatalogButton.setAttribute("aria-label", elements.refreshCatalogButton.dataset.uiTooltip);
  updateDesignControls();
  tableEditor.updateActions();
  elements.downloadCatalogLabel.textContent = designWorkspace ? "Download desired design JSON" : "Download live catalog JSON";
  elements.exportDesignSqlButton.disabled = !designWorkspace || !state.design || state.catalogLoading;
  elements.reviewMigrationButton.disabled = !migrationReview.available()
    || state.catalogLoading
    || state.designSubmitting
    || state.historySubmitting
    || tableEditor.hasDraft;
  elements.reviewMigrationButton.dataset.uiTooltip = migrationReview.available()
    ? "Compare this saved design with its live PostgreSQL target"
    : "Migration review requires a database-backed design workspace";
  elements.inspectorEyebrow.textContent = designWorkspace ? "Edit designed table" : "Read-only table inspector";
  elements.inspectorEmptyCopy.textContent = designWorkspace
    ? "Select a designed table to inspect its columns, constraints, indexes, and relationships."
    : "Select a live table to inspect columns, constraints, indexes, triggers, and relationships.";
  elements.canvas.setAttribute("aria-label", designWorkspace ? "Desired schema table diagram canvas" : "Live table diagram canvas");
  renderSqlTarget();
}

function stateCard(mark, title, copy, actionLabel, onAction, loading = false) {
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

function renderCatalogState() {
  replace(elements.catalogState);
  if (!state.startupComplete) {
    elements.catalogState.append(stateCard("…", "Loading active server state", "Checking your connection and loading workspaces.", null, null, true));
    return;
  }
  if (state.runtimeError) {
    elements.catalogState.append(errorPanel(state.runtimeError, { retryLabel: "Retry server checks", onRetry: bootstrap }));
    return;
  }
  if (!state.activeWorkspace) {
    const welcome = byId("workspace-welcome").content.cloneNode(true);
    welcome.querySelector("[data-open]").addEventListener("click", openWorkspaces);
    welcome.querySelector("[data-connect]").addEventListener("click", openConnections);
    elements.catalogState.append(welcome);
    return;
  }
  if (state.catalogLoading) {
    elements.catalogState.append(stateCard("…", "Loading saved design", state.activeWorkspace.name, null, null, true));
    return;
  }
  if (state.catalogError) {
    const panel = errorPanel(state.catalogError, { retryLabel: "Retry catalog", onRetry: refreshCatalog });
    if (workspaceLayout.hasDraft()) {
      panel.append(element("p", { text: "Your unsaved positions are still here. Retry to review them on the refreshed design." }));
    }
    elements.catalogState.append(panel);
    return;
  }
  const failure = layoutControls.failurePanel();
  if (failure) {
    elements.catalogState.append(failure);
    return;
  }
  if (state.catalog && !state.catalog.tables.length) {
    elements.catalogState.append(stateCard("+", "Start with a table", "Add columns and choose a primary key to start your diagram.", "Create table", designControls.openDesignTableEditor));
  }
}

async function loadRuntime() {
  const request = runtimeRequests.begin();
  state.runtimeError = null;
  try {
    const [session, readiness] = await Promise.all([
      api.session({ signal: request.signal }),
      api.readiness({ signal: request.signal }),
    ]);
    if (!request.isCurrent()) return;
    state.session = session;
    state.readiness = readiness;
    renderConnections();
  } catch (error) {
    if (!request.isCurrent()) return;
    state.runtimeError = error;
    state.session = null;
    state.readiness = null;
  } finally {
    const current = request.isCurrent();
    request.finish();
    if (current) updateHeader();
  }
}

async function bootstrap() {
  const request = workspaceNavigation.begin({ restore: true });
  const requestedNavigation = readWorkspaceNavigation(window.location.href);
  const layerGeneration = state.layerNavigationGeneration;
  setLayerState(requestedNavigation.layer);
  state.startupComplete = false;
  camera.updateFit();
  renderCatalogState();
  try {
    await Promise.all([loadRuntime(), loadConnections(), loadWorkspaces()]);
    state.startupComplete = true;
    if (request.isCurrent()) {
      await restoreWorkspaceNavigation(requestedNavigation, {
        notifyMissing: true,
        layerGeneration,
        navigationRequest: request,
      });
    }
  } finally {
    request.finish();
    renderCatalogState();
    updateHeader();
  }
}

function askConfirmation({ title, message, label, callback, onCancel = null, cancelLabel = "Cancel", tone = "danger" }) {
  state.confirmCancelCallback?.();
  state.confirmCancelCallback = onCancel;
  state.confirmCallback = callback;
  for (const cancel of elements.confirmDialog.querySelectorAll("[data-confirm-cancel]")) {
    if (cancel.hasAttribute("aria-label")) cancel.setAttribute("aria-label", cancelLabel);
    else cancel.textContent = cancelLabel;
  }
  elements.confirmTitle.textContent = title;
  elements.confirmMessage.textContent = message;
  elements.confirmAction.textContent = label;
  elements.confirmAction.classList.toggle("danger", tone === "danger");
  elements.confirmAction.classList.toggle("primary", tone === "primary");
  openDialog(elements.confirmDialog);
}

function setSqlPane(pane, { focusEditor = true } = {}) {
  const activePane = pane === "results" ? "results" : "editor";
  elements.sqlPanes.dataset.activePane = activePane;
  const editorVisible = activePane === "editor" || !compactSqlPanes.matches;
  elements.showSqlEditor.setAttribute("aria-expanded", String(editorVisible));
  elements.showSqlResults.setAttribute("aria-expanded", String(activePane === "results"));
  for (const child of elements.sqlResults.parentElement.children) {
    if (!child.contains(elements.showSqlResults)) child.inert = activePane !== "results";
  }
  if (focusEditor && activePane === "editor") {
    requestAnimationFrame(() => elements.sqlDraft.focus({ preventScroll: true }));
  }
}

function clearInspection() {
  views.clear();
  browsers.clear();
  relationPreview.close();
}

function resetWorkspace(activeWorkspace, { preserve = false } = {}) {
  changes.clear();
  workspaceOperations.invalidate();
  clearInspection();
  workspaceLayout.reset({ preserve });
  state.columnOrderModes.clear();
  state.catalogError = null;
  state.catalogLoading = false;
  authoring.cancelColumnAuthoring();
  commitWorkspaceState({
    activeWorkspace,
    design: null,
    designLayout: null,
    designHistory: null,
    catalog: null,
    databaseCatalog: null,
    selectedTableId: null,
    selectedViewId: null,
  });
}

function clearActiveWorkspace({ historyMode = "replace" } = {}) {
  designEditors.discardDrafts();
  camera.persist();
  resetWorkspace(null);
  syncWorkspaceNavigation(historyMode);
}

function invalidateActiveCatalog() {
  resetWorkspace(state.activeWorkspace, { preserve: true });
}

async function openWorkspace(workspace, { historyMode = "push", navigationRequest = null } = {}) {
  const request = navigationRequest || workspaceNavigation.begin();
  try {
    if (!await flushLayoutBeforeTransition(workspace.id) || !request.isCurrent()) return false;
    if (!await designEditors.requestDiscardDrafts() || !request.isCurrent()) return false;
    camera.persist();
    resetWorkspace(workspace, { preserve: workspace.id === state.activeWorkspace?.id });
    syncWorkspaceNavigation(historyMode);
    await loadActiveDesign();
    if (!request.isCurrent() || state.activeWorkspace?.id !== workspace.id) return false;
    if (state.catalog) camera.restore(workspace.id);
    return true;
  } finally {
    if (!navigationRequest) request.finish();
  }
}

async function loadActiveDesign({ discardPositions = false } = {}) {
  if (!isDesignWorkspace()) return;
  const workspaceId = state.activeWorkspace.id;
  const request = workspaceOperations.beginRead();
  state.catalogLoading = true;
  canvas.setInteractive(false);
  state.catalogError = null;
  renderCatalogState();
  updateHeader();
  try {
    const { design, layout, history } = await api.getDesignSnapshot(workspaceId, {
      signal: request.signal,
    });
    if (!request.isCurrent() || state.activeWorkspace?.id !== workspaceId) return;
    state.catalogError = null;
    commitWorkspaceState({ design, designLayout: layout, designHistory: history, databaseCatalog: null }, {
      canvasPositions: workspaceLayout.restore(design, layout, { discardPositions }),
    });
    const navigation = readWorkspaceNavigation(window.location.href);
    // An enclosing navigation restore owns the final selection after loading.
    if (!isRestoringWorkspaceNavigation() && navigation.workspaceId === workspaceId) {
      applyWorkspaceNavigation(navigation);
      syncWorkspaceNavigation("replace");
    }
  } catch (error) {
    if (!request.isCurrent()) return;
    if (error instanceof ApiError && error.code === "request_cancelled") return;
    state.catalogError = error;
  } finally {
    const current = request.isCurrent();
    request.finish();
    if (current) {
      state.catalogLoading = false;
      canvas.setInteractive(true);
      renderCatalogState();
      updateHeader();
    }
  }
}

async function refreshCatalog() {
  if (state.catalogLoading || state.designSubmitting || state.historySubmitting || workspaceOperations.isMutating()) return;
  if (!state.activeWorkspace) {
    openWorkspaces();
    return;
  }
  if (state.catalogError) return loadActiveDesign();
  if (workspaceLayout.status.layoutConflict) {
    showToast("Resolve the layout conflict before refreshing the design.", { error: true });
    return;
  }
  if (workspaceLayout.hasDraft()) {
    showToast("Wait for the pending layout save before refreshing the catalog.");
    return;
  }
  await loadActiveDesign();
}

function customColumnOrder(tableName) {
  return (state.activeWorkspace?.columnOrders || [])
    .find(order => order.name === tableName) || null;
}

function refreshColumnDisplay({ focusSortKey = null } = {}) {
  if (!state.databaseCatalog || !state.activeWorkspace) return;
  const positions = canvas.getPositions();
  const catalog = applyColumnDisplayOrders(
    state.databaseCatalog,
    state.activeWorkspace.columnOrders,
    state.columnOrderModes,
  );
  commitWorkspaceState({ catalog }, { canvasPositions: positions });
  if (focusSortKey) {
    window.requestAnimationFrame(() => {
      elements.inspectorContent.querySelector(
        `.live-column-order-row[data-sort-key="${CSS.escape(focusSortKey)}"] [data-sort-handle]`,
      )?.focus();
    });
  }
}

function setColumnOrderMode(tableName, mode) {
  if (!state.databaseCatalog || !["database", "custom"].includes(mode)) return;
  state.columnOrderModes.set(tableName, mode);
  refreshColumnDisplay();
}

function updateLiveColumnOrder(tableName, columnNames, details = {}) {
  if (!state.databaseCatalog || !state.activeWorkspace) return;
  const table = state.databaseCatalog.tables.find(item => item.name === tableName);
  if (!table || columnNames.length !== table.columns.length) return;
  const activeWorkspace = {
    ...state.activeWorkspace,
    columnOrders: replaceColumnDisplayOrder(
      state.activeWorkspace.columnOrders || [],
      tableName,
      columnNames,
    ),
  };
  commitWorkspaceState({ activeWorkspace }, { render: false, canvas: false });
  state.workspaces = state.workspaces.map(workspace => (
    workspace.id === activeWorkspace.id ? activeWorkspace : workspace
  ));
  state.columnOrderModes.set(tableName, "custom");
  refreshColumnDisplay({
    focusSortKey: details.input === "keyboard" ? details.sortKey : null,
  });
  workspaceLayout.changed();
}

function resetLiveColumnOrder(tableName) {
  if (!state.databaseCatalog || !state.activeWorkspace) return;
  const activeWorkspace = {
    ...state.activeWorkspace,
    columnOrders: removeColumnDisplayOrder(
      state.activeWorkspace.columnOrders || [],
      tableName,
    ),
  };
  commitWorkspaceState({ activeWorkspace }, { render: false, canvas: false });
  state.workspaces = state.workspaces.map(workspace => (
    workspace.id === activeWorkspace.id ? activeWorkspace : workspace
  ));
  state.columnOrderModes.set(tableName, "database");
  refreshColumnDisplay();
  workspaceLayout.changed();
  showToast(`${tableName} now follows PostgreSQL database order.`);
}

function renderActiveInspector(table) {
  const desired = state.catalog?.source === "design";
  renderInspector({
    inspector: elements.inspector,
    empty: elements.inspectorEmpty,
    content: elements.inspectorContent,
    title: elements.inspectorTitle,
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
    columnOrderMode: table
      ? state.columnOrderModes.get(table.name) || "database"
      : "database",
    hasCustomColumnOrder: Boolean(table && customColumnOrder(table.name)),
    onColumnOrderModeChange: !desired && table
      ? mode => setColumnOrderMode(table.name, mode)
      : null,
    onColumnOrderChange: !desired && table
      ? (columns, details) => updateLiveColumnOrder(table.name, columns, details)
      : null,
    onResetColumnOrder: !desired && table
      ? () => resetLiveColumnOrder(table.name)
      : null,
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
    const selected = selectedDesignTable();
    showToast("Save or discard the current table changes before selecting another table.");
    if (selected) canvas.select(selected.id, { focus: true });
    inspectorPane.reveal();
    elements.inspectorTableName.focus();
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
  renderCatalogStats(elements.catalogStats, state.catalog);
  const selectedTable = currentCatalogTable();
  renderActiveInspector(selectedTable);
  if (selectedTable) {
    if (!inspectorPane.available) inspectorPane.reveal();
  } else inspectorPane.setAvailable(false, { reset: true });
  updateDesignControls();
  views.render();
  browsers.sync();
  renderSqlTarget();
}

function selectView(view, { historyMode = "push" } = {}) {
  commitWorkspaceState({ selectedViewId: catalogViewId(view) }, { render: false, canvas: false });
  views.resetOutput();
  views.render();
  syncWorkspaceNavigation(historyMode);
}

function renderSqlTarget() {
  const workspace = state.activeWorkspace;
  sqlConsole.syncWorkspace(workspace);
  inspectorData.syncWorkspace(workspace);
  elements.sqlTarget.hidden = !workspace;
  if (!workspace) return;
  if (!workspace.connectionId) {
    elements.sqlTargetConnection.textContent = "Local design · no database";
    elements.sqlTargetDatabase.textContent = workspace.name;
    elements.sqlTargetNamespace.textContent = "Desired schema";
    return;
  }
  elements.sqlTargetConnection.textContent = connectionById(workspace.connectionId)?.name || workspace.connectionId;
  elements.sqlTargetDatabase.textContent = workspace.database;
  elements.sqlTargetNamespace.textContent = workspace.namespace;
}

function setLayerState(layer) {
  if (layer !== "tables" && authoring.active) authoring.cancelColumnAuthoring();
  if (layer !== "tables") inspectorData.close();
  state.activeLayer = layer;
  syncWorkspaceToolbar(elements.toolRail, layer);
  for (const button of document.querySelectorAll("[data-layer]")) {
    const active = button.dataset.layer === layer;
    button.classList.toggle("active", active);
    button.setAttribute("aria-pressed", active ? "true" : "false");
  }
  for (const panel of document.querySelectorAll("[data-layer-panel]")) panel.hidden = panel.dataset.layerPanel !== layer;
}

function setLayer(layer, { historyMode = "push" } = {}) {
  if (historyMode === "push") state.layerNavigationGeneration++;
  setLayerState(layer);
  if (layer === "views") views.render();
  if (layer === "tables") window.requestAnimationFrame(() => canvas.refreshGeometry());
  syncWorkspaceNavigation(historyMode);
}

async function downloadCatalog() {
  closeDetailsMenus();
  if (!state.catalog) {
    showToast("No schema workspace is loaded. Open a workspace first.");
    return;
  }
  if (isDesignWorkspace()) {
    try {
      const exported = await api.exportDesign(state.activeWorkspace.id, {
        expectedDesignRevision: state.design.revision,
        format: "schemii_json",
      });
      downloadContent(exported.content, exported.fileName, exported.mediaType);
      showToast(`Desired design revision ${exported.designRevision} downloaded.`);
    } catch (error) {
      errorToast(error);
    }
    return;
  }
  const liveCatalog = state.databaseCatalog || state.catalog;
  const safeTarget = `${liveCatalog.database}-${liveCatalog.namespace}`.replace(/[^a-zA-Z0-9._-]+/g, "-");
  downloadContent(`${JSON.stringify(liveCatalog, null, 2)}\n`, `${safeTarget}-catalog.json`, "application/json");
  showToast("Live catalog JSON downloaded.");
}

async function exportDesignSql() {
  closeDetailsMenus();
  if (!isDesignWorkspace() || !state.design) return;
  try {
    const exported = await api.exportDesign(state.activeWorkspace.id, {
      expectedDesignRevision: state.design.revision,
      format: "postgresql_sql",
    });
    downloadContent(exported.content, exported.fileName, exported.mediaType);
    showToast(`PostgreSQL SQL for design revision ${exported.designRevision} downloaded.`);
  } catch (error) {
    errorToast(error);
  }
}

function bindEvents() {
  bindUnavailableControls({
    dialog: elements.unavailableDialog,
    title: elements.unavailableTitle,
    description: elements.unavailableDescription,
    identifier: elements.unavailableId,
  });
  assertUnavailableControls();

  document.addEventListener("click", event => {
    const close = event.target.closest("[data-close-dialog]");
    if (close) {
      const dialog = close.closest("dialog");
      if (!designEditors.requestCloseDialog(dialog)) dialog?.close();
    }
  });
  document.getElementById("product-navigation").addEventListener("click", event => {
    if (!designEditors.hasDraft || event.defaultPrevented || event.button !== 0
        || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
    const control = event.target.closest("a, button");
    if (!control || (control.tagName === "A" && (control.target === "_blank" || control.hasAttribute("download")))) return;
    event.preventDefault();
    event.stopImmediatePropagation();
    const href = control.tagName === "A" ? control.href : null;
    void designEditors.requestDiscardDrafts().then(discard => {
      if (!discard) return;
      if (href) window.location.assign(href);
      else control.click();
    });
  }, true);
  document.querySelectorAll("[data-confirm-cancel]").forEach(button => button.addEventListener("click", () => {
    state.confirmCallback = null;
    const onCancel = state.confirmCancelCallback;
    state.confirmCancelCallback = null;
    onCancel?.();
    elements.confirmDialog.close();
  }));
  elements.confirmDialog.addEventListener("close", () => {
    if (elements.confirmDialog.open) return;
    state.confirmCallback = null;
    const onCancel = state.confirmCancelCallback;
    state.confirmCancelCallback = null;
    onCancel?.();
  });
  elements.confirmAction.addEventListener("click", async () => {
    if (state.confirmBusy || !state.confirmCallback) return;
    const callback = state.confirmCallback;
    state.confirmCallback = null;
    state.confirmCancelCallback = null;
    elements.confirmDialog.close();
    state.confirmBusy = true;
    try {
      await callback();
    } finally {
      state.confirmBusy = false;
    }
  });

  elements.newWorkspaceButton.addEventListener("click", () => openWorkspaces({ create: true }));
  elements.workspacesButton.addEventListener("click", openWorkspaces);
  elements.refreshCatalogButton.addEventListener("click", refreshCatalog);
  elements.downloadCatalogButton.addEventListener("click", downloadCatalog);
  elements.exportDesignSqlButton.addEventListener("click", exportDesignSql);
  document.querySelectorAll("[data-layer]").forEach(button => button.addEventListener("click", () => setLayer(button.dataset.layer)));

  elements.browseViewsTool.addEventListener("click", () => {
    elements.viewsSearch.scrollIntoView({ behavior: "smooth", block: "center" });
    elements.viewsSearch.focus({ preventScroll: true });
  });
  elements.reviewMigrationButton.addEventListener("click", async () => {
    elements.objectsDialog.close();
    await migrationReview.open();
  });
  elements.migrationDialog.addEventListener("close", migrationReview.close);

  elements.newSqlDraftButton.addEventListener("click", async () => {
    if (!elements.sqlDraft.value) return showToast("The SQL draft is already empty.");
    if (await sqlConsole.clearDraft()) {
      changeCues.show([{
        objectId: "sql-draft",
        scope: "sql",
        fields: ["value"],
        tone: "blue",
      }]);
      showToast("Unsaved SQL draft cleared.");
      elements.sqlDraft.focus();
    }
  });
  elements.newQueryTool.addEventListener("click", sqlConsole.addQuery);
  elements.copySqlButton.addEventListener("click", async () => {
    if (!elements.sqlDraft.value) return showToast("The SQL draft is empty.");
    try {
      await navigator.clipboard.writeText(elements.sqlDraft.value);
      showToast("SQL copied.");
    } catch {
      showToast("Could not copy SQL.");
    }
  });
  elements.showSqlEditor.addEventListener("click", () => setSqlPane("editor"));
  elements.showSqlResults.addEventListener("click", () => setSqlPane("results"));

  window.addEventListener("beforeunload", event => {
    if (!workspaceLayout.hasDraft()
        && !working.hasDraft && !snapshots.hasDraft && !tableEditor.hasDraft && !designEditors.hasDraft && !sqlConsole.hasOpenTransaction()) return;
    event.preventDefault();
    event.returnValue = "";
  });
  window.addEventListener("popstate", event => {
    // The assistant can open a second link while the SQL layer is already
    // active. A fragment-only navigation does not reload this module.
    sqlConsole.receiveLinkedDraft(takeLinkedSqlDraft());
    const traversal = navigationHistory.beginTraversal(event.state);
    if (!traversal) return;
    if (snapshots.isOpen || working.isOpen) {
      navigationHistory.cancelTraversal(traversal, workspaceNavigationHref(window.location.href, currentWorkspaceNavigation()));
      if (!elements.confirmDialog.open) (working.isOpen ? working : snapshots).close();
      return;
    }
    restoreWorkspaceNavigation(readWorkspaceNavigation(window.location.href)).then(restored => {
      if (restored) navigationHistory.commitTraversal(traversal);
      else navigationHistory.cancelTraversal(traversal,
        workspaceNavigationHref(window.location.href, currentWorkspaceNavigation()));
    }).catch(errorToast);
  });
}

const changes = createDesignReveal({
  state, canvas, views, browsers, changeCues, changeTransitions,
  commitWorkspaceState, setLayerState, setLayer, syncWorkspaceNavigation,
  renderPreview() {
    authoring.cancelColumnAuthoring();
    renderCatalogSurfaces();
    renderCatalogState();
  },
});
const commands = createDesignCommands({
  state, api, workspaceLayout, changes, beginWorkspaceMutation, commitWorkspaceState,
  hasTableDraft: () => tableEditor.hasDraft,
  syncTableRevision: () => tableEditor.syncRevision(),
  cancelAuthoring: () => authoring.cancelColumnAuthoring(),
  setLayer, loadActiveDesign, askConfirmation, showToast, errorToast, updateHeader,
});
const tableEditor = createTableEditor({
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
  onDraftChange: updateDesignControls,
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
const snapshots = bindSnapshotWorkspaces({ openDialog, askConfirmation, workingAssistant: assistant.working });
const { openWorkspaces, loadWorkspaces, deleteWorkspaceRecord, renderWorkspaceConnectionOptions } = createWorkspacePicker({
  api, state, openDialog, askConfirmation, showToast, errorToast, openConnections: () => openConnections(),
  openWorkspace, flushLayoutBeforeTransition, clearActiveWorkspace, snapshots, working, loadConnections: () => loadConnections(),
  onRename: activeWorkspace => commitWorkspaceState({ activeWorkspace }, { render: false, canvas: false }),
});
const connections = createConnectionManager({
  api, state, elements, connectionById, stateCard, openDialog, askConfirmation,
  showToast, errorToast, flushLayoutBeforeTransition, invalidateActiveCatalog,
  loadActiveDesign, openWorkspace, deleteWorkspaceRecord, renderWorkspaceConnectionOptions, renderSqlTarget,
});
const { loadConnections, renderConnections, openConnections } = connections;
const impact = createDesignImpactController({
  api, state, elements, tableEditor, openDialog, askConfirmation,
  canvas, setLayer, selectView, designEditors, editConstraint: node => authoring.editConstraint(node),
  loadActiveDesign, replaceActiveDesign: commands.replaceActiveDesign, conflictPanel: commands.conflictPanel,
  updateDesignControls, updateHeader, showToast, errorToast,
});
const authoring = createDesignAuthoring({
  state, elements, canvas, isDesignWorkspace, selectedDesignTable, openDialog,
  showToast, conflictPanel: commands.conflictPanel, replaceActiveDesign: commands.replaceActiveDesign,
  requestDesignObjectDeletion: impact.requestDesignObjectDeletion, updateDesignControls, updateHeader,
});
const designControls = bindDesignControls({
  state, elements, commands, tableEditor, workspaceLayout, authoring, views, impact,
  inspectorPane, canvas, camera, isDesignWorkspace, selectedDesignTable, openDialog,
  updateHeader, showToast, fileDialogOpen: () => snapshots.isOpen || working.isOpen,
});
window.addEventListener("pagehide", event => {
  if (event.persisted) return;
  assistant.destroy();
  tableBrowser.destroy();
  unbindActions();
  identity.destroy();
  workspaceLayout.reset();
  layoutControls.destroy();
  camera.destroy();
  unbindScrolling();
  connections.destroy();
  changes.clear();
  designControls.destroy();
  designEditors.destroy();
  impact.destroy();
  authoring.destroy();
});

bindEvents();
renderCatalogSurfaces();
renderCatalogState();
bootstrap();
