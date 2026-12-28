import { element, errorPanel, formatTimestamp, replace } from "#common/dom.js";
import { createSearchableSelect } from "#common/searchable-select.js";
import { closeDetailsMenus, createIconButton, createIconElement } from "#common/ui.js";
import { createLatestRequestController } from "./request-coordinator.js";
import { sourceLabels } from "./workspace-state.js";

const byId = id => document.getElementById(id);

function pickerIcon(name) {
  const icon = createIconElement(name);
  icon.classList.add("ui-leading-icon");
  return icon;
}

function importNotes(issues) {
  const details = element("details", { className: "workspace-import-review" });
  details.append(element("summary", { text: `Review ${issues.length} import ${issues.length === 1 ? "note" : "notes"}` }));
  details.append(element("ul", {}, issues.map(issue => element("li", {}, [
    element("strong", { text: issue.objectName }),
    element("span", { text: issue.reason }),
  ]))));
  return details;
}

export function createWorkspacePicker({
  api, state, signal, openDialog, askConfirmation, showToast, errorToast, openConnections,
  openWorkspace, flushLayoutBeforeTransition, navigationIssue, clearActiveWorkspace, onRename, snapshots, working, loadConnections,
}) {
  const dialog = byId("workspaces-dialog");
  const filter = byId("workspace-filter");
  const list = byId("workspaces-list");
  const search = filter.closest("label");
  const manage = byId("workspace-manage-connections");
  const rows = new Map();
  const count = byId("workspaces-count");
  const reload = byId("reload-workspaces-button");
  const form = byId("workspace-form");
  const submit = byId("create-workspace-button");
  const status = byId("workspace-form-status");
  const nameInput = byId("workspace-name");
  const connection = byId("workspace-connection");
  const target = byId("workspace-target");
  const schema = createSearchableSelect({
    label: "PostgreSQL schema", options: [], required: true, preserveInvalidInput: true,
    noResultsText: "No matching schemas",
  });
  byId("workspace-namespace-picker").append(schema.root);
  filter.before(pickerIcon("search"));

  const lists = createLatestRequestController();
  const schemas = createLatestRequestController();
  const profile = id => state.connections.find(item => item.id === id);
  let generation = 0;
  let loadError = null;
  let submitting = false;
  let sources = { loading: true };
  let selectedProfile = null;
  let needsDefaultSchema = true;

  function refreshSources() {
    const discovery = loadConnections();
    snapshots.refresh(discovery);
    working.refresh(discovery);
  }

  async function loadWorkspaces() {
    const request = lists.begin();
    reload.disabled = true;
    loadError = null;
    renderWorkspaces();
    try {
      const workspaces = await api.listWorkspaces({ signal: request.signal });
      if (!request.isCurrent()) return;
      state.workspaces = workspaces;
      state.workspacesLoaded = true;
    } catch (error) {
      if (!request.isCurrent()) return;
      loadError = error;
      state.workspacesLoaded = false;
    } finally {
      const current = request.isCurrent();
      request.finish();
      if (current) {
        reload.disabled = false;
        renderWorkspaces();
      }
    }
  }

  function describe(workspace) {
    if (!workspace.connectionId) return "Local design";
    const label = profile(workspace.connectionId)?.name || "Unavailable connection";
    return `PostgreSQL · ${label} · ${workspace.database}.${workspace.namespace}`;
  }

  function renderWorkspaces() {
    if (!dialog.open) return;
    rows.clear();
    search.hidden = !state.workspaces.length;
    if (reload.disabled || loadError) {
      count.textContent = "";
      replace(list, loadError
        ? errorPanel(loadError, { retryLabel: "Try again", onRetry: loadWorkspaces })
        : element("p", { text: "Loading workspaces…" }));
      return;
    }
    if (!state.workspaces.length) filter.value = "";
    replace(list, ...state.workspaces.map(workspaceRow));
    filterWorkspaces();
  }

  // Connection discovery can finish while a rename or an error disclosure is
  // active. Update only the affected descriptions and filter membership.
  function filterWorkspaces() {
    if (!dialog.open || reload.disabled || loadError) return;
    const query = filter.value.trim().toLowerCase();
    let matches = 0;
    for (const [workspace, { card, description }] of rows) {
      const source = describe(workspace);
      if (description.textContent !== source) description.textContent = source;
      card.hidden = Boolean(query && !card.querySelector("form") &&
        ![workspace.name, source].some(text => text.toLowerCase().includes(query)));
      if (!card.hidden) matches++;
    }
    count.textContent = query ? `${matches} of ${rows.size}` : `(${rows.size})`;
    list.querySelector(".workspace-empty")?.remove();
    if (matches) return;
    const empty = element("div", { className: "workspace-empty" }, [
      pickerIcon(query ? "search" : "workspaces"),
      element("strong", { text: query ? "No matching workspaces" : "Your designs will appear here" }),
    ]);
    if (query) {
      const clear = element("button", { className: "ui-button compact", type: "button", text: "Clear search" });
      clear.addEventListener("click", () => { filter.value = ""; filterWorkspaces(); filter.focus(); });
      empty.append(clear);
    }
    list.append(empty);
  }

  function workspaceRow(workspace) {
    const current = workspace.id === state.activeWorkspace?.id;
    const card = element("article", { className: workspace.connectionId ? "workspace-row postgres" : "workspace-row" });
    const heading = element("strong", { text: workspace.name });
    if (current) heading.append(element("span", { text: "Current" }));
    const description = element("span");
    rows.set(workspace, { card, description });
    const details = element("div", { className: "workspace-summary" }, [heading, description]);
    if (current && state.design) details.append(element("small", { text: `Open design revision ${state.design.revision}` }));
    details.append(element("small", {
      text: `${workspace.importSummary?.complete ? "Imported · " : ""}Workspace revision ${workspace.revision} · Workspace updated ${formatTimestamp(workspace.updatedAt)}`,
    }));
    const open = element("button", { className: "ui-button compact", type: "button", text: current ? "Reload" : "Open" });
    open.setAttribute("aria-label", `${open.textContent} ${workspace.name}`);
    open.addEventListener("click", () => enter(workspace));
    const rename = createIconButton({ icon: "edit", label: `Rename ${workspace.name}`, tooltip: "Rename workspace", className: "compact" });
    rename.addEventListener("click", () => editName(card, workspace, rename));
    const remove = createIconButton({ icon: "delete", label: `Delete ${workspace.name}`, tooltip: "Delete workspace", className: "compact danger" });
    remove.addEventListener("click", () => askConfirmation({
      title: "Delete workspace",
      message: `Delete “${workspace.name}” and its design, history, baseline and layout? This leaves the database unchanged.`,
      label: "Delete workspace",
      callback: async () => {
        try {
          await deleteWorkspaceRecord(workspace);
          showToast("Workspace deleted.");
        } catch (error) {
          list.prepend(errorPanel(error, { retryLabel: "Reload workspaces", onRetry: loadWorkspaces }));
        }
      },
    }));
    card.append(pickerIcon(workspace.connectionId ? "database" : "tables"), details,
      element("div", { className: "workspace-actions" }, [open, rename, remove]));
    const issues = workspace.importSummary?.issues;
    if (issues?.length) card.append(importNotes(issues));
    return card;
  }

  function editName(card, workspace, rename) {
    const previous = [...card.children];
    const id = `rename-${workspace.id}`;
    const label = element("label", { text: `Rename “${workspace.name}”`, attrs: { for: id } });
    const input = element("input", { type: "text", attrs: { id, value: workspace.name, required: "", maxlength: 128 } });
    const save = createIconButton({ icon: "save", label: "Save workspace name" });
    save.type = "submit";
    const cancel = createIconButton({ icon: "close", label: "Cancel rename" });
    const errorBox = element("div", { attrs: { role: "status" } });
    const editor = element("form", { className: "workspace-rename-form" }, [label, input, save, cancel, errorBox]);
    cancel.addEventListener("click", () => {
      replace(card, ...previous);
      filterWorkspaces();
      (card.hidden ? filter : rename).focus();
    });
    editor.addEventListener("keydown", event => {
      if (event.key !== "Escape") return;
      event.preventDefault();
      event.stopPropagation();
      cancel.click();
    });
    input.addEventListener("input", () => input.setCustomValidity(""));
    editor.addEventListener("submit", async event => {
      event.preventDefault();
      if (save.disabled) return;
      const name = input.value.trim();
      if (!name) {
        input.setCustomValidity("Enter a workspace name.");
        input.reportValidity();
        return;
      }
      input.disabled = save.disabled = cancel.disabled = true;
      try {
        const updated = await api.renameWorkspace(workspace.id, { name, expectedRevision: workspace.revision });
        if (state.activeWorkspace?.id === updated.id) onRename(updated);
        remember(updated);
        showToast("Workspace renamed.");
      } catch (error) {
        replace(errorBox, errorPanel(error, { retryLabel: "Reload workspaces", onRetry: loadWorkspaces }));
      } finally {
        input.disabled = save.disabled = cancel.disabled = false;
      }
    });
    replace(card, editor);
    input.select();
    input.focus();
  }

  function remember(workspace) {
    const index = state.workspaces.findIndex(item => item.id === workspace.id);
    if (index < 0) state.workspaces.unshift(workspace);
    else state.workspaces[index] = workspace;
    renderWorkspaces();
  }

  async function deleteWorkspaceRecord(workspace) {
    await api.deleteWorkspace(workspace.id, workspace.revision);
    state.workspaces = state.workspaces.filter(item => item.id !== workspace.id);
    if (state.activeWorkspace?.id === workspace.id) clearActiveWorkspace();
    renderWorkspaces();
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
    submit.hidden = !target.hidden && !manage.hidden;
    submit.disabled = submitting || (!target.hidden && (schema.input.disabled || !schema.getValue()));
    submit.textContent = submitting ? "Opening…" : target.hidden ? "Create design" : "Open schema";
  }

  async function loadSchemas() {
    const request = schemas.begin();
    const selected = profile(connection.value);
    if (selected?.id !== selectedProfile?.id || selected?.revision !== selectedProfile?.revision) {
      schema.setValue("");
      schema.setOptions([]);
      needsDefaultSchema = true;
    }
    selectedProfile = selected;
    replace(status);
    byId("workspace-profile-name").textContent = selected ? sourceLabels(state.connections)(selected) : "Select a connection";
    byId("workspace-database").textContent = selected ? `Database · ${selected.database} · ${selected.username}@${selected.host}:${selected.port}` : "";
    schema.setDisabled(true);
    schema.input.placeholder = selected ? "Loading schemas…" : "Select a connection first";
    syncSubmit();
    try {
      if (!selected?.canInspect || target.hidden) return;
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

  function renderWorkspaceConnectionOptions(next = sources) {
    sources = next;
    if (!dialog.open) return;
    if (!sources.loading && !sources.error) filterWorkspaces();
    if (target.hidden) return;
    if (sources.loading || sources.error) {
      schemas.cancel();
      schema.setDisabled(true);
      byId("workspace-profiles").hidden = manage.hidden = true;
      byId("workspace-import-hint").textContent = sources.loading ? "Loading connections…" : "";
      replace(status, sources.error && errorPanel(sources.error, { retryLabel: "Retry", onRetry: refreshSources }));
      return syncSubmit();
    }
    const choices = state.connections.filter(item => item.canInspect);
    const available = choices.length > 0;
    byId("workspace-profiles").hidden = connection.disabled = !available;
    manage.hidden = available;
    byId("workspace-import-hint").textContent = available
      ? "Open your saved design or import this schema. Edits stay in Schemii until you apply a migration."
      : "Add a PostgreSQL connection to import a schema.";
    const label = sourceLabels(choices);
    replace(connection, new Option("Select a connection", ""), ...choices.map(item =>
      new Option(`${label(item)} · ${item.database} · ${item.username}@${item.host}:${item.port}`, item.id)));
    if (selectedProfile) {
      const current = choices.find(item => item.id === selectedProfile.id);
      if (current?.revision === selectedProfile.revision && current.database === selectedProfile.database) connection.value = current.id;
    } else if (choices.length === 1) connection.value = choices[0].id;
    void loadSchemas();
  }

  function chooseSource() {
    const local = form.elements.source.value === "detached";
    target.hidden = target.disabled = local;
    byId("workspace-name-field").hidden = nameInput.disabled = !local;
    replace(status);
    if (local) {
      schemas.cancel();
      schema.close();
    } else renderWorkspaceConnectionOptions();
    syncSubmit();
  }

  async function createWorkspace(event) {
    event.preventDefault();
    if (submit.disabled) return;
    const local = target.hidden;
    const name = nameInput.value.trim();
    const connectionId = connection.value;
    const chosen = selectedProfile;
    const namespace = schema.getValue();
    if (!local && (!namespace || !schema.input.reportValidity())) return;
    if (local && !name) {
      nameInput.setCustomValidity("Enter a workspace name.");
      nameInput.reportValidity();
      return;
    }
    const current = generation;
    submitting = true;
    form.inert = true;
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
        status.textContent = "Connection changed. Choose the connection and schema again.";
        return;
      }
      const result = local ? null : await api.openPostgresWorkspace({ connectionId, namespace });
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
      submitting = false;
      form.inert = false;
      syncSubmit();
    }
  }

  function openWorkspaces({ create = false } = {}) {
    generation++;
    closeDetailsMenus();
    filter.value = "";
    if (create) form.elements.source.value = "detached";
    openDialog(dialog);
    refreshSources();
    chooseSource();
    renderWorkspaces();
    if (create) nameInput.focus();
    else if (state.workspaces.length && matchMedia("(min-width: 781px) and (pointer: fine)").matches) filter.focus();
  }

  dialog.addEventListener("close", () => {
    if (dialog.open) return;
    generation++;
    schemas.cancel();
    schema.close();
  }, { signal });
  reload.addEventListener("click", loadWorkspaces, { signal });
  reload.addEventListener("click", refreshSources, { signal });
  function resume() {
    if (!document.hidden && dialog.open && !snapshots.isOpen && !working.isOpen) refreshSources();
  }
  document.addEventListener("visibilitychange", resume, { signal });
  window.addEventListener("pageshow", event => { if (event.persisted) resume(); }, { signal });
  filter.addEventListener("input", filterWorkspaces, { signal });
  manage.addEventListener("click", openConnections, { signal });
  byId("workspace-mode").addEventListener("change", chooseSource, { signal });
  nameInput.addEventListener("input", () => nameInput.setCustomValidity(""), { signal });
  connection.addEventListener("change", loadSchemas, { signal });
  schema.input.addEventListener("change", syncSubmit, { signal });
  form.addEventListener("submit", createWorkspace, { signal });
  byId("new-workspace-button").addEventListener("click", () => openWorkspaces({ create: true }), { signal });
  byId("workspaces-button").addEventListener("click", openWorkspaces, { signal });
  signal?.addEventListener("abort", () => {
    generation++;
    lists.cancel();
    schemas.cancel();
    schema.destroy();
  }, { once: true });

  return { loadWorkspaces, openWorkspaces, deleteWorkspaceRecord, renderWorkspaceConnectionOptions };
}
