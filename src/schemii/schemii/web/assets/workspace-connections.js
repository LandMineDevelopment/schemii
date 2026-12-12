import { ApiError, requestJson } from "#common/http.js";
import { element, emptyPanel, errorPanel, replace } from "#common/dom.js";
import { closeDetailsMenus, createIconButton } from "./ui.js";
import { createLatestRequestController } from "./request-coordinator.js";
import { renderDependencyTreeBranch } from "./workspace-impact.js";

// Profiles are shared with workspace selection. Credentials, tests and review
// generations belong only to the connection manager.
export function createConnectionManager({
  api, state, elements, connectionById, stateCard, openDialog, askConfirmation,
  showToast, errorToast, flushLayoutBeforeTransition, invalidateActiveCatalog,
  loadActiveWorkspace, openWorkspace, deleteWorkspaceRecord,
  renderWorkspaceConnectionOptions, renderSqlTarget,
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
  const connectionRequests = createLatestRequestController();
  const bindings = new AbortController();
  const listen = (target, type, handler) => target.addEventListener(type, handler, { signal: bindings.signal });

  async function loadConnections() {
    const request = connectionRequests.begin();
    local.connectionsLoading = true;
    local.connectionsError = null;
    renderConnections();
    try {
      const previousConnections = new Map(state.connections.map(connection => [connection.id, connection]));
      const connections = await api.listConnections({ signal: request.signal });
      if (!request.isCurrent()) return;
      const activeConnectionId = state.activeWorkspace?.connectionId;
      const previousActiveConnection = activeConnectionId ? previousConnections.get(activeConnectionId) : null;
      const activeConnection = activeConnectionId ? connections.find(connection => connection.id === activeConnectionId) : null;
      state.connections = connections;
      for (const connection of connections) {
        if (previousConnections.get(connection.id)?.revision !== connection.revision) local.connectionTests.delete(connection.id);
      }
      for (const connectionId of previousConnections.keys()) {
        if (!connections.some(connection => connection.id === connectionId)) local.connectionTests.delete(connectionId);
      }
      if (previousActiveConnection && previousActiveConnection.revision !== activeConnection?.revision) {
        invalidateActiveCatalog({
          preservePendingLayout: true,
          expectedConnectionRevision: previousActiveConnection.revision,
        });
        await loadActiveWorkspace();
      }
      if (!request.isCurrent()) return;
    } catch (error) {
      if (!request.isCurrent()) return;
      local.connectionsError = error;
    } finally {
      const current = request.isCurrent();
      request.finish();
      if (current) {
        local.connectionsLoading = false;
        renderConnections();
        renderWorkspaceConnectionOptions();
        renderSqlTarget();
      }
    }
  }

  function openConnections() {
    closeDetailsMenus();
    renderConnections();
    openDialog(elements.connectionsDialog);
  }

  function renderConnections() {
    replace(elements.connectionsList);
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
    elements.connectionsCount.textContent = `${state.connections.length} ${state.connections.length === 1 ? "connection" : "connections"}`;
    if (!state.connections.length) {
      const action = element("button", { className: "ui-button compact", type: "button", text: "Create connection" });
      action.addEventListener("click", () => openConnectionEditor());
      elements.connectionsList.append(emptyPanel("PG", "No connections", "The active server returned an empty connection list.", action));
      return;
    }
    for (const connection of state.connections) {
      const managed = Boolean(connection.ownerId && state.session?.userId && connection.ownerId !== state.session.userId);
      const card = element("article", { className: "manager-card" });
      const copy = element("div");
      copy.append(
        element("strong", { text: connection.name }),
        element("p", { text: `${connection.username}@${connection.host}:${connection.port}/${connection.database}` }),
        element("small", { text: `${connection.sslMode} · ${managed ? "shared by your organization" : `credential ${connection.credentialStored ? "stored" : "not stored"}`} · revision ${connection.revision}` }),
      );
      const testState = local.connectionTests.get(connection.id);
      if (testState?.loading) copy.append(element("p", { className: "connection-test", text: "Testing this PostgreSQL connection…" }));
      else if (testState?.result) copy.append(element("p", { className: "connection-test", text: `Connected to ${testState.result.database} · PostgreSQL ${testState.result.serverVersion}` }));
      else if (testState?.error) copy.append(errorPanel(testState.error));
      const actions = element("div", { className: "manager-actions ui-action-group end wrap" });
      const test = createIconButton({
        icon: "check",
        label: `Test ${connection.name}`,
        tooltip: "Test connection",
        className: "compact",
      });
      test.addEventListener("click", () => testConnection(connection));
      const edit = createIconButton({
        icon: "edit",
        label: `Edit ${connection.name}`,
        tooltip: "Edit connection",
        className: "compact",
      });
      edit.addEventListener("click", () => openConnectionEditor(connection));
      const remove = createIconButton({
        icon: "delete",
        label: `Delete ${connection.name}`,
        tooltip: "Delete connection",
        className: "compact danger",
      });
      remove.addEventListener("click", () => confirmDeleteConnection(connection));
      actions.append(test);
      if (!managed) actions.append(edit, remove);
      card.append(copy, actions);
      elements.connectionsList.append(card);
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
      let authorityChanged = false;
      if (!editorSnapshot) {
        const body = { ...values };
        if (password) body.password = password;
        saved = await api.createConnection(body);
        state.connections.push(saved);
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
        authorityChanged = Object.keys(body).some(field => !["expectedRevision", "name"].includes(field));
        if (authorityChanged && state.activeWorkspace?.connectionId === editorSnapshot.id && !await flushLayoutBeforeTransition()) {
          replace(elements.connectionFormStatus, element("span", { text: "The current layout could not be saved. Resolve that error before changing this workspace connection." }));
          return;
        }
        if (editorGeneration !== local.connectionEditorGeneration) return;
        saved = await api.updateConnection(editorSnapshot.id, body);
        state.connections = state.connections.map(connection => connection.id === saved.id ? saved : connection);
      }
      local.connectionTests.delete(saved.id);
      renderConnections();
      renderWorkspaceConnectionOptions();
      renderSqlTarget();
      if (editorGeneration === local.connectionEditorGeneration && elements.connectionEditorDialog.open) elements.connectionEditorDialog.close();
      if (authorityChanged && state.activeWorkspace?.connectionId === saved.id) {
        invalidateActiveCatalog();
        await loadActiveWorkspace();
      }
      showToast(editing ? "Connection updated by the active server." : "Connection created by the active server.");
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
      const previous = connectionById(connectionId);
      const connection = await api.getConnection(connectionId);
      state.connections = state.connections.map(item => item.id === connection.id ? connection : item);
      if (previous?.revision !== connection.revision) local.connectionTests.delete(connection.id);
      if (editorGeneration === local.connectionEditorGeneration && local.connectionEditorId === connectionId) fillConnectionForm(connection);
      renderConnections();
      if (previous && previous.revision !== connection.revision && state.activeWorkspace?.connectionId === connection.id) {
        invalidateActiveCatalog({
          preservePendingLayout: true,
          expectedConnectionRevision: previous.revision,
        });
        await loadActiveWorkspace();
      }
    } catch (error) {
      if (editorGeneration === local.connectionEditorGeneration && local.connectionEditorId === connectionId) {
        replace(elements.connectionFormStatus, errorPanel(error));
      } else errorToast(error);
    }
  }

  async function testConnection(connection) {
    const testedRevision = connection.revision;
    local.connectionTests.set(connection.id, { loading: true });
    renderConnections();
    try {
      const result = await api.testConnection(connection.id);
      if (connectionById(connection.id)?.revision === testedRevision) local.connectionTests.set(connection.id, { result });
    } catch (error) {
      if (connectionById(connection.id)?.revision === testedRevision) local.connectionTests.set(connection.id, { error });
    }
    renderConnections();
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
    elements.deleteReviewedConnection.disabled = (
      local.connectionDeletionLoading
      || !impact
      || !impact.canDelete
      || Boolean(local.connectionDeletionError)
    );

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

  function confirmDeleteConnection(connection) {
    void loadConnectionDeletionImpact(connection);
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
      renderWorkspaceConnectionOptions();
      if (generation === local.connectionDeletionGeneration) elements.connectionImpactDialog.close();
      showToast("Connection profile deleted. PostgreSQL was not changed.");
    } catch (error) {
      if (generation === local.connectionDeletionGeneration) local.connectionDeletionError = error;
    } finally {
      if (generation === local.connectionDeletionGeneration) {
        local.connectionDeletionLoading = false;
        renderConnectionDeletionImpact();
      }
    }
  }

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
  listen(elements.postgresButton, "click", openConnections);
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
    },
  };
}
