import { ApiError, requestJson } from "#common/http.js";
import { element, emptyPanel, errorPanel, replace } from "#common/dom.js";
import { closeDetailsMenus } from "#common/ui.js";
import { sourceDescriptions } from "./workspace-sources.js";
import { connectionCard } from "./connection-card.js";
import { createLatestRequestController } from "./request-coordinator.js";
import { renderDependencyTreeBranch } from "./workspace-impact.js";

// Profiles are shared with workspace selection. Credentials, tests and review
// generations belong only to the connection manager.
export function createConnectionManager({
  api, state, elements, connectionById, stateCard, openDialog, askConfirmation,
  showToast, errorToast, flushLayoutBeforeTransition, invalidateActiveCatalog,
  loadActiveDesign, openWorkspace, deleteWorkspaceRecord,
  renderWorkspaceConnectionOptions, renderSqlTarget, openWorkspaces, working,
}) {
  const local = {
    connectionsLoading: true,
    connectionsError: null,
    connectionTests: new Map(),
    connectionEditorId: null,
    connectionEditorSnapshot: null,
    connectionEditorGeneration: 0,
    connectionSubmitting: false,
    connectionDeletionTarget: null,
    connectionDeletionImpact: null,
    connectionDeletionError: null,
    connectionDeletionGeneration: 0,
    connectionDeletionLoading: false,
  };
  const profileControls = new Map();
  const connectionRequests = createLatestRequestController();
  const bindings = new AbortController();
  const listen = (target, type, handler) => target.addEventListener(type, handler, { signal: bindings.signal });

  async function loadConnections() {
    elements.connectionsStatus.textContent = "";
    const request = connectionRequests.begin();
    local.connectionsLoading = true;
    local.connectionsError = null;
    renderConnections();
    renderWorkspaceConnectionOptions({ loading: true });
    try {
      const previousConnections = new Map(state.connections.map(connection => [connection.id, connection]));
      const discovery = await api.discoverConnections({ signal: request.signal });
      if (!request.isCurrent()) return;
      const { connections } = discovery;
      const activeConnectionId = state.activeWorkspace?.connectionId;
      const previousActiveConnection = activeConnectionId ? previousConnections.get(activeConnectionId) : null;
      const activeConnection = activeConnectionId ? connections.find(connection => connection.id === activeConnectionId) : null;
      state.connections = connections;
      local.actorId = discovery.actorId;
      for (const connection of connections) {
        if (previousConnections.get(connection.id)?.revision !== connection.revision) local.connectionTests.delete(connection.id);
      }
      for (const connectionId of previousConnections.keys()) {
        if (!connections.some(connection => connection.id === connectionId)) local.connectionTests.delete(connectionId);
      }
      if (previousActiveConnection && previousActiveConnection.revision !== activeConnection?.revision) {
        invalidateActiveCatalog();
        await loadActiveDesign();
      }
      if (request.isCurrent()) return discovery;
    } catch (error) {
      if (!request.isCurrent()) return;
      local.connectionsError = error;
    } finally {
      const current = request.isCurrent();
      request.finish();
      if (current) {
        local.connectionsLoading = false;
        renderConnections();
        renderWorkspaceConnectionOptions({ error: local.connectionsError });
        renderSqlTarget();
      }
    }
  }

  function openConnections() {
    closeDetailsMenus();
    openDialog(elements.connectionsDialog);
    if (local.connectionsLoading || elements.workspacesDialog.open) renderConnections();
    else void loadConnections();
  }

  function chooseConnection(connection) {
    if (!elements.connectionsDialog.open || document.hidden || local.connectionsLoading || local.connectionsError
        || !connection.canInspect || connectionById(connection.id) !== connection) return;
    elements.connectionsDialog.close();
    openWorkspaces({ connection, discovery: { actorId: local.actorId, connections: state.connections } });
  }

  function confirmChange(message) {
    if (elements.connectionsDialog.open) elements.connectionsStatus.textContent = message;
    else showToast(message);
  }

  function renderConnections() {
    profileControls.clear();
    replace(elements.connectionsList);
    if (!elements.connectionsDialog.open) return;
    if (local.connectionsLoading) {
      elements.connectionsCount.textContent = "Loading connections";
      elements.connectionsList.append(stateCard("…", "Loading connections", "Waiting for the active connections API.", null, null, true));
      return;
    }
    if (local.connectionsError) {
      elements.connectionsCount.textContent = "Connections unavailable";
      elements.connectionsList.append(errorPanel(local.connectionsError, { retryLabel: "Retry", onRetry: loadConnections }));
      return;
    }
    const { connections } = state;
    elements.connectionsCount.textContent = `${connections.length} ${connections.length === 1 ? "connection" : "connections"}`;
    if (!connections.length) {
      elements.connectionsList.append(emptyPanel("+", "No connections", "Add a connection or ask for access to an existing one."));
      return;
    }
    const labels = sourceDescriptions(connections);
    for (const connection of connections) {
      const controls = connectionCard(connection, {
        label: labels.get(connection.id), onOpen: chooseConnection, working,
        onTest: testConnection, onEdit: openConnectionEditor, onDelete: loadConnectionDeletionImpact,
      });
      if (controls.renderTest) profileControls.set(connection.id, controls);
      controls.renderTest?.(local.connectionTests.get(connection.id));
      elements.connectionsList.append(controls.card);
    }
  }

  function fillConnectionForm(connection = null) {
    local.connectionEditorId = connection?.id || null;
    local.connectionEditorSnapshot = connection ? { ...connection } : null;
    elements.connectionEditorTitle.textContent = connection ? "Edit connection" : "New connection";
    elements.connectionEditorCopy.textContent = connection
      ? "Password is never returned. Leave it empty to retain the currently stored credential."
      : "Save a reusable PostgreSQL target on this server.";
    elements.connectionName.value = connection?.name || "";
    elements.connectionHost.value = connection?.host || "";
    elements.connectionPort.value = connection?.port ?? 5432;
    elements.connectionDatabase.value = connection?.database || "";
    elements.connectionUsername.value = connection?.username || "";
    elements.connectionPassword.value = "";
    elements.connectionSslMode.value = connection?.sslMode || "verify-full";
    elements.connectionTimeout.value = connection?.connectTimeout ?? 10;
    elements.removeCredentialRow.hidden = !connection?.credentialStored;
    elements.removeCredential.checked = false;
    elements.reloadEditorConnection.hidden = true;
    replace(elements.connectionFormStatus);
  }

  function openConnectionEditor(connection = null) {
    local.connectionEditorGeneration += 1;
    fillConnectionForm(connection);
    openDialog(elements.connectionEditorDialog);
    elements.connectionName.focus();
  }

  function connectionFormValues() {
    return {
      name: elements.connectionName.value,
      host: elements.connectionHost.value,
      port: Number(elements.connectionPort.value),
      database: elements.connectionDatabase.value,
      username: elements.connectionUsername.value,
      sslMode: elements.connectionSslMode.value,
      connectTimeout: Number(elements.connectionTimeout.value),
    };
  }

  async function submitConnection(event) {
    event.preventDefault();
    if (local.connectionSubmitting) return;
    local.connectionSubmitting = true;
    elements.saveConnectionButton.disabled = true;
    const editorSnapshot = local.connectionEditorSnapshot ? { ...local.connectionEditorSnapshot } : null;
    const editing = Boolean(editorSnapshot);
    const editorGeneration = local.connectionEditorGeneration;
    const values = connectionFormValues();
    const password = elements.connectionPassword.value;
    const removeCredential = elements.removeCredential.checked;
    elements.connectionPassword.value = "";
    elements.removeCredential.checked = false;
    replace(elements.connectionFormStatus, element("span", { text: "Saving connection with the active API…" }));
    elements.reloadEditorConnection.hidden = true;
    try {
      let saved;
      if (!editorSnapshot) {
        const body = { ...values };
        if (password) body.password = password;
        saved = await api.createConnection(body);
      } else {
        const body = { expectedRevision: editorSnapshot.revision };
        for (const [field, value] of Object.entries(values)) {
          if (value !== editorSnapshot[field]) body[field] = value;
        }
        if (password) body.password = password;
        else if (removeCredential) body.password = null;
        if (Object.keys(body).length === 1) {
          replace(elements.connectionFormStatus, element("span", { text: "No connection fields changed." }));
          return;
        }
        const authorityChanged = Object.keys(body).some(field => !["expectedRevision", "name"].includes(field));
        if (authorityChanged && state.activeWorkspace?.connectionId === editorSnapshot.id && !await flushLayoutBeforeTransition()) {
          replace(elements.connectionFormStatus, element("span", { text: "The current layout could not be saved. Resolve that error before changing this workspace connection." }));
          return;
        }
        if (editorGeneration !== local.connectionEditorGeneration) return;
        saved = await api.updateConnection(editorSnapshot.id, body);
      }
      local.connectionTests.delete(saved.id);
      const closing = editorGeneration === local.connectionEditorGeneration && elements.connectionEditorDialog.open;
      if (closing) {
        elements.connectionEditorDialog.close();
        if (editing) elements.reloadConnectionsButton.focus();
      }
      await loadConnections();
      if (closing && elements.connectionsDialog.open &&
          [document.body, elements.reloadConnectionsButton].includes(document.activeElement)) {
        (profileControls.get(saved.id)?.edit ?? elements.reloadConnectionsButton).focus();
      }
      confirmChange(editing ? "Connection updated." : "Connection created.");
    } catch (error) {
      if (editorGeneration === local.connectionEditorGeneration) {
        replace(elements.connectionFormStatus, errorPanel(error));
        if (error instanceof ApiError && error.status === 409) elements.reloadEditorConnection.hidden = false;
      } else errorToast(error);
    } finally {
      local.connectionSubmitting = false;
      elements.saveConnectionButton.disabled = false;
      if (editorGeneration === local.connectionEditorGeneration) elements.connectionPassword.value = "";
    }
  }

  async function reloadEditorConnection() {
    if (!local.connectionEditorId) return;
    const connectionId = local.connectionEditorId;
    const editorGeneration = local.connectionEditorGeneration;
    replace(elements.connectionFormStatus, element("span", { text: "Reloading connection metadata…" }));
    try {
      const discovery = await loadConnections();
      const connection = discovery?.connections.find(item => item.mode === "server" && item.ownership === "user" && item.id === connectionId);
      if (!connection) throw local.connectionsError || new Error("The connection is no longer available. Close this editor to refresh.");
      if (editorGeneration === local.connectionEditorGeneration && local.connectionEditorId === connectionId) fillConnectionForm(connection);
    } catch (error) {
      if (editorGeneration === local.connectionEditorGeneration && local.connectionEditorId === connectionId) {
        replace(elements.connectionFormStatus, errorPanel(error));
      } else errorToast(error);
    }
  }

  async function testConnection(connection) {
    if (local.connectionTests.get(connection.id)?.loading) return;
    const testedRevision = connection.revision;
    local.connectionTests.set(connection.id, { loading: true });
    profileControls.get(connection.id)?.renderTest(local.connectionTests.get(connection.id));
    try {
      const result = await api.testConnection(connection.id);
      if (connectionById(connection.id)?.revision === testedRevision) local.connectionTests.set(connection.id, { result });
    } catch (error) {
      if (connectionById(connection.id)?.revision === testedRevision) local.connectionTests.set(connection.id, { error });
    }
    profileControls.get(connection.id)?.renderTest(local.connectionTests.get(connection.id));
  }

  function renderConnectionDeletionImpact() {
    const connection = local.connectionDeletionTarget;
    const impact = local.connectionDeletionImpact;
    replace(elements.connectionImpactStatus);
    replace(elements.connectionImpactList);
    elements.connectionImpactTitle.textContent = connection
      ? `Delete ${connection.name}`
      : "Review connection deletion";
    elements.connectionImpactCopy.textContent = connection
      ? `Deleting this profile removes its encrypted credential and Schemii connection metadata. It never changes the PostgreSQL database.${impact?.dependencies.length ? " Select a workspace to open it, or use its trash action to delete it directly." : ""}`
      : "Review the resources retaining this connection.";
    elements.refreshConnectionImpact.disabled = local.connectionDeletionLoading || !connection;
    elements.deleteReviewedConnection.disabled = local.connectionDeletionLoading || !impact?.canDelete || Boolean(local.connectionDeletionError);

    if (local.connectionDeletionLoading) {
      elements.connectionImpactList.append(stateCard("…", "Checking dependencies", "The server is reading the current connection and workspace lifecycle state.", null, null, true));
      return;
    }
    if (local.connectionDeletionError) {
      elements.connectionImpactStatus.append(errorPanel(local.connectionDeletionError, {
        retryLabel: "Retry review",
        onRetry: () => loadConnectionDeletionImpact(connection, { open: false }),
      }));
      return;
    }
    if (!impact) return;
    if (!impact.dependencies.length) {
      const ready = element("section", { className: "connection-impact-ready" });
      ready.append(
        element("strong", { text: "No saved resources use this connection" }),
        element("p", { text: "The profile can be deleted. PostgreSQL schemas and data remain untouched." }),
      );
      elements.connectionImpactList.append(ready);
      return;
    }

    for (const dependency of impact.dependencies) {
      const blocker = dependency.blockingReason || "This workspace is temporarily locked by migration activity.";
      elements.connectionImpactList.append(renderDependencyTreeBranch({
        id: dependency.resourceId,
        kind: dependency.kind,
        name: dependency.name,
        context: dependency.deletionBlocked
          ? blocker
          : dependency.target
            ? `PostgreSQL target · ${dependency.target}`
            : `${dependency.kind} · revision ${dependency.resourceRevision}`,
        consequence: dependency.deletionBlocked
          ? blocker
          : "Delete this saved resource before deleting the connection. PostgreSQL data will not change.",
        children: [],
        deleteDisabled: !["workspace", "semantic_model"].includes(dependency.kind) || dependency.deletionBlocked,
        deleteLabel: dependency.deletionBlocked
          ? `Cannot delete workspace ${dependency.name} while migration activity is unresolved`
          : `Delete ${dependency.kind === "semantic_model" ? "model" : "workspace"} ${dependency.name}`,
        deleteTooltip: dependency.deletionBlocked ? blocker : `Delete ${dependency.name}`,
        onSelect: () => openConnectionDependency(dependency),
        onDelete: () => confirmDeleteConnectionDependency(dependency),
      }));
    }
  }

  async function loadConnectionDeletionImpact(connection = local.connectionDeletionTarget, { open = true } = {}) {
    if (!connection) return null;
    const generation = ++local.connectionDeletionGeneration;
    local.connectionDeletionTarget = connection;
    local.connectionDeletionImpact = null;
    local.connectionDeletionError = null;
    local.connectionDeletionLoading = true;
    renderConnectionDeletionImpact();
    if (open && !elements.connectionImpactDialog.open) openDialog(elements.connectionImpactDialog);
    try {
      const impact = await api.getConnectionDeletionImpact(connection.id);
      if (generation !== local.connectionDeletionGeneration) return null;
      local.connectionDeletionImpact = impact;
      const current = connectionById(connection.id);
      if (current && current.revision !== impact.connectionRevision) await loadConnections();
      return impact;
    } catch (error) {
      if (generation !== local.connectionDeletionGeneration) return null;
      local.connectionDeletionError = error;
      return null;
    } finally {
      if (generation === local.connectionDeletionGeneration) {
        local.connectionDeletionLoading = false;
        renderConnectionDeletionImpact();
      }
    }
  }

  async function openConnectionDependency(dependency) {
    if (dependency.kind === "semantic_model") {
      window.location.assign(`/schemoo?model=${encodeURIComponent(dependency.resourceId)}`);
      return;
    }
    if (dependency.kind !== "workspace") return;
    replace(elements.connectionImpactStatus, element("span", { text: "Opening the selected workspace…" }));
    try {
      const workspace = await api.getWorkspace(dependency.resourceId);
      const existing = state.workspaces.findIndex(item => item.id === workspace.id);
      if (existing >= 0) state.workspaces.splice(existing, 1, workspace);
      else state.workspaces.push(workspace);
      if (await openWorkspace(workspace)) {
        elements.connectionImpactDialog.close();
        if (elements.connectionsDialog.open) elements.connectionsDialog.close();
      }
    } catch (error) {
      replace(elements.connectionImpactStatus, errorPanel(error));
    }
  }

  function confirmDeleteConnectionDependency(dependency) {
    if (dependency.kind === "semantic_model" && !dependency.deletionBlocked) {
      askConfirmation({
        title: "Delete semantic model",
        message: `Delete “${dependency.name}” and its saved model rules, layout, and Explore settings? PostgreSQL schemas and data will not change.`,
        label: "Delete model",
        callback: async () => {
          try {
            await requestJson(`/api/v1/schemoo/models/${encodeURIComponent(dependency.resourceId)}?expected_revision=${dependency.resourceRevision}`, { method: "DELETE" });
            await loadConnectionDeletionImpact(local.connectionDeletionTarget, { open: false });
          } catch (error) {
            replace(elements.connectionImpactStatus, errorPanel(error));
          }
        },
      });
      return;
    }
    if (dependency.kind !== "workspace" || dependency.deletionBlocked) return;
    const existing = state.workspaces.find(item => item.id === dependency.resourceId);
    const workspace = {
      ...(existing || {}),
      id: dependency.resourceId,
      revision: dependency.resourceRevision,
      name: dependency.name,
    };
    askConfirmation({
      title: "Delete saved workspace",
      message: `Delete “${dependency.name}” and its saved design, history, baseline, and layout from Schemii? PostgreSQL schemas and data will not be changed.`,
      label: "Delete workspace",
      callback: async () => {
        try {
          await deleteWorkspaceRecord(workspace);
          await loadConnectionDeletionImpact(local.connectionDeletionTarget, { open: false });
        } catch (error) {
          replace(elements.connectionImpactStatus, errorPanel(error));
        }
      },
    });
  }

  async function deleteReviewedConnection() {
    const generation = local.connectionDeletionGeneration;
    const connection = local.connectionDeletionTarget;
    const reviewed = local.connectionDeletionImpact;
    if (!connection || !reviewed?.canDelete || local.connectionDeletionLoading) return;
    local.connectionDeletionLoading = true;
    renderConnectionDeletionImpact();
    try {
      const current = await api.getConnectionDeletionImpact(connection.id);
      if (generation !== local.connectionDeletionGeneration) return;
      if (!current.canDelete || current.fingerprint !== reviewed.fingerprint) {
        local.connectionDeletionImpact = current;
        showToast("Connection dependencies changed. Review the current state before deleting.");
        return;
      }
      await api.deleteConnection(connection.id, current.connectionRevision);
      state.connections = state.connections.filter(item => item.id !== connection.id);
      local.connectionTests.delete(connection.id);
      renderConnections();
      renderWorkspaceConnectionOptions({});
      if (generation === local.connectionDeletionGeneration) {
        elements.connectionImpactDialog.close();
        elements.addConnectionButton.focus();
      }
      confirmChange("Connection profile deleted. PostgreSQL was not changed.");
    } catch (error) {
      if (generation === local.connectionDeletionGeneration) local.connectionDeletionError = error;
    } finally {
      if (generation === local.connectionDeletionGeneration) {
        local.connectionDeletionLoading = false;
        renderConnectionDeletionImpact();
      }
    }
  }

  listen(elements.connectionsDialog, "close", () => {
    if (!elements.connectionsDialog.open) { elements.connectionsStatus.textContent = ""; renderConnections(); }
  });
  listen(document, "visibilitychange", () => {
    if (!document.hidden && elements.connectionsDialog.open && !elements.workspacesDialog.open && !working.isOpen) void loadConnections();
  });
  listen(elements.connectionImpactDialog, "close", () => {
    local.connectionDeletionGeneration += 1;
    local.connectionDeletionTarget = null;
    local.connectionDeletionImpact = null;
    local.connectionDeletionError = null;
    local.connectionDeletionLoading = false;
  });
  listen(elements.refreshConnectionImpact, "click", () => {
    void loadConnectionDeletionImpact(local.connectionDeletionTarget, { open: false });
  });
  listen(elements.deleteReviewedConnection, "click", deleteReviewedConnection);
  listen(elements.connectionsButton, "click", openConnections);
  listen(elements.reloadConnectionsButton, "click", loadConnections);
  listen(elements.addConnectionButton, "click", () => openConnectionEditor());
  listen(elements.connectionForm, "submit", submitConnection);
  listen(elements.reloadEditorConnection, "click", reloadEditorConnection);
  listen(elements.connectionEditorDialog, "close", () => {
    local.connectionEditorGeneration += 1;
    elements.connectionPassword.value = "";
    elements.removeCredential.checked = false;
  });
  listen(elements.connectionPassword, "input", () => {
    if (elements.connectionPassword.value) elements.removeCredential.checked = false;
  });
  listen(elements.removeCredential, "change", () => {
    if (elements.removeCredential.checked) elements.connectionPassword.value = "";
  });

  return {
    loadConnections, renderConnections, openConnections,
    destroy() {
      bindings.abort();
      connectionRequests.cancel();
      local.connectionEditorGeneration++;
      local.connectionDeletionGeneration++;
      elements.connectionPassword.value = "";
      local.connectionTests.clear();
      profileControls.clear();
    },
  };
}
