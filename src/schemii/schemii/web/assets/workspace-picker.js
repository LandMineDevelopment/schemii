import { element, errorPanel, replace } from "#common/dom.js";
import { createSearchableSelect } from "#common/searchable-select.js";
import { closeDetailsMenus } from "#common/ui.js";
import { createLatestRequestController } from "./request-coordinator.js";
import { bindDesignImport } from "./design-import.js";
import { publicText } from "#common/source-identity.js";
import { sourceCount, sourceDescriptions } from "./workspace-sources.js";
import { byId } from "./workspace-elements.js";
import { sourceChoice } from "./connection-card.js";
import { createWorkspaceLibrary } from "./workspace-library.js";

export function createWorkspacePicker({
  api, state, signal, openDialog, askConfirmation, showToast, errorToast, openConnections,
  openWorkspace, flushLayoutBeforeTransition, navigationIssue, clearActiveWorkspace, onRename, snapshots, working, loadConnections,
}) {
  const dialog = byId("workspaces-dialog");
  const manage = byId("workspace-manage-connections");
  const form = byId("workspace-form");
  const submit = byId("create-workspace-button");
  const status = byId("workspace-form-status");
  const nameInput = byId("workspace-name");
  const choices = byId("workspace-choices");
  const sourceList = byId("workspace-sources");
  const sourceStatus = byId("workspace-source-status");
  const refresh = byId("reload-workspace-sources");
  const localDesign = byId("workspace-local");
  const back = byId("workspace-back");
  const buttons = new Map();
  const target = byId("workspace-target");
  const schema = createSearchableSelect({
    label: "Schema", options: [], required: true, preserveInvalidInput: true,
    noResultsText: "No matching schemas",
  });
  byId("workspace-namespace-picker").append(schema.root);

  const schemas = createLatestRequestController();
  const profile = id => state.connections.find(item => item.id === id);
  let generation = 0;
  let submitting = false;
  let sources = { loading: true };
  let labels = new Map();
  let selectedProfile = null;
  let needsDefaultSchema = true;

  const { loadWorkspaces, remember, deleteWorkspaceRecord, renderDiagrams, filterWorkspaces, open: openLibrary } = createWorkspaceLibrary({
    api, state, signal, dialog, askConfirmation, showToast, enter, describe, onRename, clearActiveWorkspace, refreshSources,
  });

  function refreshSources() {
    snapshots.refresh(loadConnections());
  }

  function describe(workspace) {
    if (!workspace.connectionId) return "Local design";
    const label = labels.get(workspace.connectionId);
    const target = [publicText(workspace.database), publicText(workspace.namespace)].filter(Boolean).join(".");
    const source = label ? [label.engine, label.name, target ? label.address : label.source]
      : [sources.loading ? "Checking connection…" : "Unavailable connection", publicText(workspace.connectionId)];
    return [...source, target].filter(Boolean).join(" · ");
  }

  async function enter(workspace) {
    const current = generation;
    const opened = await openWorkspace(workspace);
    if (current === generation) {
      if (opened) dialog.close();
      else status.textContent = navigationIssue() || "Could not open the workspace. Select it from the list to try again.";
    }
    return opened;
  }

  function syncSubmit() {
    submit.hidden = !choices.hidden;
    submit.disabled = submitting || submit.hidden || (!target.hidden && (schema.input.disabled || !schema.getValue()));
    submit.textContent = submitting ? "Opening…" : target.hidden ? "Create design" : "Open schema";
  }

  async function loadSchemas() {
    const selected = selectedProfile;
    if (!selected || sources.loading || sources.error) return;
    const request = schemas.begin();
    const { name, engine, source } = labels.get(selected.id);
    byId("workspace-selected").textContent = `${name} · ${engine} · ${source}`;
    schema.setDisabled(true);
    schema.input.placeholder = "Loading schemas…";
    replace(status, "Loading schemas…");
    syncSubmit();
    try {
      const result = await api.listConnectionNamespaces(selected.id, { signal: request.signal });
      if (!request.isCurrent()) return;
      if (result.connectionId !== selected.id || result.connectionRevision !== selected.revision) {
        schema.input.placeholder = "Schemas unavailable";
        replace(status, errorPanel(new Error("This connection changed. Reload and choose the schema again."),
          { retryLabel: "Reload connections", onRetry: refreshSources }));
        return;
      }
      const options = result.namespaces.map(item => ({
        value: item.name, label: item.name, group: item.system ? "System schemas" : "Available schemas",
      }));
      schema.setOptions(options);
      schema.input.placeholder = options.length ? "Find a schema" : "No visible schemas";
      schema.setDisabled(!options.length);
      replace(status, !options.length && "No visible schemas. Check your access or choose another connection.");
      if (needsDefaultSchema && options.length) {
        const preferred = options.find(item => item.value === "public")
          || options.find(item => item.group === "Available schemas");
        if (preferred) schema.setValue(preferred.value);
        needsDefaultSchema = false;
      }
    } catch (error) {
      if (!request.isCurrent()) return;
      schema.input.placeholder = "Schemas unavailable";
      replace(status, errorPanel(error, { retryLabel: "Retry", onRetry: loadSchemas }));
    } finally {
      request.finish();
      syncSubmit();
    }
  }

  function showSources(restoreFocus = false) {
    const origin = selectedProfile ? buttons.get(selectedProfile.id) : localDesign;
    selectedProfile = null;
    schemas.cancel();
    schema.setDisabled(true);
    schema.setValue("");
    schema.setOptions([]);
    needsDefaultSchema = true;
    choices.hidden = false;
    back.hidden = target.hidden = target.disabled = true;
    byId("workspace-name-field").hidden = nameInput.disabled = true;
    byId("workspace-selected").textContent = "";
    replace(status);
    syncSubmit();
    if (restoreFocus) (origin && !origin.disabled ? origin : localDesign).focus();
  }

  function chooseSource(item) {
    if (submitting || choices.hidden || !dialog.open) return;
    if (item) {
      if (!item.canInspect || sources.loading || sources.error || profile(item.id) !== item) return;
      if (item.mode !== "server") return snapshots.inspect(item);
    }
    choices.hidden = true;
    back.hidden = false;
    selectedProfile = item;
    replace(status);
    if (item) {
      target.hidden = target.disabled = false;
      back.focus();
      void loadSchemas();
    } else {
      byId("workspace-name-field").hidden = nameInput.disabled = false;
      syncSubmit();
      nameInput.focus();
    }
  }

  function sourceRow(item) {
    const label = labels.get(item.id);
    const button = sourceChoice(label, () => chooseSource(item), item.mode !== "server");
    buttons.set(item.id, button);
    return element("li", {}, [button, working.actions(item, label)]);
  }

  function renderWorkspaceConnectionOptions(next) {
    sources = next;
    if (!dialog.open) return;
    if (sourceList.contains(document.activeElement) || sourceStatus.contains(document.activeElement)
        || document.activeElement === refresh) byId("new-workspace-title").focus();
    buttons.clear();
    refresh.disabled = Boolean(sources.loading);
    const ready = !sources.loading && !sources.error;
    const items = ready ? state.connections : [];
    labels = sourceDescriptions(items);
    filterWorkspaces();
    manage.hidden = !ready || items.length > 0;
    replace(sourceList, ...items.map(sourceRow));
    sourceList.hidden = !items.length;
    const message = sources.loading ? "Loading connections…" : sources.error
      ? errorPanel(new Error("Could not load connections."), { retryLabel: "Retry", onRetry: refreshSources })
      : sourceCount(items);
    replace(sourceStatus, message);
    if (!selectedProfile) return;
    if (!ready) {
      schemas.cancel();
      schema.setDisabled(true);
      replace(status, sources.loading ? "Checking access…" : "Connections unavailable. Go back or reload connections.");
      return syncSubmit();
    }
    const current = profile(selectedProfile.id);
    if (!current?.canInspect || current.mode !== "server" || current.revision !== selectedProfile.revision
        || current.database !== selectedProfile.database || current.backend !== selectedProfile.backend) {
      showSources(true);
      replace(sourceStatus, "Connection changed. Choose another source or reload connections.");
      return;
    }
    selectedProfile = current;
    void loadSchemas();
  }

  async function createWorkspace(event) {
    event.preventDefault();
    if (submit.disabled) return;
    const local = target.hidden;
    const name = nameInput.value.trim();
    const connectionId = selectedProfile?.id;
    const chosen = selectedProfile;
    const namespace = schema.getValue();
    if (!local && (!namespace || !schema.input.reportValidity())) return;
    if (local && !name) {
      nameInput.setCustomValidity("Enter a workspace name.");
      return nameInput.reportValidity();
    }
    const current = generation;
    form.inert = submitting = true;
    replace(status);
    syncSubmit();
    try {
      // A table edit or save can begin while the previous layout is flushing.
      const issue = navigationIssue() || (await flushLayoutBeforeTransition()
        ? navigationIssue() : "Save or reload the current layout first.");
      if (current !== generation) return;
      if (issue) {
        status.textContent = issue;
        return;
      }
      if (!local && (!chosen?.canInspect || chosen !== profile(connectionId) || sources.loading || sources.error)) {
        return replace(status, "Connection changed. Choose the connection and schema again.");
      }
      const result = local ? null : await api.openSchemaWorkspace({ connectionId, namespace });
      const workspace = local ? await api.createWorkspace({ name }) : result.workspace;
      remember(workspace);
      if (current !== generation) return;
      if (local) nameInput.value = "";
      if (!await enter(workspace) || local) return;
      if (result.created) {
        const tables = workspace.importSummary?.importedObjects?.tables ?? 0;
        const notes = workspace.importSummary?.issues?.length ?? 0;
        showToast(`Imported ${tables} ${tables === 1 ? "table" : "tables"}${notes ? ` · ${notes} import ${notes === 1 ? "note" : "notes"}` : ""}.`);
      } else showToast("Opened the saved design for this schema.");
    } catch (error) {
      if (current === generation) replace(status, errorPanel(error));
      else errorToast(error);
    } finally {
      form.inert = submitting = false;
      syncSubmit();
    }
  }

  const closeImport = bindDesignImport({
    api, state, signal, dialog, openDialog, navigationIssue, flushLayoutBeforeTransition, remember, openWorkspace, loadWorkspaces,
  });
  function openWorkspaces({ create = false, connection, discovery } = {}) {
    // A fresh open retires any in-flight import. Only a manager selection
    // can return to an already-open picker with the same discovery.
    if (!connection || !dialog.open) {
      closeImport();
      generation++;
      closeDetailsMenus();
      showSources();
      openDialog(dialog);
      if (!connection) refreshSources();
      else {
        // The manager already checked this inventory. Opening the target
        // rechecks the exact profile revision via namespace lookup or inspection.
        renderWorkspaceConnectionOptions(sources);
        if (connection.mode === "server") snapshots.refresh(discovery);
      }
      openLibrary(create);
    }
    if (connection) {
      buttons.get(connection.id)?.focus();
      chooseSource(connection);
    }
  }

  dialog.addEventListener("close", () => {
    if (dialog.open) return;
    generation++;
    schemas.cancel();
    schema.close();
  }, { signal });
  function resume() {
    if (!document.hidden && dialog.open && !snapshots.isOpen && !working.isOpen) refreshSources();
  }
  document.addEventListener("visibilitychange", resume, { signal });
  window.addEventListener("pageshow", event => { if (event.persisted) resume(); }, { signal });
  manage.addEventListener("click", openConnections, { signal });
  refresh.addEventListener("click", refreshSources, { signal });
  localDesign.addEventListener("click", () => chooseSource(null), { signal });
  back.addEventListener("click", () => showSources(true), { signal });
  nameInput.addEventListener("input", () => nameInput.setCustomValidity(""), { signal });
  schema.input.addEventListener("change", syncSubmit, { signal });
  form.addEventListener("submit", createWorkspace, { signal });
  byId("new-workspace-button").addEventListener("click", () => openWorkspaces({ create: true }), { signal });
  byId("workspaces-button").addEventListener("click", openWorkspaces, { signal });
  signal?.addEventListener("abort", () => {
    generation++;
    schemas.cancel();
    schema.destroy();
  }, { once: true });

  return { loadWorkspaces, openWorkspaces, remember, deleteWorkspaceRecord, renderWorkspaceConnectionOptions, renderDiagrams };
}
