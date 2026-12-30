import { ApiError } from "#common/http.js";
import { createLatestRequestController, createWorkspaceOperationController } from "./request-coordinator.js";
import {
  createWorkspaceNavigationHistory, createWorkspaceNavigationController, takeLinkedSqlDraft,
  readWorkspaceNavigation, workspaceNavigationHref, readWorkspacePreferences, updateWorkspacePreferences, workspaceStorage,
} from "./workspace-navigation.js";
import {
  catalogTableId, navigatedCatalogTable, navigatedCatalogView, selectedCatalogTable, selectedCatalogView,
} from "./workspace-state.js";

function selection(state) {
  const { catalog, activeLayer: layer } = state;
  const table = layer === "tables" ? selectedCatalogTable(catalog, state.selectedTableId) : null;
  const view = layer === "views" ? selectedCatalogView(catalog, state.selectedViewId) : null;
  return {
    workspaceId: state.activeWorkspace?.id,
    layer,
    tableId: table?.designId,
    table: table?.name,
    viewId: view?.designId,
    view: view?.name,
    viewKind: view?.catalogKind,
  };
}

// Navigation owns the URL and the decision to leave. Snapshot reads and edits
// have a separate lifetime so even a return to the same ID retires older reads.
export function createWorkspaceSession({
  browser = window, signal, api, state, commitWorkspaceState, layout, camera, canvas, inspectorPane,
  display, picker, connections, designEditors, tableEditor, sqlConsole, working, snapshots,
  clearInspection, askConfirmation, confirmOpen, showToast, errorToast,
}) {
  const history = createWorkspaceNavigationHistory(browser.history);
  const navigation = createWorkspaceNavigationController();
  const operations = createWorkspaceOperationController();
  const runtime = createLatestRequestController();
  let layerGeneration = 0;
  let startup = null;

  const restoring = () => state.restoringNavigation || navigation.restoring;
  const href = () => workspaceNavigationHref(browser.location.href, selection(state));
  const busy = () => state.designSubmitting || state.historySubmitting || operations.isMutating();

  function syncNavigation(mode = "replace") {
    if (!mode || restoring() || signal.aborted) return;
    const { pathname, search, hash } = browser.location;
    const next = href();
    if (next !== pathname + search + hash) history.write(mode, next);
  }

  function persistInspector(pane) {
    if (restoring() || !state.activeWorkspace) return;
    updateWorkspacePreferences(workspaceStorage(), state.activeWorkspace.id, { inspector: pane });
  }

  function setLayer(layer, { historyMode = "push" } = {}) {
    if (historyMode === "push") layerGeneration++;
    display.activateLayer(layer);
    syncNavigation(historyMode);
  }

  function applyLocation(location) {
    const previous = state.restoringNavigation;
    state.restoringNavigation = true;
    try {
      display.activateLayer(location.layer);
      if (location.layer === "tables") {
        const table = navigatedCatalogTable(state.catalog, location);
        if (table) {
          canvas.select(table, { notify: true });
          const preferences = readWorkspacePreferences(workspaceStorage(), state.activeWorkspace.id);
          if (preferences.inspector) inspectorPane.setState(preferences.inspector);
        } else {
          canvas.clearSelection();
          display.selectTable(null, { historyMode: null });
        }
      } else if (location.layer === "views") {
        display.selectView(navigatedCatalogView(state.catalog, location), { historyMode: null });
      }
    } finally {
      state.restoringNavigation = previous;
    }
  }

  function resetWorkspace(activeWorkspace, preserve = false) {
    operations.invalidate();
    clearInspection();
    layout.reset({ preserve });
    if (state.catalogLoading) canvas.setInteractive(true);
    state.catalogError = null;
    state.catalogLoading = false;
    commitWorkspaceState({
      activeWorkspace, design: null, designLayout: null, designHistory: null,
      catalog: null, selectedTableId: null, selectedViewId: null,
    });
  }

  function clearActiveWorkspace() {
    navigation.cancel();
    designEditors.discardDrafts();
    camera.persist();
    resetWorkspace(null);
    syncNavigation();
  }

  function loading(value) {
    state.catalogLoading = value;
    canvas.setInteractive(!value);
    display.renderStatus();
  }

  function beginMutation() {
    const operation = operations.beginMutation();
    if (operation.interruptedRead) loading(false);
    return operation;
  }

  async function loadActiveDesign({ discardPositions = false, refreshWorkspace = false } = {}) {
    if (!state.activeWorkspace || signal.aborted) return;
    const workspaceId = state.activeWorkspace.id;
    const retryingActivation = !state.catalog && state.catalogError;
    const request = operations.beginRead();
    state.catalogError = null;
    loading(true);
    try {
      // Migration reviews pin the workspace revision independently of the design.
      const options = { signal: request.signal };
      const [{ design, layout: savedLayout, history }, workspace] = await Promise.all([
        api.getDesignSnapshot(workspaceId, options),
        refreshWorkspace ? api.getWorkspace(workspaceId, options) : null,
      ]);
      if (!request.isCurrent() || state.activeWorkspace?.id !== workspaceId) return;
      if (refreshWorkspace && workspace?.id !== workspaceId) throw new Error("The current workspace could not be verified.");
      if (design.workspaceId !== workspaceId) throw new Error("The saved design belongs to another workspace.");
      // A dirty table is a complete column list. Installing a different revision
      // beneath it could turn another writer's additions into deletions.
      if (tableEditor.hasDraft && (design.revision !== state.design?.revision || design.fingerprint !== state.design?.fingerprint)) {
        const discard = await new Promise(resolve => askConfirmation({
          title: "Replace this table draft?",
          message: `Loading saved revision ${design.revision} will discard your local table edits. The saved table may have changed or been deleted.`,
          label: "Discard draft and reload", cancelLabel: "Keep editing",
          callback: () => resolve(true), onCancel: () => resolve(false),
        }));
        if (!discard || signal.aborted || !request.isCurrent() || state.activeWorkspace?.id !== workspaceId) return;
        tableEditor.releaseDraft();
      }
      const patch = { design, designLayout: savedLayout, designHistory: history };
      if (workspace && workspace.revision >= state.activeWorkspace.revision) {
        patch.activeWorkspace = workspace;
        picker.remember(workspace);
      }
      commitWorkspaceState(patch, {
        canvasPositions: layout.restore(design, savedLayout, { discardPositions }),
      });
      const location = readWorkspaceNavigation(browser.location.href);
      if (!restoring() && location.workspaceId === workspaceId) {
        applyLocation(location);
        if (retryingActivation) camera.restore(workspaceId);
        syncNavigation();
      }
    } catch (error) {
      if (request.isCurrent() && !(error instanceof ApiError && error.code === "request_cancelled")) {
        state.catalogError = error;
      }
    } finally {
      request.finish();
      if (request.isCurrent()) loading(false);
    }
  }

  async function refreshCatalog() {
    if (state.catalogLoading || busy()) return;
    if (!state.activeWorkspace) return picker.openWorkspaces();
    if (!state.catalogError && layout.hasDraft()) {
      if (layout.conflict) showToast("Resolve the layout conflict before refreshing the design.", { error: true });
      else showToast("Wait for the pending layout save before refreshing the catalog.");
      return;
    }
    await loadActiveDesign();
  }

  function navigationIssue(changingTable = true) {
    if (busy()) return "Wait for the design save to finish before leaving the editor.";
    if (changingTable && tableEditor.hasDraft) return "Save or discard the current table changes before leaving the table.";
    return null;
  }

  async function allowNavigation(request, changeWorkspace, nextId, changingTable = changeWorkspace) {
    const ready = () => {
      if (!request.isCurrent()) return false;
      const issue = navigationIssue(changingTable);
      if (issue) showToast(issue);
      return !issue;
    };
    if (!ready()) return false;
    if (changeWorkspace && state.activeWorkspace && !await layout.flush(nextId)) return false;
    if (!request.isCurrent() || !await designEditors.requestDiscardDrafts()) return false;
    return ready();
  }

  async function activate(workspace, request, { historyMode, location, generation }) {
    camera.persist();
    resetWorkspace(workspace, workspace.id === state.activeWorkspace?.id);
    syncNavigation(historyMode);
    await loadActiveDesign();
    if (!request.isCurrent() || state.activeWorkspace?.id !== workspace.id) return false;
    // Measure the restored selection with the correct layer and inspector in place.
    if (state.catalog) {
      if (location && generation === layerGeneration) applyLocation(location);
      camera.restore(workspace.id);
    }
    return true;
  }

  async function openWorkspace(workspace, { historyMode = "push" } = {}) {
    if (signal.aborted) return false;
    const request = navigation.begin();
    try {
      if (!await allowNavigation(request, true, workspace.id) || !request.isCurrent()) return false;
      return await activate(workspace, request, { historyMode });
    } finally {
      request.finish();
    }
  }

  async function restore(location, request, generation) {
    if (startup) await startup;
    if (!request.isCurrent() || (location.workspaceId && !state.workspacesLoaded)) return false;
    const workspace = state.workspaces.find(item => item.id === location.workspaceId);
    const activateWorkspace = !workspace || state.activeWorkspace?.id !== workspace.id || !state.catalog;
    const changingTable = activateWorkspace || (location.layer === "tables"
      && catalogTableId(navigatedCatalogTable(state.catalog, location)) !== state.selectedTableId);
    if (!await allowNavigation(request, activateWorkspace, workspace?.id, changingTable) || !request.isCurrent()) return false;
    if (!workspace) {
      camera.persist();
      resetWorkspace(null);
      if (generation === layerGeneration) display.activateLayer("tables");
      if (location.workspaceId) showToast("The workspace saved in this browser URL no longer exists.", { error: true });
      return true;
    }
    if (activateWorkspace) return activate(workspace, request, { historyMode: null, location, generation });
    if (generation === layerGeneration) applyLocation(location);
    return true;
  }

  async function restoreLocation(request, location, generation) {
    try {
      const restored = await restore(location, request, generation);
      return restored && request.isCurrent();
    } finally {
      request.finish();
    }
  }

  async function traverse(event) {
    // Queue each link once, even if a second fragment supersedes this
    // traversal before it finishes. The console owns workspace isolation.
    const link = takeLinkedSqlDraft(browser);
    if (link.sql) sqlConsole.receiveLinkedDraft(link);
    const traversal = history.beginTraversal(event.state);
    if (!traversal) return;
    const cancel = () => history.cancelTraversal(traversal, href());
    if (snapshots.isOpen || working.isOpen) {
      cancel();
      if (!confirmOpen()) (working.isOpen ? working : snapshots).close();
      return;
    }
    const request = navigation.begin({ restore: true });
    try {
      const restored = await restoreLocation(request, readWorkspaceNavigation(browser.location.href), layerGeneration);
      if (!request.isCurrent()) return;
      if (!restored) return cancel();
      history.commitTraversal(traversal);
      if (!state.catalogError) syncNavigation();
    } catch (error) {
      if (!request.isCurrent()) return;
      cancel();
      errorToast(error);
    }
  }

  async function loadRuntime() {
    const request = runtime.begin();
    state.runtimeError = null;
    try {
      const [session, readiness] = await Promise.all([
        api.session({ signal: request.signal }),
        api.readiness({ signal: request.signal }),
      ]);
      if (!request.isCurrent()) return;
      state.session = session;
      state.readiness = readiness;
      connections.renderConnections();
    } catch (error) {
      if (!request.isCurrent()) return;
      state.runtimeError = error;
      state.session = null;
      state.readiness = null;
    } finally {
      request.finish();
      if (request.isCurrent()) display.updateHeader();
    }
  }

  async function bootstrap() {
    if (startup || signal.aborted) return;
    const request = navigation.begin({ restore: true });
    const location = readWorkspaceNavigation(browser.location.href);
    const generation = layerGeneration;
    state.startupComplete = false;
    display.setLayerState(location.layer);
    display.renderStatus();
    startup = Promise.all([loadRuntime(), connections.loadConnections(), picker.loadWorkspaces()]).finally(() => {
      startup = null;
      if (!signal.aborted) state.startupComplete = true;
    });
    try {
      const restored = await restoreLocation(request, location, generation);
      if (restored && request.isCurrent() && !state.catalogError) syncNavigation();
    } catch (error) {
      if (request.isCurrent()) state.runtimeError = error;
    } finally {
      if (!signal.aborted) display.renderStatus();
    }
  }

  browser.addEventListener("popstate", traverse, { signal });
  browser.addEventListener("beforeunload", event => {
    if (!layout.hasDraft() && !working.hasDraft && !snapshots.hasDraft && !tableEditor.hasDraft
        && !designEditors.hasDraft && !sqlConsole.hasOpenTransaction()) return;
    event.preventDefault();
    event.returnValue = "";
  }, { signal });
  signal.addEventListener("abort", () => {
    navigation.cancel();
    operations.invalidate();
    runtime.cancel();
    layout.reset();
  }, { once: true });

  return {
    bootstrap, restoring, persistInspector, syncNavigation, setLayer, navigationIssue, openWorkspace, clearActiveWorkspace,
    invalidateActiveCatalog: () => resetWorkspace(state.activeWorkspace, true),
    loadActiveDesign, refreshCatalog, beginMutation, isMutating: operations.isMutating,
  };
}
