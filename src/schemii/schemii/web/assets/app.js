import { createTableBrowser } from "./workspace-browser.js";
import { createConnectionManager } from "./workspace-connections.js";
import { createDesignImpactController } from "./workspace-impact.js";
import { createDesignAuthoring } from "./design-authoring.js";
import { setAssistantDesignSavedHandler } from "./ai-assistant.js";
import { createInspectorDataController } from "./inspector-data.js";
import { createTableEditor } from "./table-editor.js";
import { api } from "./api.js";
import { ApiError } from "#common/http.js";
import { CatalogCanvas } from "./canvas.js";
import {
  createDesignTable,
  designLayoutContent,
  designPositions,
  designToCatalog,
  saveDesignRoutine,
  saveDesignTrigger,
  saveDesignType,
  saveDesignView,
} from "./design.js";
import {
  allViews,
  renderCatalogStats,
  renderFunctions,
  renderInspector,
  renderObjects,
  renderTypes,
  renderViewDetail,
  renderViewsList,
} from "./catalog.js";
import { element, emptyPanel, errorPanel, formatTimestamp, replace } from "#common/dom.js";
import {
  applyColumnDisplayOrders,
  removeColumnDisplayOrder,
  replaceColumnDisplayOrder,
} from "/assets/common/column-display-order.js";
import { applyJsonDelta } from "/assets/common/json-delta.js";
import { performDesignHistoryMove } from "./design-history.js";
import {
  createChangeTransitionManager,
  elementFullyVisible,
  resolveChangeTargetElements,
} from "/assets/common/change-transition.js";
import { createTransientCueManager } from "/assets/common/transient-cue.js";
import { createSearchableSelect } from "/assets/common/searchable-select.js";
import { assertUnavailableControls, bindUnavailableControls } from "./unavailable.js";
import { closeDetailsMenus, createDialogFocusController, createIconButton, createStatePanel, DockPane, downloadContent, initializeUi } from "./ui.js";
import {
  extractLinkedSqlDraft,
  createWorkspaceNavigationHistory,
  createWorkspaceNavigationController,
  readWorkspaceNavigation,
  readWorkspacePreferences,
  updateWorkspacePreferences,
  workspaceNavigationHref,
} from "./workspace-navigation.js";
import { renderDesignViewStory } from "./view-story.js";
import { renderRelationBrowser, renderRelationRows, pagedRowsStatus } from "./relation-browser.js";
import { createRelationDataSource } from "./relation-data-source.js";
import { quoteSqlIdentifier } from "./sql-identifier.js";
import { appendDataGridPage, installAutoPageLoader } from "#common/data-grid.js";
import { installProductNavigation } from "#common/product-navigation.js";
import { createViewAnalysisCollection } from "./view-analysis.js";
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
  designChangePresentation,
  designChangeTargets,
  viewAnalysisContextSignature,
} from "./design-change.js";
import {
  createLatestRequestController,
  createWorkspaceOperationController,
} from "./request-coordinator.js";
import { createMigrationReviewController } from "./migration-review.js";
import { createSqlConsole } from "./sql-console.js";
import { adaptWorkspaceActions, bindToolScrolling, syncWorkspaceToolbar } from "./workspace-toolbar.js";
import { createDesignEditorControllers } from "./design-editors.js";
import { bindCanvasFitControl } from "./loading-controls.js";

const byId = id => document.getElementById(id);
const dialogFocus = createDialogFocusController(document);
const DEFAULT_CANVAS_VIEW = Object.freeze({ x: -54, y: -56, zoom: 1 });
const linkedSqlDraft = extractLinkedSqlDraft(window.location.href);
if (linkedSqlDraft.href) window.history.replaceState(null, "", linkedSqlDraft.href);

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
  refreshViewsButton: byId("refresh-views-button"),
  createViewButton: byId("create-view-button"),
  browseViewsTool: byId("browse-views-tool"),
  createViewTool: byId("create-view-tool"),
  refreshViewsTool: byId("refresh-views-tool"),
  deleteViewTool: byId("delete-view-tool"),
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
  saveQueryDrawerButton: byId("save-query-drawer-button"),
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
  workspacesDialog: byId("workspaces-dialog"),
  workspacesCount: byId("workspaces-count"),
  workspacesList: byId("workspaces-list"),
  reloadWorkspacesButton: byId("reload-workspaces-button"),
  workspaceForm: byId("workspace-form"),
  workspaceName: byId("workspace-name"),
  workspaceNameField: byId("workspace-name-field"),
  workspaceMode: byId("workspace-mode"),
  workspaceFormCopy: byId("workspace-form-copy"),
  workspaceTargetFields: [...document.querySelectorAll(".workspace-target-field")],
  workspaceConnection: byId("workspace-connection"),
  workspaceDatabase: byId("workspace-database"),
  workspaceNamespacePicker: byId("workspace-namespace-picker"),
  workspaceFormStatus: byId("workspace-form-status"),
  createWorkspaceButton: byId("create-workspace-button"),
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
  postgresButton: byId("postgres-button"),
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

const workspaceNamespaceSelect = createSearchableSelect({
  options: [],
  label: "PostgreSQL namespace",
  placeholder: "Select a connection first",
  required: true,
  noResultsText: "No matching visible namespaces",
});
elements.workspaceNamespacePicker.append(workspaceNamespaceSelect.root);
elements.workspaceNamespace = workspaceNamespaceSelect.input;

installProductNavigation(document.getElementById("product-navigation"), { activeProduct: "schemii" });
initializeUi();
const unbindScrolling = bindToolScrolling(elements.toolRail, byId("previous-tools"), byId("next-tools"));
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
  workspacesLoading: true,
  workspacesLoaded: false,
  workspacesError: null,
  workspaceActionError: null,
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
  liveRelations: null,
  liveRelationsLoading: false,
  liveRelationsError: null,
  liveRelationsGeneration: 0,
  liveRelationsSearchTimer: null,
  relationPreview: null,
  relationPreviewLoading: false,
  relationPreviewError: null,
  relationPreviewPagingError: null,
  relationPreviewGeneration: 0,
  liveViewLineage: null,
  liveViewLineageKey: null,
  liveViewLineageLoading: false,
  liveViewLineageError: null,
  selectedTableId: null,
  selectedViewId: null,
  selectedViewOutputOrdinal: null,
  typeFilter: "all",
  activeLayer: "tables",
  viewFilter: "all",
  workspaceSubmitting: false,
  workspaceDialogGeneration: 0,
  layoutTimer: null,
  layoutSaving: false,
  layoutSavePromise: null,
  layoutSaveGeneration: 0,
  layoutDirty: false,
  layoutVersion: 0,
  layoutConflict: false,
  layoutConflictKind: null,
  layoutError: null,
  preservedLayout: null,
  confirmCallback: null,
  confirmCancelCallback: null,
  confirmBusy: false,
  toastTimer: null,
  canvasResizeFrame: null,
  preferenceTimer: null,
  layerNavigationGeneration: 0,
  restoringNavigation: false,
};

const navigationHistory = createWorkspaceNavigationHistory(window.history);
const workspaceNavigation = createWorkspaceNavigationController();
const designEditors = createDesignEditorControllers({
  api,
  state,
  elements,
  helpers: {
    isDesignWorkspace,
    showToast,
    quoteSqlIdentifier,
    renderDesignViewStory,
    openDialog,
    replace,
    element,
    emptyPanel,
    errorPanel,
    createStatePanel,
    saveDesignView,
    saveDesignType,
    saveDesignRoutine,
    saveDesignTrigger,
    flushLayoutBeforeTransition,
    replaceActiveDesign,
    updateDesignControls,
    updateHeader,
    syncWorkspaceNavigation,
    requestDesignObjectDeletion: (...args) => impact.requestDesignObjectDeletion(...args),
    conflictPanel,
    renderTypesBrowser: () => renderTypesBrowser(),
    renderFunctionsBrowser: () => renderFunctionsBrowser(),
    selectedDesignTable: () => selectedDesignTable(),
    askConfirmation,
  },
});
const {
  openDesignViewEditor,
  submitDesignView,
  confirmDeleteDesignView,
  renderDesignViewPreview,
  scheduleDesignViewPreview,
  updateDesignViewPopulation,
  openDesignTypeEditor,
  submitDesignType,
  confirmDeleteDesignType,
  renderDesignTypePreview,
  scheduleDesignTypeAnalysis,
  openDesignRoutineEditor,
  submitDesignRoutine,
  confirmDeleteDesignRoutine,
  renderDesignRoutinePreview,
  scheduleDesignRoutineAnalysis,
  openDesignTriggerEditor,
  submitDesignTrigger,
  confirmDeleteDesignTrigger,
  renderDesignTriggerPreview,
  scheduleDesignTriggerAnalysis,
} = designEditors;

syncWorkspaceToolbar(elements.toolRail, state.activeLayer);
inspectorPreferenceReady = true;

const workspaceOperations = createWorkspaceOperationController();
setAssistantDesignSavedHandler(async workspaceId => {
  if (state.activeWorkspace?.id === workspaceId) {
    await loadActiveWorkspace({ clearConflictOnSuccess: true });
  }
});
const runtimeRequests = createLatestRequestController();
const workspaceListRequests = createLatestRequestController();
const workspaceNamespaceRequests = createLatestRequestController();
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
  getContext: () => ({ workspace: state.activeWorkspace, design: state.design }),
  reloadWorkspace: () => loadActiveWorkspace({ clearConflictOnSuccess: true }),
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
  saveQueryButtons: [elements.saveQueryTool, elements.saveQueryDrawerButton],
  saveDialog: elements.sqlSaveDialog,
  saveForm: elements.sqlSaveForm,
  saveName: elements.sqlSaveName,
  initialDraft: linkedSqlDraft.sql,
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
  openRelationPreview,
  notify: showToast,
  notifyError: errorToast,
});
installAutoPageLoader({
  container: elements.relationPreviewBody,
  canLoad: () => Boolean(
    elements.relationPreviewDialog.open
    && state.relationPreview?.page?.nextCursor
    && !state.relationPreviewLoading
    && !state.relationPreviewPagingError
  ),
  loadNext: loadRelationPreviewRows,
});

function showDesignChangeTargets(targets) {
  changeCues.clear();
  const visibleChanges = (targets || []).filter(target => (
    target.operation === "add" || target.operation === "update"
  ));
  if (visibleChanges.length) changeCues.show(visibleChanges);
}

function showDesignChanges(beforeContent, afterContent) {
  const targets = designChangeTargets(beforeContent, afterContent);
  showDesignChangeTargets(targets);
  return targets;
}

function changeElement(target, { preferInspector = false } = {}) {
  const candidates = resolveChangeTargetElements(document, target);
  if (preferInspector) {
    const inspectorCandidates = candidates.filter(item => item.closest("#inspector, .inspector"));
    const visibleInspector = inspectorCandidates.find(item => elementFullyVisible(item, { root: document }));
    if (visibleInspector) return { element: visibleInspector, onScreen: true };
    if (inspectorCandidates.length) return { element: inspectorCandidates[0], onScreen: false };
  }
  const onScreen = candidates.find(item => elementFullyVisible(item, { root: document }));
  if (onScreen) return { element: onScreen, onScreen: true };
  return {
    element: candidates.find(item => !item.closest("#tables-layer"))
      || candidates[0]
      || null,
    onScreen: false,
  };
}

function scrollChangeElementIntoView(target, options = {}) {
  const current = changeElement(target, options).element;
  current?.scrollIntoView?.({ behavior: "auto", block: "center", inline: "nearest" });
  return current;
}

function setViewFilterState(filter) {
  state.viewFilter = filter;
  document.querySelectorAll("[data-view-filter]").forEach(item => {
    const active = item.dataset.viewFilter === filter;
    item.classList.toggle("active", active);
    item.setAttribute("aria-pressed", active ? "true" : "false");
  });
}

function focusChangedViewState(target) {
  setLayerState("views");
  const view = allViews(state.catalog).find(item => item.designId === target.objectId) || null;
  if (!view) return null;
  elements.viewsSearch.value = "";
  setViewFilterState("all");
  commitWorkspaceState({ selectedViewId: catalogViewId(view) }, { render: false, canvas: false });
  state.selectedViewOutputOrdinal = null;
  return view;
}

