import { element, errorPanel, formatTimestamp, replace } from "#common/dom.js";
import { createSearchableSelect } from "#common/searchable-select.js";
import { closeDetailsMenus, createIconButton, createIconElement } from "#common/ui.js";
import { createLatestRequestController } from "./request-coordinator.js";
import { bindDesignImport } from "./design-import.js";
import { publicText, sourceCount, sourceDescriptions } from "./workspace-sources.js";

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
  const filter = byId("workspace-filter"), search = filter.closest("label");
  const list = byId("workspaces-list");
  const manage = byId("workspace-manage-connections");
  const rows = new Map();
  const count = byId("workspaces-count"), reload = byId("reload-workspaces-button");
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
  filter.before(pickerIcon("search"));

  const lists = createLatestRequestController();
  const schemas = createLatestRequestController();
  const profile = id => state.connections.find(item => item.id === id);
  let generation = 0;
  let loadError = null, lookup = null;
  let submitting = false;
  let sources = { loading: true };
  let labels = new Map();
  let selectedProfile = null;
  let needsDefaultSchema = true;

  function refreshSources() {
    const discovery = loadConnections();
    snapshots.refresh(discovery);
    working.refresh(discovery);
  }

  async function loadWorkspaces({ find } = {}) {
    if (find) { lookup = find; filter.value = find.name; byId("saved-workspaces").focus(); }
    const request = lists.begin();
    reload.disabled = true;
    loadError = null;
    renderWorkspaces();
    try {
      const workspaces = await api.listWorkspaces({ signal: request.signal });
      if (!request.isCurrent()) return;
      if (!Array.isArray(workspaces)) throw new Error("Could not read saved designs.");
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
    const label = labels.get(workspace.connectionId);
    const source = label ? `${label.engine} · ${label.name}` : sources.loading ? "Checking connection…" : "Unavailable connection";
    const target = [publicText(workspace.database), publicText(workspace.namespace)].filter(Boolean).join(".");
    return [source, target].filter(Boolean).join(" · ");
  }

  function renderWorkspaces() {
    if (!dialog.open) return;
    rows.clear();
    search.hidden = !lookup && !state.workspaces.length;
    if (reload.disabled || loadError) {
      count.textContent = "";
      replace(list, loadError
        ? errorPanel(loadError, { retryLabel: "Try again", onRetry: loadWorkspaces })
        : element("p", { text: "Loading workspaces…" }));
      return;
    }
    if (search.hidden) filter.value = "";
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
      const source = lookup ? lookup.description : describe(workspace);
      if (description.textContent !== source) description.textContent = source;
      card.hidden = lookup ? !lookup.matches(workspace) : Boolean(query && !card.querySelector("form") &&
        ![workspace.name, source].some(text => text.toLowerCase().includes(query)));
      if (!card.hidden) matches++;
    }
    count.textContent = lookup ? `· ${lookup.status}` : query ? `${matches} of ${rows.size}` : `(${rows.size})`;
    list.querySelector(".workspace-empty")?.remove();
    if (matches) return;
    const empty = element("div", { className: "workspace-empty" }, [
      pickerIcon(query ? "search" : "workspaces"),
      element("strong", { text: lookup?.empty ?? (query ? "No matching workspaces" : "Your designs will appear here") }),
    ]);
    if (query) {
      const clear = element("button", { className: "ui-button compact", type: "button", text: "Clear search" });
      clear.addEventListener("click", () => { lookup = null; filter.value = ""; filterWorkspaces(); filter.focus(); });
      empty.append(clear);
    }
    list.append(empty);
  }

  function workspaceRow(workspace) {
    const current = workspace.id === state.activeWorkspace?.id;
    const card = element("article", { className: workspace.connectionId ? "workspace-row connected" : "workspace-row" });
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
    if (reload.disabled || loadError) return loadWorkspaces();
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
    const { name, engine, source, reason, action } = labels.get(item.id);
    const button = element("button", { className: "workspace-source", type: "button", attrs: {
      "aria-label": [name, engine, source, action].join(", "),
      "aria-haspopup": item.mode !== "server" && !reason ? "dialog" : null,
    } }, [
      element("span", {}, [
        element("strong", { text: name }), element("span", { className: "workspace-engine", text: engine }),
        reason ? element("span", { className: "workspace-unavailable", text: reason }) : null,
        element("small", { text: source }),
      ]),
    ]);
    button.disabled = Boolean(reason);
    if (!reason) {
      button.append(pickerIcon("later"));
      button.addEventListener("click", () => chooseSource(item));
    }
    buttons.set(item.id, button);
    return element("li", {}, [button]);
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
  function openWorkspaces({ create = false } = {}) {
    closeImport();
    generation++;
    closeDetailsMenus();
    lookup = null;
    filter.value = "";
    showSources();
    openDialog(dialog);
    refreshSources();
    renderWorkspaces();
    if (!create && !search.hidden && matchMedia("(min-width: 781px) and (pointer: fine)").matches) filter.focus();
    else byId("new-workspace-title").focus();
  }

  dialog.addEventListener("close", () => {
    if (dialog.open) return;
    generation++;
    schemas.cancel();
    schema.close();
  }, { signal });
  reload.addEventListener("click", () => { void loadWorkspaces(); refreshSources(); }, { signal });
  function resume() {
    if (!document.hidden && dialog.open && !snapshots.isOpen && !working.isOpen) refreshSources();
  }
  document.addEventListener("visibilitychange", resume, { signal });
  window.addEventListener("pageshow", event => { if (event.persisted) resume(); }, { signal });
  filter.addEventListener("input", () => { lookup = null; filterWorkspaces(); }, { signal });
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
    lists.cancel();
    schemas.cancel();
    schema.destroy();
  }, { once: true });

  return { loadWorkspaces, openWorkspaces, remember, deleteWorkspaceRecord, renderWorkspaceConnectionOptions };
}