function revealChangedView(target, presentation) {
  focusChangedViewState(target);
  renderViews();
  syncWorkspaceNavigation("replace");
  window.requestAnimationFrame(() => scrollChangeElementIntoView(target));
  return presentation;
}

function revealChangedSchema(target, presentation) {
  setLayer("tables", { historyMode: "replace" });
  const table = state.catalog?.tables.find(item => (
    item.designId === target.objectId
    || item.designId === target.fallbackId
    || item.name === target.relationName
    || item.columns.some(column => column.designId === target.objectId)
  )) || null;
  if (!table) return presentation;
  const wasRestoring = state.restoringNavigation;
  state.restoringNavigation = true;
  try {
    canvas.select(table, { focus: true, notify: true });
  } finally {
    state.restoringNavigation = wasRestoring;
  }
  syncWorkspaceNavigation("replace");
  scrollChangeElementIntoView(target, { preferInspector: true });
  window.requestAnimationFrame(() => {
    const current = changeElement(target, { preferInspector: true });
    if (!current.onScreen) scrollChangeElementIntoView(target, { preferInspector: true });
  });
  return presentation;
}

function revealDesignChanges(targets, { phase = "after" } = {}) {
  const presentation = designChangePresentation(targets);
  const target = designChangeRevealTarget(targets, phase);
  if (!target) return presentation;
  if (phase === "after" && target.scope === "views") {
    return revealChangedView(target, presentation);
  }
  if (
    phase === "after"
    && target.scope === "schema"
    && target.kind === "column"
    && target.fields?.includes("dataType")
  ) return revealChangedSchema(target, presentation);
  const current = changeElement(target);
  if (current.onScreen) {
    return presentation;
  }
  if (current.element && !current.element.closest("#tables-layer")) {
    scrollChangeElementIntoView(target);
    return presentation;
  }
  if (target.kind === "routine") {
    elements.functionsSearch.value = "";
    renderFunctionsBrowser();
    openDialog(elements.functionsDialog);
    scrollChangeElementIntoView(target);
    return presentation;
  }
  if (target.kind === "type") {
    elements.typesSearch.value = "";
    state.typeFilter = "all";
    renderTypesBrowser();
    openDialog(elements.typesDialog);
    scrollChangeElementIntoView(target);
    return presentation;
  }
  if (target.scope === "views") {
    return revealChangedView(target, presentation);
  }
  if (target.scope !== "schema") return presentation;
  return revealChangedSchema(target, presentation);
}

function designChangeRevealTarget(targets, phase = "after") {
  const changes = (targets || []).filter(target => target.operation !== "related");
  return phase === "before"
    ? changes.find(item => item.operation === "remove") || changes.find(item => item.operation === "update") || null
    : changes.find(item => item.operation === "add") || changes.find(item => item.operation === "update") || null;
}

async function prepareDesignChangeTransition(targets, { reveal = true } = {}) {
  changeCues.clear();
  const removals = (targets || []).filter(target => target.operation === "remove");
  if (reveal && removals.length) revealDesignChanges(removals, { phase: "before" });
  return changeTransitions.prepare(targets);
}

function completeDesignChangeTransition(targets, prepared, { reveal = true } = {}) {
  if (reveal) {
    const surviving = (targets || []).filter(target => (
      target.operation === "add" || target.operation === "update"
    ));
    if (surviving.length) revealDesignChanges(surviving, { phase: "after" });
  }
  changeTransitions.reflow(prepared);
  showDesignChangeTargets(targets);
}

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
  onPositionsChanged: positionsChanged,
  onRelationshipVisibilityChanged: (shown, available) => {
    elements.relationshipOutput.hidden = shown === available;
    elements.relationshipOutput.textContent = shown === available
      ? ""
      : `${shown.toLocaleString()} of ${available.toLocaleString()} relationships shown`;
  },
});
const updateFitAvailability = bindCanvasFitControl({
  button: elements.fitButton,
  canvas,
  getState: () => state,
  showToast,
  onFit: scheduleCanvasViewPersistence,
});

let desiredViewAnalysisContexts = new Map();
let desiredViewAnalysisCatalog = null;
let desiredViewAnalysisSignature = null;
let desiredViewAnalysisWorkspaceId = null;
let desiredViewAnalysisGeneration = 0;
let updateObjectViewAnalysis = () => {};

function desiredViewAnalysisContext(view = currentCatalogView()) {
  if (!isDesignWorkspace() || !state.activeWorkspace || !state.design || !view?.designId) return null;
  return desiredViewAnalysisContexts.get(view.designId) || null;
}

const viewAnalysis = createViewAnalysisCollection({
  load: (context, { signal }) => api.analyzeDesignView(context.workspaceId, {
    viewId: context.view.designId,
    name: context.view.name,
    definition: context.view.queryDefinition,
  }, { signal }),
  onChange: (value, context) => {
    if (state.activeLayer === "views" && desiredViewAnalysisContext()?.key === value.key) renderSelectedViewDetail();
    if (elements.objectsDialog.open) {
      // Search includes metadata, so changed counts may change the matching set.
      if (elements.objectsSearch.value) renderObjectsBrowser();
      else updateObjectViewAnalysis(context.view.designId, value);
    }
  },
});

function syncViewAnalysisSelection({ force = false, notify = false } = {}) {
  const workspaceId = state.activeWorkspace?.id;
  // A design commit projects a new catalog, including for optimistic undo.
  // Selection, layout and matching history confirmations reuse its projection.
  const catalog = isDesignWorkspace() && state.design && state.catalog?.source === "design"
    ? state.catalog : null;
  if (catalog === desiredViewAnalysisCatalog && workspaceId === desiredViewAnalysisWorkspaceId) {
    return viewAnalysis.select(desiredViewAnalysisContext(), { force, notify });
  }
  const desired = catalog && state.design.content.views.length > 0;
  const signature = desired ? viewAnalysisContextSignature(state.design.content) : null;
  // Compare the complete context once. Compact generations keep per-view keys
  // linear in view count and distinguish edits, workspace switches and undo.
  if (workspaceId !== desiredViewAnalysisWorkspaceId || signature !== desiredViewAnalysisSignature) {
    desiredViewAnalysisGeneration += 1;
    desiredViewAnalysisWorkspaceId = workspaceId;
    desiredViewAnalysisSignature = signature;
  }
  desiredViewAnalysisCatalog = catalog;
  desiredViewAnalysisContexts = new Map(
    desired
      ? allViews(state.catalog).map(view => [view.designId, {
        key: `${workspaceId}:${desiredViewAnalysisGeneration}:${view.designId}`,
        workspaceId,
        view,
      }])
      : [],
  );
  viewAnalysis.sync([...desiredViewAnalysisContexts.values()]);
  return viewAnalysis.select(desiredViewAnalysisContext(), { force, notify });
}

function workspaceCanvasPositions(metadata = {}) {
  if (metadata.canvasPositions) return metadata.canvasPositions;
  if (state.catalog?.source === "design" && state.design && state.designLayout) {
    return designPositions(state.design, state.designLayout);
  }
  return canvas.getPositions();
}

function notifyWorkspaceTransition(transition, metadata = {}) {
  if (transition.changed.catalog || transition.changed.activeWorkspace) {
    tableBrowser.setCatalog(state.catalog, state.activeWorkspace?.id);
  }
  if (transition.changed.selectedTableId) tableBrowser.setSelection(state.selectedTableId);
  if (transition.changed.selectedViewId) state.selectedViewOutputOrdinal = null;
  const catalogSurfaceChanged = transition.changed.catalog || transition.changed.designLayout;
  if (metadata.canvas !== false && (catalogSurfaceChanged || metadata.canvasPositions)) {
    if (state.catalog && metadata.canvasMode === "positions") {
      canvas.setPositions(workspaceCanvasPositions(metadata));
    } else if (state.catalog) {
      canvas.setCatalog(state.catalog, workspaceCanvasPositions(metadata), state.selectedTableId);
    } else canvas.clear();
  }
  if (transition.changed.catalog || transition.changed.activeWorkspace || transition.changed.selectedViewId) {
    void syncViewAnalysisSelection();
  }
  if (metadata.render === false) {
    updateHeader();
    return;
  }
  renderConflict();
  renderCatalogSurfaces();
  renderCatalogState();
  updateHeader();
}

const commitWorkspaceState = createWorkspaceStateCommitter({
  state,
  projectDesign: designToCatalog,
  notify: notifyWorkspaceTransition,
});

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

function workspaceLabel(workspace) {
  return workspace.name;
}

function workspaceTargetLabel(workspace) {
  if (!workspace.connectionId) return "Local design · no database";
  const connection = connectionById(workspace.connectionId)?.name || workspace.connectionId;
  return `PostgreSQL · ${connection} · ${workspace.database}.${workspace.namespace}`;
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

function updateDesignControls() {
  const designWorkspace = isDesignWorkspace();
  const busy = state.catalogLoading || state.designSubmitting || state.historySubmitting || state.layoutConflict || tableEditor.hasDraft;
  const selected = selectedDesignTable();
  const selectedView = selectedDesignView();
  const hasTargetKey = state.design?.content.tables.some(table => (
    table.keys.some(key => key.kind === "primary" || key.kind === "unique")
  ));
  elements.createTableButton.disabled = !designWorkspace || busy;
  elements.createRelationshipButton.disabled = !designWorkspace || busy || !hasTargetKey;
  elements.createRelationshipButton.classList.toggle("active", authoring.relationshipAuthoring);
  elements.createRelationshipButton.setAttribute("aria-pressed", authoring.relationshipAuthoring ? "true" : "false");
  elements.createRelationshipButton.dataset.uiTooltip = authoring.relationshipAuthoring ? "Cancel relationship selection" : "Create relationship";
  elements.createKeyButton.disabled = !designWorkspace || busy || !state.design?.content.tables.length;
  elements.createKeyButton.classList.toggle("active", authoring.keyAuthoring);
  elements.createKeyButton.setAttribute("aria-pressed", authoring.keyAuthoring ? "true" : "false");
  elements.createKeyButton.dataset.uiTooltip = authoring.keyAuthoring ? "Cancel key selection" : "Create primary or unique key";
  elements.createIndexButton.disabled = !designWorkspace || busy || !state.design?.content.tables.length;
  elements.createIndexButton.classList.toggle("active", authoring.indexAuthoring);
  elements.createIndexButton.setAttribute("aria-pressed", authoring.indexAuthoring ? "true" : "false");
  elements.createIndexButton.dataset.uiTooltip = authoring.indexAuthoring ? "Cancel index selection" : "Create index";
  elements.deleteTableButton.disabled = !selected || busy;
  elements.createViewButton.disabled = !designWorkspace || busy;
  elements.browseViewsTool.disabled = !designWorkspace || state.catalogLoading;
  elements.createViewTool.disabled = !designWorkspace || busy;
  elements.refreshViewsTool.disabled = !designWorkspace || state.catalogLoading;
  elements.deleteViewTool.disabled = !selectedView || busy;
  const deleteViewLabel = selectedView ? `Delete view ${selectedView.name}` : "Delete selected view";
  elements.deleteViewTool.setAttribute("aria-label", deleteViewLabel);
  elements.deleteViewTool.dataset.uiTooltip = deleteViewLabel;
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

function persistCanvasView() {
  window.clearTimeout(state.preferenceTimer);
  state.preferenceTimer = null;
  if (!state.activeWorkspace) return;
  updateWorkspacePreferences(workspaceStorage(), state.activeWorkspace.id, {
    camera: { ...canvas.view },
  });
}

function scheduleCanvasViewPersistence() {
  if (!state.activeWorkspace || isRestoringWorkspaceNavigation()) return;
  window.clearTimeout(state.preferenceTimer);
  state.preferenceTimer = window.setTimeout(persistCanvasView, 120);
}

function persistInspectorState(paneState) {
  if (!inspectorPreferenceReady || isRestoringWorkspaceNavigation() || !state.activeWorkspace) return;
  if (!["expanded", "minimized", "dismissed"].includes(paneState)) return;
  updateWorkspacePreferences(workspaceStorage(), state.activeWorkspace.id, {
    inspector: paneState,
  });
}

function restoreCanvasView(workspaceId) {
  const preferences = readWorkspacePreferences(workspaceStorage(), workspaceId);
  canvas.view = preferences.camera || (window.matchMedia("(max-width: 680px)").matches
    ? { x: Math.min(-54, (window.innerWidth - canvas.measuredCardWidth) / 2 - 100), y: -78, zoom: 1 }
    : DEFAULT_CANVAS_VIEW);
  return preferences;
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
  updateFitAvailability();
  const designWorkspace = isDesignWorkspace();
  elements.workspaceTitle.textContent = state.activeWorkspace ? workspaceLabel(state.activeWorkspace) : "No workspace open";
  byId("workspace-identity").dataset.uiTooltip = elements.workspaceTitle.textContent;
  elements.runtimeDot.className = "status-dot";
  if (state.runtimeError) {
    elements.runtimeDot.classList.add("error");
    elements.runtimeStatus.textContent = "Active server check failed";
  } else if (!state.readiness) {
    elements.runtimeDot.classList.add("loading");
    elements.runtimeStatus.textContent = "Checking active server";
  } else if (!state.readiness.ready) {
    elements.runtimeDot.classList.add("error");
    elements.runtimeStatus.textContent = "Server not ready";
  } else {
    elements.runtimeDot.classList.add("ready");
    if (state.layoutConflict) elements.runtimeStatus.textContent = "Layout saving stopped · conflict";
    else if (state.layoutSaving) elements.runtimeStatus.textContent = "Saving layout";
    else if (state.catalogLoading) elements.runtimeStatus.textContent = designWorkspace ? "Loading saved design" : "Loading live catalog";
    else elements.runtimeStatus.textContent = `Ready · ${state.readiness.persistence}`;
  }
  elements.saveLayoutButton.disabled = !state.catalog || state.catalogLoading || state.layoutSaving || state.layoutConflict;
  elements.refreshCatalogButton.disabled = state.catalogLoading
    || state.designSubmitting
    || state.historySubmitting
    || workspaceOperations.isMutating();
  elements.refreshCatalogButton.dataset.uiTooltip = designWorkspace ? "Refresh saved design" : "Refresh live catalog";
  elements.refreshCatalogButton.setAttribute("aria-label", elements.refreshCatalogButton.dataset.uiTooltip);
  elements.refreshViewsButton.disabled = state.catalogLoading;
  elements.createViewButton.disabled = !designWorkspace || state.catalogLoading || state.designSubmitting || state.layoutConflict;
  elements.reloadConflictButton.disabled = state.catalogLoading;
  elements.applyConnectionLayoutButton.disabled = state.catalogLoading;
  updateDesignControls();
  tableEditor.updateActions();
  elements.downloadCatalogButton.textContent = designWorkspace ? "Download desired design JSON" : "Download live catalog JSON";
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
    const card = stateCard("WS", "Open a schema workspace", "Create a local design or create an editable workspace from PostgreSQL.", "Open workspaces", openWorkspaces);
    const connectionAction = element("button", { className: "ui-button compact", type: "button", text: "Manage connections" });
    connectionAction.addEventListener("click", openConnections);
    card.append(connectionAction);
    elements.catalogState.append(card);
    return;
  }
  if (state.catalogLoading) {
    elements.catalogState.append(stateCard("…", isDesignWorkspace() ? "Loading saved design" : "Loading live catalog", workspaceLabel(state.activeWorkspace), null, null, true));
    return;
  }
  if (state.catalogError) {
    const panel = errorPanel(state.catalogError, { retryLabel: "Retry catalog", onRetry: refreshCatalog });
    if (state.preservedLayout?.workspaceId === state.activeWorkspace.id) {
      panel.append(element("p", { text: "Unsaved table positions remain in this browser and will be reapplied after the live catalog loads." }));
    }
    elements.catalogState.append(panel);
    return;
  }
  if (state.layoutError && !state.layoutConflict) {
    const panel = errorPanel(state.layoutError, { retryLabel: "Retry layout save", onRetry: saveLayout });
    const reload = element("button", { className: "ui-button compact", type: "button", text: isDesignWorkspace() ? "Reload saved design and layout" : "Reload live catalog and server layout" });
    reload.addEventListener("click", () => loadActiveWorkspace());
    panel.append(reload);
    elements.catalogState.append(panel);
    return;
  }
  if (state.catalog && !state.catalog.tables.length) {
    if (isDesignWorkspace()) {
      elements.catalogState.append(stateCard("+", "Start with a table", "Add the first columns to your design. Saving here leaves PostgreSQL unchanged.", "Create table", () => openDesignTableEditor()));
    } else {
      elements.catalogState.append(stateCard("0", "No live tables", `PostgreSQL reported no tables in ${state.catalog.namespace}.`, "Refresh catalog", refreshCatalog));
    }
  }
}

function renderConflict(error = null) {
  elements.conflictBanner.hidden = !state.layoutConflict;
  const connectionChanged = state.layoutConflictKind === "connection";
  elements.conflictMessage.replaceChildren(
    element("strong", { text: connectionChanged ? "Connection changed" : "Layout conflict" }),
    document.createTextNode(connectionChanged
      ? " Local table positions are preserved. Confirm before applying them to the connection's current target."
      : " Local table positions are preserved and saving has stopped."),
  );
  elements.applyConnectionLayoutButton.hidden = !connectionChanged;
  elements.conflictBanner.querySelector(".error-panel")?.remove();
  if (state.layoutConflict && error) {
    const details = errorPanel(error);
    elements.conflictBanner.insertBefore(details, elements.applyConnectionLayoutButton);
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
  updateFitAvailability();
  state.workspacesLoading = true;
  renderCatalogState();
  renderWorkspaces();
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

function navigateToImpactNode(node) {
  elements.dependencyImpactDialog.close();
  if (["table", "column", "key", "check", "index", "relationship", "trigger"].includes(node.kind) && node.tableName) {
    setLayer("tables", { historyMode: "push" });
    canvas.select(node.tableName, { notify: true });
    if (node.kind === "trigger") openDesignTriggerEditor(node.objectId, node.tableName);
    else authoring.editConstraint(node);
    return;
  }
  if (node.kind === "view") {
    const view = allViews(state.catalog).find(item => item.designId === node.objectId);
    if (view) {
      setLayer("views", { historyMode: null });
      selectView(view);
    }
    return;
  }
  if (node.kind === "routine") openDesignRoutineEditor(node.objectId);
  if (node.kind === "type") openDesignTypeEditor(node.objectId);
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

async function loadWorkspaces() {
  const request = workspaceListRequests.begin();
  state.workspacesLoading = true;
  state.workspacesError = null;
  renderWorkspaces();
  try {
    const workspaces = await api.listWorkspaces({ signal: request.signal });
    if (!request.isCurrent()) return;
    state.workspaces = workspaces;
    state.workspacesLoaded = true;
  } catch (error) {
    if (!request.isCurrent()) return;
    state.workspacesError = error;
    state.workspacesLoaded = false;
  } finally {
    const current = request.isCurrent();
    request.finish();
    if (current) {
      state.workspacesLoading = false;
      renderWorkspaces();
    }
  }
}

function openWorkspaces() {
  state.workspaceDialogGeneration += 1;
  closeDetailsMenus();
  renderWorkspaces();
  populateWorkspaceConnections();
  updateWorkspaceMode();
  openDialog(elements.workspacesDialog);
}

function populateWorkspaceConnections() {
  const selected = elements.workspaceConnection.value;
  replace(elements.workspaceConnection, element("option", { text: "Select a PostgreSQL connection", attrs: { value: "" } }));
  for (const connection of state.connections) elements.workspaceConnection.append(element("option", { text: `${connection.name} · ${connection.database}`, attrs: { value: connection.id } }));
  if (state.connections.some(connection => connection.id === selected)) elements.workspaceConnection.value = selected;
}

async function updateWorkspaceDatabase() {
  const request = workspaceNamespaceRequests.begin();
  elements.workspaceFormStatus.querySelector("[data-namespace-error]")?.remove();
  const connection = connectionById(elements.workspaceConnection.value);
  const targeted = elements.workspaceMode.value === "postgres";
  const profileName = byId("workspace-profile-name");
  profileName.textContent = connection?.name || "Select a PostgreSQL connection";
  elements.workspaceDatabase.textContent = connection ? connection.database : "Select a connection";
  workspaceNamespaceSelect.setOptions([]);
  workspaceNamespaceSelect.setValue("");
  elements.workspaceNamespace.disabled = !targeted || !connection;
  workspaceNamespaceSelect.root.querySelector("button").disabled = !targeted || !connection;
  elements.workspaceNamespace.placeholder = connection
    ? "Loading visible namespaces…"
    : "Select a connection first";
  try {
    if (!connection || !targeted) return;
    const result = await api.listConnectionNamespaces(connection.id, { signal: request.signal });
    if (!request.isCurrent()) return;
    const options = result.namespaces.map(namespace => ({
      value: namespace.name,
      label: namespace.name,
      group: namespace.system ? "System schemas" : "Available schemas",
      description: namespace.system ? "PostgreSQL system schema" : "Visible to this saved account",
    }));
    workspaceNamespaceSelect.setOptions(options);
    elements.workspaceNamespace.placeholder = options.length
      ? "Search visible namespaces"
      : "No visible namespaces";
    const preferred = options.find(option => option.value === "public") || options.find(option => option.group === "Available schemas");
    if (preferred) workspaceNamespaceSelect.setValue(preferred.value);
  } catch (error) {
    if (!request.isCurrent()) return;
    elements.workspaceNamespace.placeholder = "Namespaces unavailable";
    const panel = errorPanel(error);
    panel.dataset.namespaceError = "";
    replace(elements.workspaceFormStatus, panel);
  } finally {
    request.finish();
  }
}

function updateWorkspaceMode() {
  const mode = elements.workspaceMode.value;
  const targeted = mode === "postgres";
  for (const field of elements.workspaceTargetFields) field.hidden = !targeted;
  elements.workspaceNameField.hidden = targeted;
  elements.workspaceName.required = !targeted;
  elements.workspaceConnection.required = targeted;
  elements.workspaceNamespace.required = targeted;
  elements.workspaceFormCopy.textContent = targeted
    ? "Create an editable workspace from the selected PostgreSQL namespace. Reads and migrations use the permissions granted to this connection."
    : "Create an editable workspace that exists only in Schemii. It does not read from or write to PostgreSQL.";
  elements.createWorkspaceButton.textContent = mode === "postgres"
    ? "Open database schema"
    : "Create empty design";
  void updateWorkspaceDatabase();
}

function renderWorkspaces() {
  replace(elements.workspacesList);
  if (state.workspacesLoading) {
    elements.workspacesCount.textContent = "Loading workspaces";
    elements.workspacesList.append(stateCard("…", "Loading workspaces", "Waiting for the active workspaces API.", null, null, true));
    return;
  }
  if (state.workspacesError) {
    elements.workspacesCount.textContent = "Workspaces unavailable";
    elements.workspacesList.append(errorPanel(state.workspacesError, { retryLabel: "Retry", onRetry: loadWorkspaces }));
    return;
  }
  elements.workspacesCount.textContent = `${state.workspaces.length} ${state.workspaces.length === 1 ? "workspace" : "workspaces"}`;
  if (state.workspaceActionError) elements.workspacesList.append(errorPanel(state.workspaceActionError, { retryLabel: "Reload workspaces", onRetry: loadWorkspaces }));
  if (!state.workspaces.length) {
    elements.workspacesList.append(emptyPanel("WS", "No workspaces", "The active server returned an empty workspace list. Create one below."));
    return;
  }
  for (const workspace of state.workspaces) {
    const current = workspace.id === state.activeWorkspace?.id;
    const card = element("article", { className: `manager-card${current ? " current" : ""}` });
    const copy = element("div");
    copy.append(
      element("strong", { text: workspaceLabel(workspace) }),
      element("p", { text: workspaceTargetLabel(workspace) }),
      element("small", {
        text: workspace.importSummary
          ? `${workspace.importSummary.complete ? "Complete import" : `${workspace.importSummary.issues.length} import ${workspace.importSummary.issues.length === 1 ? "note" : "notes"}`} · revision ${workspace.revision} · updated ${formatTimestamp(workspace.updatedAt)}`
          : `revision ${workspace.revision} · updated ${formatTimestamp(workspace.updatedAt)}`,
      }),
    );
    const actions = element("div", { className: "manager-actions ui-action-group end wrap" });
    const open = element("button", { className: "ui-button compact", type: "button", text: current ? "Reload" : "Open" });
    open.addEventListener("click", async () => {
      if (await openWorkspace(workspace)) elements.workspacesDialog.close();
    });
    const remove = createIconButton({
      icon: "delete",
      label: `Delete ${workspaceLabel(workspace)}`,
      tooltip: "Delete workspace",
      className: "compact danger",
    });
    remove.addEventListener("click", () => confirmDeleteWorkspace(workspace));
    const rename = createIconButton({ icon: "edit", label: `Rename ${workspaceLabel(workspace)}`, tooltip: "Rename workspace", className: "compact" });
    rename.addEventListener("click", () => {
      const form = element("form", { className: "workspace-rename-form" });
      const input = element("input", { type: "text", attrs: { value: workspace.name, required: "", maxlength: 128, "aria-label": "Workspace name" } });
      const save = createIconButton({ icon: "save", label: "Save workspace name", className: "compact" });
      save.type = "submit";
      const cancel = createIconButton({ icon: "close", label: "Cancel rename", className: "compact" });
      cancel.addEventListener("click", renderWorkspaces);
      const status = element("div", { attrs: { role: "status" } });
      form.append(input, status);
      replace(copy, form);
      replace(actions, save, cancel);
      save.addEventListener("click", event => { event.preventDefault(); form.requestSubmit(); });
      form.addEventListener("submit", async event => {
        event.preventDefault();
        if (save.disabled) return;
        const name = input.value.trim();
        if (!name) { input.setCustomValidity("Enter a workspace name."); input.reportValidity(); return; }
        save.disabled = cancel.disabled = true;
        try {
          const updated = await api.renameWorkspace(workspace.id, { name, expectedRevision: workspace.revision });
          state.workspaces = state.workspaces.map(item => item.id === updated.id ? updated : item);
          if (state.activeWorkspace?.id === updated.id) { state.activeWorkspace = updated; updateHeader(); }
          state.workspaceActionError = null;
          renderWorkspaces();
          showToast("Workspace renamed. PostgreSQL was not changed.");
        } catch (error) {
          replace(status, errorPanel(error, { retryLabel: "Reload workspaces", onRetry: loadWorkspaces }));
        } finally { save.disabled = cancel.disabled = false; }
      });
      input.addEventListener("input", () => input.setCustomValidity(""));
      input.focus();
      input.select();
    });
    actions.append(open, rename, remove);
    card.append(copy);
    if (workspace.importSummary?.issues?.length) {
      const review = element("details", { className: "workspace-import-review" });
      review.append(element("summary", {
        text: `Review ${workspace.importSummary.issues.length} import ${workspace.importSummary.issues.length === 1 ? "note" : "notes"}`,
      }));
      const list = element("ul");
      for (const issue of workspace.importSummary.issues) {
        const item = element("li");
        item.append(
          element("strong", { text: issue.objectName }),
          element("span", { text: issue.reason }),
        );
        list.append(item);
      }
      review.append(list);
      card.append(review);
    }
    card.append(actions);
    elements.workspacesList.append(card);
  }
}

async function submitWorkspace(event) {
  event.preventDefault();
  if (state.workspaceSubmitting) return;
  const mode = elements.workspaceMode.value;
  const targeted = mode === "postgres";
  const connection = connectionById(elements.workspaceConnection.value);
  const name = elements.workspaceName.value.trim();
  const namespace = elements.workspaceNamespace.value;
  if (!targeted && !name) {
    replace(elements.workspaceFormStatus, element("span", { text: "Enter a workspace name." }));
    return;
  }
  if (targeted && !connection) {
    replace(elements.workspaceFormStatus, element("span", { text: "Select a connection returned by the active API." }));
    return;
  }
  state.workspaceSubmitting = true;
  const dialogGeneration = state.workspaceDialogGeneration;
  elements.createWorkspaceButton.disabled = true;
  replace(elements.workspaceFormStatus, element("span", {
    text: mode === "postgres"
      ? "Opening your saved design or importing PostgreSQL once…"
      : targeted
        ? "Creating and validating the workspace target…"
        : "Creating the local schema design…",
  }));
  try {
    if (!await flushLayoutBeforeTransition()) {
      replace(elements.workspaceFormStatus, element("span", { text: "The current layout must be saved or reloaded before opening another workspace." }));
      return;
    }
    if (dialogGeneration !== state.workspaceDialogGeneration) return;
    const target = targeted ? { connectionId: connection.id, namespace } : { name };
    const postgresResult = mode === "postgres" ? await api.openPostgresWorkspace(target) : null;
    const workspace = postgresResult?.workspace || await api.createWorkspace(target);
    const existingIndex = state.workspaces.findIndex(item => item.id === workspace.id);
    if (existingIndex >= 0) state.workspaces.splice(existingIndex, 1, workspace);
    else state.workspaces.push(workspace);
    state.workspaceActionError = null;
    renderWorkspaces();
    if (dialogGeneration === state.workspaceDialogGeneration) {
      workspaceNamespaceSelect.setValue("");
      elements.workspaceName.value = "";
      replace(elements.workspaceFormStatus);
      const opened = await openWorkspace(workspace);
      if (opened && dialogGeneration === state.workspaceDialogGeneration && elements.workspacesDialog.open) elements.workspacesDialog.close();
      if (opened && postgresResult?.created) {
        const summary = workspace.importSummary;
        const tables = summary?.importedObjects?.tables ?? 0;
        const notes = summary?.issues?.length ?? 0;
        showToast(`Imported ${tables} ${tables === 1 ? "table" : "tables"} into a new workspace${notes ? ` · ${notes} ${notes === 1 ? "note" : "notes"}` : ""}.`);
      } else if (opened && postgresResult) showToast("Opened your saved design for this PostgreSQL account and schema.");
    } else showToast("Workspace created by the active server.");
  } catch (error) {
    if (dialogGeneration === state.workspaceDialogGeneration) replace(elements.workspaceFormStatus, errorPanel(error));
    else errorToast(error);
  } finally {
    state.workspaceSubmitting = false;
    elements.createWorkspaceButton.disabled = false;
  }
}

async function deleteWorkspaceRecord(workspace) {
  await api.deleteWorkspace(workspace.id, workspace.revision);
  state.workspaces = state.workspaces.filter(item => item.id !== workspace.id);
  if (state.preservedLayout?.workspaceId === workspace.id) state.preservedLayout = null;
  state.workspaceActionError = null;
  if (state.activeWorkspace?.id === workspace.id) clearActiveWorkspace();
  renderWorkspaces();
}

function confirmDeleteWorkspace(workspace) {
  askConfirmation({
    title: "Delete workspace",
    message: `Delete “${workspaceLabel(workspace)}” and its saved design, history, baseline, and layout from Schemii? PostgreSQL schemas and data will not be changed.`,
    label: "Delete workspace",
    callback: async () => {
      try {
        await deleteWorkspaceRecord(workspace);
        showToast("Workspace deleted by the active server.");
      } catch (error) {
        state.workspaceActionError = error;
        renderWorkspaces();
        errorToast(error);
      }
    },
  });
}

function clearActiveWorkspace({ historyMode = "replace" } = {}) {
  designEditors.discardDrafts();
  const workspaceId = state.activeWorkspace?.id;
  persistCanvasView();
  workspaceOperations.invalidate();
  viewAnalysis.clear();
  resetLayoutSaveState();
  state.columnOrderModes.clear();
  state.catalogError = null;
  state.catalogLoading = false;
  state.layoutConflict = false;
  state.layoutConflictKind = null;
  if (state.preservedLayout?.workspaceId === workspaceId) state.preservedLayout = null;
  authoring.cancelColumnAuthoring();
  commitWorkspaceState({
    activeWorkspace: null,
    design: null,
    designLayout: null,
    designHistory: null,
    catalog: null,
    databaseCatalog: null,
    selectedTableId: null,
    selectedViewId: null,
  });
  syncWorkspaceNavigation(historyMode);
}

function resetLayoutSaveState() {
  window.clearTimeout(state.layoutTimer);
  state.layoutSaveGeneration += 1;
  state.layoutSaving = false;
  state.layoutSavePromise = null;
  state.layoutDirty = false;
  state.layoutError = null;
}

function invalidateActiveCatalog({ preservePendingLayout = false, expectedConnectionRevision = null } = {}) {
  if (preservePendingLayout && state.activeWorkspace && state.catalog
      && (state.layoutDirty || state.layoutSaving || state.layoutError || state.layoutConflict)) {
    state.preservedLayout = {
      workspaceId: state.activeWorkspace.id,
      expectedRevision: state.activeWorkspace.revision,
      expectedConnectionRevision,
      hadConflict: state.layoutConflict,
      hadConflictKind: state.layoutConflictKind,
      positions: canvas.getPositions(),
      columnOrders: structuredClone(state.activeWorkspace.columnOrders || []),
    };
  }
  workspaceOperations.invalidate();
  viewAnalysis.clear();
  resetLayoutSaveState();
  state.columnOrderModes.clear();
  state.catalogError = null;
  state.catalogLoading = false;
  state.layoutConflict = false;
  state.layoutConflictKind = null;
  authoring.cancelColumnAuthoring();
  commitWorkspaceState({
    design: null,
    designLayout: null,
    designHistory: null,
    catalog: null,
    databaseCatalog: null,
    selectedTableId: null,
    selectedViewId: null,
  });
}

async function openWorkspace(workspace, { historyMode = "push", navigationRequest = null } = {}) {
  const request = navigationRequest || workspaceNavigation.begin();
  try {
    if (!await flushLayoutBeforeTransition() || !request.isCurrent()) return false;
    if (!await designEditors.requestDiscardDrafts() || !request.isCurrent()) return false;
    persistCanvasView();
    workspaceOperations.invalidate();
    viewAnalysis.clear();
    resetLayoutSaveState();
    state.columnOrderModes.clear();
    state.catalogError = null;
    state.layoutConflict = false;
    state.layoutConflictKind = null;
    authoring.cancelColumnAuthoring();
    commitWorkspaceState({
      activeWorkspace: workspace,
      design: null,
      designLayout: null,
      designHistory: null,
      catalog: null,
      databaseCatalog: null,
      selectedTableId: null,
      selectedViewId: null,
    });
    syncWorkspaceNavigation(historyMode);
    await loadActiveWorkspace({ clearConflictOnSuccess: true });
    if (!request.isCurrent() || state.activeWorkspace?.id !== workspace.id) return false;
    if (state.catalog) restoreCanvasView(workspace.id);
    return true;
  } finally {
    if (!navigationRequest) request.finish();
  }
}

async function loadActiveWorkspace(options = {}) {
  return loadActiveDesign(options);
}

async function loadActiveDesign({ clearConflictOnSuccess = false } = {}) {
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
    state.layoutError = null;
    state.layoutDirty = false;
    if (clearConflictOnSuccess) {
      state.layoutConflict = false;
      state.layoutConflictKind = null;
    }
    commitWorkspaceState({ design, designLayout: layout, designHistory: history, databaseCatalog: null }, {
      canvasPositions: designPositions(design, layout),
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

async function loadActiveCatalog({ clearConflictOnSuccess = false } = {}) {
  if (!state.activeWorkspace) return;
  const workspaceId = state.activeWorkspace.id;
  const request = workspaceOperations.beginRead();
  state.catalogLoading = true;
  canvas.setInteractive(false);
  state.catalogError = null;
  renderCatalogState();
  updateHeader();
  try {
    const response = await api.getCatalog(workspaceId, { signal: request.signal });
    if (!request.isCurrent() || state.activeWorkspace?.id !== workspaceId) return;
    const preservedLayout = state.preservedLayout?.workspaceId === workspaceId
      ? state.preservedLayout
      : null;
    const activeWorkspace = preservedLayout
      ? { ...response.workspace, columnOrders: preservedLayout.columnOrders }
      : response.workspace;
    state.workspaces = state.workspaces.map(workspace => (
      workspace.id === response.workspace.id ? activeWorkspace : workspace
    ));
    synchronizeColumnOrderModes(response.catalog, activeWorkspace);
    const catalog = applyColumnDisplayOrders(
      response.catalog,
      activeWorkspace.columnOrders,
      state.columnOrderModes,
    );
    state.catalogError = null;
    state.layoutError = null;
    state.layoutDirty = Boolean(preservedLayout);
    const workspaceRevisionChanged = Boolean(preservedLayout
      && preservedLayout.expectedRevision !== response.workspace.revision);
    const currentConnectionRevision = connectionById(response.workspace.connectionId)?.revision;
    const connectionRevisionChanged = Boolean(preservedLayout
      && preservedLayout.expectedConnectionRevision !== null
      && preservedLayout.expectedConnectionRevision !== currentConnectionRevision);
    const preservedLayoutConflict = Boolean(preservedLayout
      && (preservedLayout.hadConflict || workspaceRevisionChanged || connectionRevisionChanged));
    if (clearConflictOnSuccess && !preservedLayoutConflict) {
      state.layoutConflict = false;
      state.layoutConflictKind = null;
    }
    if (preservedLayoutConflict) {
      state.layoutConflict = true;
      state.layoutConflictKind = workspaceRevisionChanged || preservedLayout.hadConflictKind === "workspace"
        ? "workspace"
        : "connection";
    }
    commitWorkspaceState({ activeWorkspace, databaseCatalog: response.catalog, catalog }, {
      canvasPositions: preservedLayout?.positions || response.positions,
    });
    if (preservedLayout) {
      state.preservedLayout = null;
      state.layoutVersion += 1;
      if (!preservedLayoutConflict) state.layoutTimer = window.setTimeout(saveLayout, 550);
    }
    renderWorkspaces();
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
  if (state.layoutConflict) {
    showToast("Use “Reload server layout” to resolve the layout conflict explicitly.", { error: true });
    return;
  }
  if (state.layoutSaving || state.layoutDirty) {
    showToast("Wait for the pending layout save before refreshing the catalog.");
    return;
  }
  await loadActiveWorkspace();
}

function reloadConflict() {
  if (!state.activeWorkspace || !state.layoutConflict || state.catalogLoading) return;
  loadActiveWorkspace({ clearConflictOnSuccess: true });
}

function synchronizeColumnOrderModes(databaseCatalog = state.databaseCatalog, workspace = state.activeWorkspace) {
  if (!databaseCatalog) {
    state.columnOrderModes.clear();
    return;
  }
  const customTables = new Set(
    (workspace?.columnOrders || []).map(order => order.name),
  );
  const next = new Map();
  for (const table of databaseCatalog.tables) {
    next.set(
      table.name,
      state.columnOrderModes.get(table.name)
        || (customTables.has(table.name) ? "custom" : "database"),
    );
  }
  state.columnOrderModes = next;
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
  positionsChanged();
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
  positionsChanged();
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
    onPreviewRows: !desired && table ? () => openTableRowPreview(table) : null,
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

function positionsChanged() {
  if (!state.activeWorkspace || !state.catalog || state.catalogLoading) return;
  state.layoutDirty = true;
  state.layoutError = null;
  state.layoutVersion += 1;
  renderCatalogState();
  if (state.layoutConflict) return;
  window.clearTimeout(state.layoutTimer);
  state.layoutTimer = window.setTimeout(saveLayout, 550);
}

async function saveLayout() {
  window.clearTimeout(state.layoutTimer);
  if (!state.layoutDirty || state.layoutSaving || state.layoutConflict || !state.activeWorkspace || !state.catalog) return;
  const workspaceId = state.activeWorkspace.id;
  const designWorkspace = isDesignWorkspace();
  const connection = designWorkspace ? null : connectionById(state.activeWorkspace.connectionId);
  if (!designWorkspace && !connection) {
    state.layoutError = new Error("The workspace connection is unavailable. Reload connections before saving this layout");
    renderCatalogState();
    return;
  }
  if (designWorkspace && (!state.design || !state.designLayout)) {
    state.layoutError = new Error("The saved design layout is unavailable. Refresh the design before saving positions");
    renderCatalogState();
    return;
  }
  const version = state.layoutVersion;
  const saveGeneration = state.layoutSaveGeneration;
  const positions = canvas.getPositions();
  state.layoutSaving = true;
  state.layoutError = null;
  renderCatalogState();
  updateHeader();
  const savePromise = designWorkspace
    ? api.replaceDesignLayout(workspaceId, {
      expectedLayoutRevision: state.designLayout.revision,
      expectedDesignRevision: state.design.revision,
      content: designLayoutContent(state.design, positions, state.designLayout.content.objects),
    })
    : api.updateLayout(workspaceId, {
      expectedRevision: state.activeWorkspace.revision,
      expectedConnectionRevision: connection.revision,
      tables: positions,
      columnOrders: state.activeWorkspace.columnOrders || [],
    });
  state.layoutSavePromise = savePromise;
  try {
    const result = await savePromise;
    if (saveGeneration !== state.layoutSaveGeneration || state.activeWorkspace?.id !== workspaceId) return;
    if (designWorkspace) {
      commitWorkspaceState({ designLayout: result }, { render: false, canvas: false });
    } else {
      commitWorkspaceState({ activeWorkspace: result }, { render: false, canvas: false });
      state.workspaces = state.workspaces.map(item => item.id === result.id ? result : item);
      renderWorkspaces();
    }
    state.layoutDirty = state.layoutVersion !== version;
    state.layoutError = null;
  } catch (error) {
    if (saveGeneration !== state.layoutSaveGeneration || state.activeWorkspace?.id !== workspaceId) return;
    state.layoutDirty = true;
    state.layoutError = error;
    if (error instanceof ApiError && error.status === 409 && error.code === "design_layout_conflict") {
      state.layoutConflict = true;
      state.layoutConflictKind = "design";
      state.layoutError = null;
      renderConflict(error);
    } else if (error instanceof ApiError && error.status === 409 && error.code === "workspace_conflict") {
      state.layoutConflict = true;
      state.layoutConflictKind = "workspace";
      state.layoutError = null;
      renderConflict(error);
    } else if (error instanceof ApiError && error.status === 409 && error.code === "connection_conflict") {
      state.layoutConflict = true;
      state.layoutConflictKind = "connection";
      state.layoutError = null;
      renderConflict(error);
      await loadConnections();
    }
  } finally {
    if (saveGeneration === state.layoutSaveGeneration && state.activeWorkspace?.id === workspaceId) {
      state.layoutSaving = false;
      if (state.layoutSavePromise === savePromise) state.layoutSavePromise = null;
      renderCatalogState();
      updateHeader();
      if (state.layoutDirty && !state.layoutConflict && !state.layoutError) {
        state.layoutTimer = window.setTimeout(saveLayout, 250);
      }
    }
  }
}

function applyLayoutToCurrentConnection() {
  if (state.catalogLoading || !state.layoutConflict || state.layoutConflictKind !== "connection") return;
  state.layoutConflict = false;
  state.layoutConflictKind = null;
  state.layoutDirty = true;
  state.layoutError = null;
  renderConflict();
  renderCatalogState();
  updateHeader();
  saveLayout();
}

async function flushLayoutBeforeTransition() {
  window.clearTimeout(state.layoutTimer);
  if (state.layoutConflict) {
    showToast("Resolve the layout conflict before leaving this workspace.", { error: true });
    return false;
  }
  if (state.layoutDirty && !state.layoutSaving) await saveLayout();
  if (state.layoutSavePromise) await state.layoutSavePromise.catch(() => null);
  if (state.layoutDirty || state.layoutSaving || state.layoutError) {
    showToast("The current layout could not be saved. Retry or reload it before leaving this workspace.", { error: true });
    return false;
  }
  return true;
}

async function saveLayoutImmediately() {
  if (!state.activeWorkspace || !state.catalog || state.catalogLoading || state.layoutConflict) return;
  window.clearTimeout(state.layoutTimer);
  state.layoutDirty = true;
  state.layoutError = null;
  state.layoutVersion += 1;
  await saveLayout();
  if (!state.layoutDirty && !state.layoutError && !state.layoutConflict) showToast("Layout saved.");
}

function renderCatalogSurfaces() {
  renderCatalogStats(elements.catalogStats, state.catalog);
  const selectedTable = currentCatalogTable();
  renderActiveInspector(selectedTable);
  if (selectedTable) {
    if (!inspectorPane.available) inspectorPane.reveal();
  } else inspectorPane.setAvailable(false, { reset: true });
  updateDesignControls();
  if (state.activeLayer === "views") renderViews();
  else {
    replace(elements.viewsList);
    renderViewDetail(elements.viewDetail, null);
  }
  if (elements.functionsDialog.open) renderFunctionsBrowser();
  else {
    replace(elements.functionsList);
    const source = state.catalog?.source === "design" ? "designed" : "live";
    elements.functionsCount.textContent = state.catalog ? `${state.catalog.functions.length} ${source} · open to browse` : "No catalog loaded";
  }
  if (elements.typesDialog.open) renderTypesBrowser();
  else {
    replace(elements.typesList);
    elements.typesCount.textContent = state.catalog?.source === "design"
      ? `${state.catalog.types.length} designed · open to browse`
      : "Open a local or imported design";
  }
  if (elements.objectsDialog.open) renderObjectsBrowser();
  else {
    replace(elements.objectsList);
    updateObjectViewAnalysis = () => {};
    elements.objectsCount.textContent = state.catalog ? "Open to browse live objects" : "No catalog loaded";
  }
  renderSqlTarget();
}

function selectView(view, { historyMode = "push" } = {}) {
  commitWorkspaceState({ selectedViewId: catalogViewId(view) }, { render: false, canvas: false });
  state.selectedViewOutputOrdinal = null;
  renderViews();
  syncWorkspaceNavigation(historyMode);
}

function renderViews() {
  const desired = state.catalog?.source === "design";
  const view = currentCatalogView();
  elements.viewsSourceLabel.textContent = desired ? "Desired schema" : "Live PostgreSQL";
  elements.createViewButton.hidden = !desired;
  renderViewsList(elements.viewsList, {
    catalog: state.catalog,
    query: elements.viewsSearch.value,
    filter: state.viewFilter,
    selectedName: view?.name || null,
    onSelect: selectView,
  });
  renderSelectedViewDetail();
  updateDesignControls();
}

function renderSelectedViewDetail() {
  const desired = state.catalog?.source === "design";
  const view = currentCatalogView();
  if (!desired) {
    delete elements.viewDetail.dataset.analysisKey;
    if (!view) {
      renderDesignViewStory(elements.viewDetail, { view: null, live: true });
      return;
    }
    const key = `${state.activeWorkspace?.id || ""}:${state.catalog?.fingerprint || ""}:${view.catalogKind}:${view.name}`;
    if (state.liveViewLineageKey !== key && !state.liveViewLineageLoading) {
      queueMicrotask(() => loadLiveViewLineage(view, key));
    }
    renderDesignViewStory(elements.viewDetail, {
      view,
      live: true,
      analysis: state.liveViewLineageKey === key ? state.liveViewLineage?.analysis : null,
      loading: state.liveViewLineageLoading,
      error: state.liveViewLineageKey === key ? state.liveViewLineageError : null,
      selectedOutputOrdinal: state.selectedViewOutputOrdinal,
      onSelectOutput: output => {
        state.selectedViewOutputOrdinal = output.ordinal;
        renderSelectedViewDetail();
      },
      onRetry: () => loadLiveViewLineage(view, key, { force: true }),
    });
    return;
  }
  if (!view) {
    delete elements.viewDetail.dataset.analysisKey;
    renderDesignViewStory(elements.viewDetail, { view: null });
    return;
  }
  const context = desiredViewAnalysisContext(view);
  const analysisState = viewAnalysis.snapshot(context);
  const selectedState = context && analysisState.key === context.key
    ? analysisState
    : { status: "idle", analysis: null, error: null };
  if (
    selectedState.status === "loading"
    && selectedState.analysis
    && elements.viewDetail.dataset.analysisKey === context.key
  ) {
    let status = elements.viewDetail.querySelector(".query-story-refreshing");
    if (!status) {
      status = element("span", {
        className: "query-story-refreshing",
        text: "Refreshing analysis…",
        attrs: { role: "status" },
      });
      elements.viewDetail.querySelector(".query-story-actions")?.prepend(status);
    }
    return;
  }
  renderDesignViewStory(elements.viewDetail, {
    view,
    analysis: selectedState.analysis,
    loading: selectedState.status === "loading",
    error: selectedState.error,
    selectedOutputOrdinal: state.selectedViewOutputOrdinal,
    onSelectOutput: output => {
      state.selectedViewOutputOrdinal = output.ordinal;
      renderSelectedViewDetail();
    },
    onEdit: () => openDesignViewEditor(view.designId),
    onDelete: () => confirmDeleteDesignView(view.designId),
    onRetry: () => syncViewAnalysisSelection({ force: true }),
  });
  if (context) elements.viewDetail.dataset.analysisKey = context.key;
  else delete elements.viewDetail.dataset.analysisKey;
}

function selectedDesignView() {
  if (!isDesignWorkspace() || !state.design || !state.selectedViewId) return null;
  return state.design.content.views.find(view => view.id === state.selectedViewId) || null;
}

async function findLiveRelation(name, kind = null) {
  return relationDataSource.resolve(name, kind);
}

async function loadLiveViewLineage(view, key, { force = false } = {}) {
  if (!state.activeWorkspace?.connectionId || (!force && state.liveViewLineageLoading)) return;
  state.liveViewLineageLoading = true;
  state.liveViewLineageKey = key;
  state.liveViewLineageError = null;
  renderSelectedViewDetail();
  try {
    const relation = await findLiveRelation(view.name, view.catalogKind);
    if (!relation) throw new Error("The selected view is no longer present in PostgreSQL.");
    const lineage = await api.getRelationLineage(state.activeWorkspace.id, relation.ref);
    if (state.liveViewLineageKey === key) state.liveViewLineage = lineage;
  } catch (error) {
    if (state.liveViewLineageKey === key) state.liveViewLineageError = error;
  } finally {
    if (state.liveViewLineageKey === key) {
      state.liveViewLineageLoading = false;
      renderSelectedViewDetail();
    }
  }
}

function renderTypesBrowser() {
  const desired = state.catalog?.source === "design";
  elements.createTypeButton.hidden = !desired;
  const result = renderTypes(
    elements.typesList,
    state.catalog,
    elements.typesSearch.value,
    state.typeFilter,
    {
      onEdit: desired ? designType => {
        elements.typesDialog.close();
        openDesignTypeEditor(designType.designId);
      } : null,
      onDelete: desired ? designType => {
        elements.typesDialog.close();
        confirmDeleteDesignType(designType.designId);
      } : null,
    },
  );
  elements.typesCount.textContent = state.catalog
    ? `${result.shown} shown · ${result.matching} matching · ${result.total} designed`
    : "No design loaded";
}

function renderFunctionsBrowser() {
  const desired = state.catalog?.source === "design";
  elements.functionsSource.textContent = desired ? "Desired schema" : "Live PostgreSQL catalog";
  elements.functionsCopy.textContent = desired
    ? "Create and inspect source-first routines. Every displayed contract is derived from its saved PostgreSQL statement."
    : "Definitions are read-only and come from the open workspace catalog.";
  elements.createFunctionButton.hidden = !desired;
  const result = renderFunctions(elements.functionsList, state.catalog, elements.functionsSearch.value, {
    onEdit: desired ? routine => {
      elements.functionsDialog.close();
      openDesignRoutineEditor(routine.designId);
    } : null,
    onDelete: desired ? routine => {
      elements.functionsDialog.close();
      confirmDeleteDesignRoutine(routine.designId);
    } : null,
  });
  const source = desired ? "designed" : "live";
  elements.functionsCount.textContent = state.catalog ? `${result.shown} shown · ${result.matching} matching · ${state.catalog.functions.length} ${source}` : "No catalog loaded";
}

function renderObjectsBrowser() {
  const desired = state.catalog?.source === "design";
  elements.objectsSource.textContent = desired ? "Desired schema" : "Live PostgreSQL catalog";
  elements.objectsCopy.textContent = desired
    ? "Search types, relations, constraints, routines, and source-derived triggers from the same desired schema used by the canvas."
    : "Search live tables and views, open their existing inspector or query story, or preview a bounded page of rows.";
  elements.createTriggerButton.hidden = !desired;
  elements.reviewMigrationButton.disabled = !migrationReview.available()
    || state.catalogLoading
    || state.designSubmitting
    || state.historySubmitting
    || tableEditor.hasDraft;
  if (!desired) {
    updateObjectViewAnalysis = () => {};
    const result = renderRelationBrowser(elements.objectsList, {
      response: state.liveRelations,
      loading: state.liveRelationsLoading,
      error: state.liveRelationsError,
      onOpen: openLiveRelation,
      onPreview: openRelationPreview,
    });
    elements.objectsCount.textContent = state.catalog ? `${result.shown} live relations` : "No catalog loaded";
    return;
  }
  const result = renderObjects(elements.objectsList, state.catalog, elements.objectsSearch.value, object => {
    if (object.target === "table") {
      elements.objectsDialog.close();
      setLayer("tables", { historyMode: null });
      canvas.focusTable(object.table);
    } else if (object.target === "view") {
      elements.objectsDialog.close();
      setLayer("views", { historyMode: null });
      selectView(object.view);
    } else if (object.target === "trigger") {
      elements.objectsDialog.close();
      openDesignTriggerEditor(object.trigger.designId);
    } else if (object.target === "type") {
      elements.objectsDialog.close();
      openDesignTypeEditor(object.designType.designId);
    } else {
      elements.objectsDialog.close();
      renderFunctionsBrowser();
      openDialog(elements.functionsDialog);
    }
  }, {
    getViewAnalysis: view => viewAnalysis.summary(desiredViewAnalysisContext(view)),
    onAnalyzeView: view => { void viewAnalysis.ensure(desiredViewAnalysisContext(view)); },
    onRetryViewAnalysis: view => {
      void viewAnalysis.ensure(desiredViewAnalysisContext(view), { force: true, notify: true });
    },
  });
  updateObjectViewAnalysis = result.updateViewAnalysis;
  elements.objectsCount.textContent = state.catalog ? `${result.shown} shown · ${result.matching} matching` : "No catalog loaded";
}

async function loadLiveRelations({ force = false } = {}) {
  if (!state.activeWorkspace?.connectionId || state.catalog?.source === "design") return;
  if (state.liveRelationsLoading && !force) return;
  const generation = ++state.liveRelationsGeneration;
  state.liveRelationsLoading = true;
  state.liveRelationsError = null;
  renderObjectsBrowser();
  try {
    const response = await api.listRelations(state.activeWorkspace.id, {
      search: elements.objectsSearch.value.trim(),
      pageSize: 250,
    });
    if (generation === state.liveRelationsGeneration) state.liveRelations = response;
  } catch (error) {
    if (generation === state.liveRelationsGeneration) state.liveRelationsError = error;
  } finally {
    if (generation === state.liveRelationsGeneration) {
      state.liveRelationsLoading = false;
      renderObjectsBrowser();
    }
  }
}

function openLiveRelation(relation) {
  elements.objectsDialog.close();
  if (relation.kind === "view" || relation.kind === "materialized_view") {
    const view = allViews(state.catalog).find(item => item.name === relation.name && item.catalogKind === relation.kind);
    if (view) {
      setLayer("views", { historyMode: null });
      selectView(view);
    }
    return;
  }
  setLayer("tables", { historyMode: null });
  canvas.focusTable(relation.name);
}

async function openRelationPreview(relation, { page: initialPage = null } = {}) {
  if (!state.activeWorkspace?.connectionId) return;
  if (elements.objectsDialog.open) elements.objectsDialog.close();
  state.relationPreviewGeneration += 1;
  state.relationPreview = { relation, page: initialPage };
  state.relationPreviewLoading = false;
  state.relationPreviewError = null;
  state.relationPreviewPagingError = null;
  elements.relationPreviewTitle.textContent = `${relation.name} rows`;
  elements.relationPreviewCopy.textContent = "Read-only, bounded live PostgreSQL data. Values can change between pages.";
  renderRelationRows(elements.relationPreviewBody, initialPage ? { page: initialPage } : { loading: true });
  elements.relationPreviewStatus.textContent = pagedRowsStatus(initialPage);
  openDialog(elements.relationPreviewDialog);
  if (!initialPage) await loadRelationPreviewRows();
}

async function loadRelationPreviewRows() {
  const current = state.relationPreview;
  if (!current || state.relationPreviewLoading) return;
  const previousPage = current.page;
  const paging = Boolean(previousPage);
  if (paging && !previousPage.nextCursor) return;
  const generation = ++state.relationPreviewGeneration;
  state.relationPreviewLoading = true;
  if (!paging) state.relationPreviewError = null;
  state.relationPreviewPagingError = null;
  elements.relationPreviewStatus.textContent = pagedRowsStatus(previousPage, { loading: paging });
  if (!paging) renderRelationRows(elements.relationPreviewBody, { loading: true });
  let appended = false;
  try {
    const page = await relationDataSource.page(current.relation, {
      cursor: previousPage?.nextCursor || null,
      pageSize: 100,
    });
    if (generation !== state.relationPreviewGeneration) return;
    if (paging) {
      const viewport = elements.relationPreviewBody.querySelector(".relation-preview-viewport");
      const merged = appendDataGridPage(viewport, previousPage, page);
      state.relationPreview.page = merged.page;
      appended = merged.appended;
    } else state.relationPreview.page = page;
  } catch (error) {
    if (generation === state.relationPreviewGeneration) {
      if (paging) {
        state.relationPreviewPagingError = error;
        errorToast(error);
      } else state.relationPreviewError = error;
    }
  } finally {
    if (generation === state.relationPreviewGeneration) {
      state.relationPreviewLoading = false;
      if (!paging || (!appended && !state.relationPreviewPagingError)) {
        renderRelationRows(elements.relationPreviewBody, {
          page: state.relationPreview?.page,
          error: state.relationPreviewError,
        });
      }
      elements.relationPreviewStatus.textContent = pagedRowsStatus(state.relationPreview?.page, {
        pagingError: state.relationPreviewPagingError,
      });
    }
  }
}

async function openTableRowPreview(table) {
  try {
    const relation = await findLiveRelation(table.name, table.kind);
    if (!relation) throw new Error("The selected table is no longer present in PostgreSQL.");
    await openRelationPreview(relation);
  } catch (error) {
    showToast(error.message || "The row preview could not be opened.", { error: true });
  }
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

function openDesignTableEditor(tableId = null) {
  if (!isDesignWorkspace() || !state.design || state.catalogLoading) return;
  authoring.cancelColumnAuthoring();
  const table = tableId ? state.design.content.tables.find(item => item.id === tableId) : null;
  if (tableId && !table) {
    showToast("The selected table is no longer in this design.", { error: true });
    return;
  }
  if (table) {
    canvas.select(table.id, { focus: true, notify: true });
    inspectorPane.reveal();
    elements.inspectorTableName.focus();
    return;
  }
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

function conflictPanel(error) {
  const conflict = error instanceof ApiError && error.code === "design_conflict";
  return errorPanel(error, {
    retryLabel: conflict ? "Reload design" : null,
    onRetry: conflict ? () => loadActiveDesign({ clearConflictOnSuccess: true }) : null,
  });
}

async function replaceActiveDesign(content, {
  selectedTableId = state.selectedTableId,
  selectedViewId = state.selectedViewId,
  historyGroupId = null,
  revealChanges = false,
} = {}) {
  const workspaceId = state.activeWorkspace.id;
  const beforeContent = state.design?.content || {};
  const operation = beginWorkspaceMutation();
  try {
    await api.replaceDesign(workspaceId, {
      expectedDesignRevision: state.design.revision,
      content,
      ...(historyGroupId ? { historyGroupId } : {}),
    }, { signal: operation.signal });
    if (!operation.isCurrent() || state.activeWorkspace?.id !== workspaceId) return null;
    const { design, layout, history } = await api.getDesignSnapshot(workspaceId, {
      signal: operation.signal,
    });
    if (!operation.isCurrent() || state.activeWorkspace?.id !== workspaceId) return null;
    const targets = designChangeTargets(beforeContent, design.content);
    const prepared = await prepareDesignChangeTransition(targets, { reveal: revealChanges });
    if (!operation.isCurrent() || state.activeWorkspace?.id !== workspaceId) {
      changeTransitions.restore(prepared);
      return null;
    }
    state.catalogError = null;
    state.layoutError = null;
    commitWorkspaceState({
      design,
      designLayout: layout,
      designHistory: history,
      selectedTableId,
      selectedViewId,
    }, { canvasPositions: designPositions(design, layout) });
    completeDesignChangeTransition(targets, prepared, { reveal: revealChanges });
    return design;
  } finally {
    operation.finish();
  }
}

function applyDesignHistoryMutation(mutation, { cue = true, render = true } = {}) {
  const beforeContent = state.design?.content || {};
  if (!render) {
    commitWorkspaceState({
      design: mutation.design,
      designLayout: mutation.layout,
      designHistory: mutation.history,
      catalog: state.catalog,
    }, {
      render: false,
      canvasMode: "positions",
      canvasPositions: designPositions(mutation.design, mutation.layout),
    });
    // The optimistic preview keeps its mounted controls. Confirm only its metadata.
    tableEditor.syncRevision();
    return;
  }
  authoring.cancelColumnAuthoring();
  commitWorkspaceState({
    design: mutation.design,
    designLayout: mutation.layout,
    designHistory: mutation.history,
  }, { canvasPositions: designPositions(mutation.design, mutation.layout) });
  if (cue) showDesignChanges(beforeContent, mutation.design.content);
}

async function applyDesignHistoryPreview(delta, { isCurrent = () => true, mutation = null } = {}) {
  const beforeContent = state.design.content;
  const afterContent = mutation?.design.content || applyJsonDelta(state.design.content, delta);
  const targets = designChangeTargets(beforeContent, afterContent);
  const prepared = await prepareDesignChangeTransition(targets, { reveal: true });
  if (!isCurrent()) {
    changeTransitions.restore(prepared);
    return { presentation: null };
  }
  const design = mutation?.design || {
    ...state.design,
    content: afterContent,
  };
  commitWorkspaceState({ design }, {
    canvasPositions: designPositions(design, state.designLayout),
    render: false,
  });
  const revealTarget = designChangeRevealTarget(targets, "after");
  const focusedView = revealTarget?.scope === "views"
    ? focusChangedViewState(revealTarget)
    : null;
  // History can restore a view whose prior analysis has been evicted. Assemble
  // its detail before replacing the mounted surface, just as a cache hit would.
  if (focusedView) await syncViewAnalysisSelection();
  if (!isCurrent()) return { presentation: null };
  authoring.cancelColumnAuthoring();
  renderCatalogSurfaces();
  renderCatalogState();
  const presentation = designChangePresentation(targets);
  completeDesignChangeTransition(targets, prepared, { reveal: !focusedView });
  syncWorkspaceNavigation("replace");
  if (focusedView) {
    window.requestAnimationFrame(() => scrollChangeElementIntoView(revealTarget));
  }
  return { presentation, targets };
}

function historyDraftBlocked() {
  if (!tableEditor.hasDraft) return false;
  showToast("Save or discard the table edits before changing design history.", { error: true });
  return true;
}

async function executeDesignHistoryMove(direction) {
  if (
    !state.activeWorkspace
    || !state.design
    || state.historySubmitting
    || historyDraftBlocked()
  ) return;
  const action = state.designHistory?.[direction];
  if (!action) return;
  if (action.crossesBaseline) {
    askConfirmation({
      title: `${direction === "undo" ? "Undo" : "Redo"} across baseline?`,
      message: `${action.title}. This changes the desired design to the other side of the current PostgreSQL baseline; PostgreSQL itself will not be changed.`,
      label: direction === "undo" ? "Undo change" : "Redo change",
      callback: () => executeDesignHistoryMoveConfirmed(direction),
    });
    return;
  }
  await executeDesignHistoryMoveConfirmed(direction);
}

async function executeDesignHistoryMoveConfirmed(direction) {
  if (!state.activeWorkspace || !state.design || state.historySubmitting) return;
  if (!await flushLayoutBeforeTransition()) return;
  let reloadAfterFailure = false;
  state.historySubmitting = true;
  updateDesignControls();
  const operation = beginWorkspaceMutation();
  try {
    const result = await performDesignHistoryMove({
      state, direction, operation,
      // View analysis uses server-side source columns, including wildcard
      // expansion. Do not analyze an optimistic design against the old server.
      deferPreview: Boolean(state.design.content.views?.length
        || state.designHistory?.[direction]?.delta?.some(({ path }) => !path.length || path[0] === "views")),
      applyPreview: applyDesignHistoryPreview,
      requestMove: (move, ...args) => api[move === "undo" ? "undoDesign" : "redoDesign"](...args),
      applyMutation: applyDesignHistoryMutation,
      restorePreview: rollback => {
        changeCues.clear();
        applyDesignHistoryMutation(rollback, { cue: false });
        commitWorkspaceState({
          selectedTableId: rollback.selectedTableId,
          selectedViewId: rollback.selectedViewId,
        });
        setLayer(rollback.activeLayer, { historyMode: "replace" });
      },
    });
    if (!result) return;
    if (result.error) {
      errorToast(result.error);
      reloadAfterFailure = result.error instanceof ApiError
        && ["design_changed", "nothing_to_undo", "nothing_to_redo"].includes(result.error.code);
    } else {
      const headline = result.presentation?.headline || result.action?.title || "Design changed";
      const next = state.designHistory?.[direction]?.title;
      showToast(`${headline} · ${direction} complete.${next ? ` Next ${direction}: ${next}.` : ""}`);
    }
  } finally {
    operation.finish();
    state.historySubmitting = false;
    updateHeader();
  }
  if (reloadAfterFailure) await loadActiveDesign({ clearConflictOnSuccess: true });
}

function baselineResetChangeLabel(change) {
  const previous = change.previousName ? `${change.previousName} → ` : "";
  return `${change.operation} ${change.kind} ${previous}${change.name}`;
}

async function requestDesignBaselineReset() {
  if (
    !state.activeWorkspace
    || !state.design
    || state.historySubmitting
    || historyDraftBlocked()
  ) return;
  try {
    const preview = await api.previewDesignBaselineReset(state.activeWorkspace.id);
    const examples = preview.summary.changes.slice(0, 4).map(baselineResetChangeLabel).join("; ");
    const remainder = Math.max(0, preview.summary.changeCount - 4);
    askConfirmation({
      title: "Reset desired design to baseline?",
      message: `${preview.summary.title}. ${examples}${remainder ? `; plus ${remainder} more` : ""}. This restores saved design metadata to ${preview.baseline.label}; it does not run DDL and can be undone.`,
      label: "Reset design",
      callback: () => executeDesignBaselineReset(preview),
    });
  } catch (error) {
    errorToast(error);
    if (error instanceof ApiError && error.code === "design_already_at_baseline") {
      await loadActiveDesign({ clearConflictOnSuccess: true });
    }
  }
}

async function executeDesignBaselineReset(preview) {
  if (!state.activeWorkspace || state.historySubmitting) return;
  if (!await flushLayoutBeforeTransition()) return;
  const workspaceId = state.activeWorkspace.id;
  let reloadAfterFailure = false;
  state.historySubmitting = true;
  updateDesignControls();
  const operation = beginWorkspaceMutation();
  try {
    const mutation = await api.resetDesignToBaseline(workspaceId, {
      expectedDesignRevision: preview.designRevision,
      baselineId: preview.baseline.id,
      baselineRevision: preview.baseline.revision,
      reviewDigest: preview.reviewDigest,
    }, { signal: operation.signal });
    if (!operation.isCurrent() || state.activeWorkspace?.id !== workspaceId) return;
    const beforeContent = state.design.content;
    const targets = designChangeTargets(beforeContent, mutation.design.content);
    const prepared = await prepareDesignChangeTransition(targets, { reveal: true });
    if (!operation.isCurrent() || state.activeWorkspace?.id !== workspaceId) {
      changeTransitions.restore(prepared);
      return;
    }
    applyDesignHistoryMutation(mutation, { cue: false });
    completeDesignChangeTransition(targets, prepared, { reveal: true });
    showToast(`Reset desired design to ${preview.baseline.label}.`);
  } catch (error) {
    if (!operation.isCurrent() || state.activeWorkspace?.id !== workspaceId) return;
    errorToast(error);
    if (error instanceof ApiError && error.status === 409) {
      reloadAfterFailure = true;
    }
  } finally {
    operation.finish();
    state.historySubmitting = false;
    updateHeader();
  }
  if (reloadAfterFailure) await loadActiveDesign({ clearConflictOnSuccess: true });
}

async function submitDesignTable(event) {
  event.preventDefault();
  if (state.designSubmitting || !isDesignWorkspace() || !state.design) return;
  let table;
  try {
    table = createDesignTable(elements.designTableName.value, tableEditor.columnValues());
    if (state.design.content.tables.some(item => item.name === table.name)) {
      throw new Error("A table with this name already exists in the design.");
    }
  } catch (error) {
    replace(elements.designTableStatus, errorPanel(error));
    return;
  }
  if (!await flushLayoutBeforeTransition()) return;
  const content = structuredClone(state.design.content);
  content.tables.push(table);
  state.designSubmitting = true;
  elements.saveDesignTableButton.disabled = true;
  updateDesignControls();
  replace(elements.designTableStatus, element("span", { text: "Validating and saving the desired schema…" }));
  try {
    const design = await replaceActiveDesign(content, { selectedTableId: table.id });
    if (!design) return;
    inspectorPane.expand();
    // Measure the final dock inset while the create dialog still covers the canvas.
    for (const transition of elements.inspector.getAnimations()) {
      if (transition.transitionProperty === "height" || transition.transitionProperty === "width") transition.finish();
    }
    elements.designTableDialog.close();
    canvas.select(table.id, { notify: true });
    canvas.locateTable(table.id, { preserveView: true });
    scheduleCanvasViewPersistence();
    state.layoutDirty = true;
    state.layoutVersion += 1;
    await saveLayout();
    showToast(`Created ${table.name} in design revision ${design.revision}.`);
  } catch (error) {
    replace(elements.designTableStatus, conflictPanel(error));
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
  if (layer === "views") renderViews();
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
  for (const dialog of [elements.designViewDialog, elements.designTypeDialog,
    elements.designRoutineDialog, elements.designTriggerDialog]) {
    dialog.addEventListener("cancel", event => {
      event.preventDefault();
      designEditors.requestCloseDialog(dialog);
    });
  }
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
  document.addEventListener("keydown", event => {
    if (event.defaultPrevented) return;
    if (event.key === "Escape" && authoring.active) authoring.cancelColumnAuthoring();
    const target = event.target;
    const nativeEditor = target instanceof HTMLElement && (
      target.matches("input, textarea, select") || target.isContentEditable
    );
    const modifier = event.ctrlKey || event.metaKey;
    const key = event.key.toLowerCase();
    if (
      !nativeEditor
      && !event.altKey
      && modifier
      && !document.querySelector("dialog[open]")
      && (key === "z" || key === "y")
    ) {
      const direction = key === "y" || (key === "z" && event.shiftKey) ? "redo" : "undo";
      event.preventDefault();
      executeDesignHistoryMove(direction);
    }
  });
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

  elements.newWorkspaceButton.addEventListener("click", () => {
    openWorkspaces();
    elements.workspaceName.focus();
  });
  elements.workspacesButton.addEventListener("click", openWorkspaces);
  elements.refreshCatalogButton.addEventListener("click", refreshCatalog);
  elements.saveLayoutButton.addEventListener("click", saveLayoutImmediately);
  elements.downloadCatalogButton.addEventListener("click", downloadCatalog);
  elements.exportDesignSqlButton.addEventListener("click", exportDesignSql);
  elements.createTableButton.addEventListener("click", () => openDesignTableEditor());
  elements.deleteTableButton.addEventListener("click", confirmDeleteDesignTable);
  elements.undoDesignButton.addEventListener("click", () => executeDesignHistoryMove("undo"));
  elements.redoDesignButton.addEventListener("click", () => executeDesignHistoryMove("redo"));
  elements.resetDesignButton.addEventListener("click", requestDesignBaselineReset);
  elements.tablesLayer.addEventListener("focusin", event => {
    if (event.target.matches(":focus-visible") && canvas.revealElement(event.target)) scheduleCanvasViewPersistence();
  });
  elements.tablesLayer.addEventListener("click", event => {
    const card = event.target.closest(".table-card.selected");
    if (card && canvas.revealElement(card)) scheduleCanvasViewPersistence();
  });
  elements.tablesLayer.addEventListener("keydown", event => {
    if (event.defaultPrevented && event.target.matches(".table-card") && canvas.revealElement(event.target)) {
      scheduleCanvasViewPersistence();
    }
  });
  elements.zoomInButton.addEventListener("click", () => canvas.zoomBy(0.1));
  elements.zoomOutButton.addEventListener("click", () => canvas.zoomBy(-0.1));
  elements.zoomInButton.addEventListener("click", scheduleCanvasViewPersistence);
  elements.zoomOutButton.addEventListener("click", scheduleCanvasViewPersistence);
  for (const type of ["pointerup", "pointercancel", "lostpointercapture", "wheel"]) {
    elements.canvas.addEventListener(type, scheduleCanvasViewPersistence);
  }
  // Let the banner scroll without the canvas consuming the wheel to pan or zoom.
  elements.conflictBanner.addEventListener("wheel", event => event.stopPropagation(), { passive: true });
  elements.applyConnectionLayoutButton.addEventListener("click", applyLayoutToCurrentConnection);
  elements.reloadConflictButton.addEventListener("click", reloadConflict);
  document.querySelectorAll("[data-layer]").forEach(button => button.addEventListener("click", () => setLayer(button.dataset.layer)));

  elements.reloadWorkspacesButton.addEventListener("click", loadWorkspaces);
  elements.workspaceConnection.addEventListener("change", () => void updateWorkspaceDatabase());
  elements.workspaceMode.addEventListener("change", updateWorkspaceMode);
  elements.workspaceForm.addEventListener("submit", submitWorkspace);
  elements.workspacesDialog.addEventListener("close", () => {
    if (elements.workspacesDialog.open) return;
    state.workspaceDialogGeneration += 1;
    workspaceNamespaceRequests.cancel();
  });

  elements.addDesignColumnButton.addEventListener("click", () => tableEditor.appendColumn());
  elements.designTableForm.addEventListener("submit", submitDesignTable);
  elements.createViewButton.addEventListener("click", () => openDesignViewEditor());
  elements.browseViewsTool.addEventListener("click", () => {
    elements.viewsSearch.scrollIntoView({ behavior: "smooth", block: "center" });
    elements.viewsSearch.focus({ preventScroll: true });
  });
  elements.createViewTool.addEventListener("click", () => openDesignViewEditor());
  elements.refreshViewsTool.addEventListener("click", refreshCatalog);
  elements.deleteViewTool.addEventListener("click", () => {
    const view = selectedDesignView();
    if (view) confirmDeleteDesignView(view.id);
  });
  elements.designViewForm.addEventListener("submit", submitDesignView);
  elements.designViewName.addEventListener("input", () => scheduleDesignViewPreview());
  elements.designViewDefinition.addEventListener("input", () => scheduleDesignViewPreview());
  elements.designViewKind.addEventListener("change", updateDesignViewPopulation);
  elements.designViewPopulate.addEventListener("change", renderDesignViewPreview);
  elements.designViewDialog.addEventListener("close", () => {
    designEditors.closeDesignViewEditor();
  });

  elements.functionsButton.addEventListener("click", () => {
    renderFunctionsBrowser();
    openDialog(elements.functionsDialog);
  });
  elements.functionsSearch.addEventListener("input", renderFunctionsBrowser);
  elements.createFunctionButton.addEventListener("click", () => {
    elements.functionsDialog.close();
    openDesignRoutineEditor();
  });
  elements.designRoutineForm.addEventListener("submit", submitDesignRoutine);
  elements.designRoutineDefinition.addEventListener("input", () => scheduleDesignRoutineAnalysis());
  elements.designRoutineDialog.addEventListener("close", () => {
    designEditors.closeDesignRoutineEditor();
  });
  elements.typesButton.addEventListener("click", () => {
    renderTypesBrowser();
    openDialog(elements.typesDialog);
  });
  elements.typesSearch.addEventListener("input", renderTypesBrowser);
  document.querySelectorAll("[data-type-filter]").forEach(button => button.addEventListener("click", () => {
    state.typeFilter = button.dataset.typeFilter;
    document.querySelectorAll("[data-type-filter]").forEach(item => {
      const active = item.dataset.typeFilter === state.typeFilter;
      item.classList.toggle("active", active);
      item.setAttribute("aria-pressed", active ? "true" : "false");
    });
    renderTypesBrowser();
  }));
  elements.createTypeButton.addEventListener("click", () => {
    elements.typesDialog.close();
    openDesignTypeEditor();
  });
  elements.designTypeForm.addEventListener("submit", submitDesignType);
  elements.designTypeDefinition.addEventListener("input", () => scheduleDesignTypeAnalysis());
  elements.designTypeDialog.addEventListener("close", () => {
    designEditors.closeDesignTypeEditor();
  });
  elements.createTriggerButton.addEventListener("click", () => {
    elements.objectsDialog.close();
    openDesignTriggerEditor();
  });
  elements.designTriggerForm.addEventListener("submit", submitDesignTrigger);
  elements.designTriggerDefinition.addEventListener("input", () => scheduleDesignTriggerAnalysis());
  elements.deleteDesignTriggerButton.addEventListener("click", () => {
    const triggerId = designEditors.currentTriggerEditorId();
    void designEditors.requestDiscardDrafts(["trigger"]).then(discard => {
      if (discard) confirmDeleteDesignTrigger({ id: triggerId });
    });
  });
  elements.designTriggerDialog.addEventListener("close", () => {
    designEditors.closeDesignTriggerEditor();
  });
  elements.objectsButton.addEventListener("click", () => {
    if (state.catalog?.source !== "design") loadLiveRelations({ force: true });
    renderObjectsBrowser();
    openDialog(elements.objectsDialog);
  });
  elements.objectsSearch.addEventListener("input", () => {
    if (state.catalog?.source === "design") {
      renderObjectsBrowser();
      return;
    }
    window.clearTimeout(state.liveRelationsSearchTimer);
    state.liveRelationsSearchTimer = window.setTimeout(() => loadLiveRelations({ force: true }), 180);
  });
  elements.relationPreviewDialog.addEventListener("close", () => {
    state.relationPreviewGeneration += 1;
    state.relationPreview = null;
    state.relationPreviewError = null;
    state.relationPreviewPagingError = null;
  });
  elements.reviewMigrationButton.addEventListener("click", async () => {
    elements.objectsDialog.close();
    await migrationReview.open();
  });
  elements.migrationDialog.addEventListener("close", migrationReview.close);

  elements.viewsSearch.addEventListener("input", renderViews);
  elements.refreshViewsButton.addEventListener("click", refreshCatalog);
  document.querySelectorAll("[data-view-filter]").forEach(button => button.addEventListener("click", () => {
    setViewFilterState(button.dataset.viewFilter);
    renderViews();
  }));
  elements.newSqlDraftButton.addEventListener("click", () => {
    if (sqlConsole.clearDraft()) {
      changeCues.show([{
        objectId: "sql-draft",
        scope: "sql",
        fields: ["value"],
        tone: "blue",
      }]);
      showToast("Unsaved SQL draft cleared.");
    } else {
      showToast("The SQL draft is already empty.");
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

  window.addEventListener("resize", () => {
    if (state.activeLayer !== "tables" || state.canvasResizeFrame !== null) return;
    state.canvasResizeFrame = window.requestAnimationFrame(() => {
      state.canvasResizeFrame = null;
      canvas.refreshGeometry();
    });
  });
  window.addEventListener("pagehide", persistCanvasView);
  window.addEventListener("beforeunload", event => {
    if (!tableEditor.hasDraft && !designEditors.hasDraft && !sqlConsole.hasOpenTransaction()) return;
    event.preventDefault();
    event.returnValue = "";
  });
  window.addEventListener("popstate", event => {
    const traversal = navigationHistory.beginTraversal(event.state);
    if (!traversal) return;
    restoreWorkspaceNavigation(readWorkspaceNavigation(window.location.href)).then(restored => {
      if (restored) navigationHistory.commitTraversal(traversal);
      else navigationHistory.cancelTraversal(traversal,
        workspaceNavigationHref(window.location.href, currentWorkspaceNavigation()));
    }).catch(errorToast);
  });
}

const tableEditor = createTableEditor({
  elements,
  getContext: () => ({
    activeWorkspace: state.activeWorkspace,
    catalog: state.catalog,
    design: state.design,
    designSubmitting: state.designSubmitting,
    catalogLoading: state.catalogLoading,
    layoutConflict: state.layoutConflict,
    editable: isDesignWorkspace(),
  }),
  setSubmitting: value => { state.designSubmitting = value; },
  onDraftChange: updateDesignControls,
  onSettled: updateHeader,
  flushLayoutBeforeTransition,
  saveTable: table => {
    const content = state.design.content;
    const tables = content.tables.map(item => item.id === table.id ? table : item);
    return replaceActiveDesign({ ...content, tables }, { selectedTableId: table.id });
  },
  onSaved: (table, design) => {
    canvas.select(table.id, { focus: true, notify: true });
    showToast(`Updated ${table.name} in design revision ${design.revision}.`);
  },
  conflictPanel,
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
    scheduleCanvasViewPersistence();
  },
});

const connections = createConnectionManager({
  api, state, elements, connectionById, stateCard, openDialog, askConfirmation,
  showToast, errorToast, flushLayoutBeforeTransition, invalidateActiveCatalog,
  loadActiveWorkspace, openWorkspace, deleteWorkspaceRecord,
  renderWorkspaceConnectionOptions() {
    if (!elements.workspacesDialog.open) return;
    populateWorkspaceConnections();
    void updateWorkspaceDatabase();
  },
  renderSqlTarget,
});
const { loadConnections, renderConnections, openConnections } = connections;
const impact = createDesignImpactController({
  api, state, elements, tableEditor, navigateToImpactNode, openDialog, askConfirmation,
  loadActiveDesign, flushLayoutBeforeTransition, replaceActiveDesign,
  updateDesignControls, updateHeader, showToast, errorToast, conflictPanel,
});
const authoring = createDesignAuthoring({
  state, elements, canvas, isDesignWorkspace, selectedDesignTable, openDialog,
  showToast, conflictPanel, flushLayoutBeforeTransition, replaceActiveDesign,
  requestDesignObjectDeletion: impact.requestDesignObjectDeletion, updateDesignControls, updateHeader,
});
window.addEventListener("pagehide", event => {
  if (event.persisted) return;
  tableBrowser.destroy();
  unbindActions();
  unbindScrolling();
  connections.destroy();
  impact.destroy();
  authoring.destroy();
});

bindEvents();
renderCatalogSurfaces();
renderCatalogState();
bootstrap();
