import { element, errorPanel, formatTimestamp, replace } from "#common/dom.js";
import { createIconButton, createIconElement } from "#common/ui.js";
import { createLatestRequestController } from "./request-coordinator.js";
import { byId } from "./workspace-elements.js";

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

export function createWorkspaceLibrary({
  api, state, signal, dialog, askConfirmation, showToast, enter, describe, onRename, clearActiveWorkspace, refreshSources,
}) {
  const filter = byId("workspace-filter"), search = filter.closest("label");
  const list = byId("workspaces-list");
  const count = byId("workspaces-count"), reload = byId("reload-workspaces-button");
  const designs = element("div"), diagrams = element("div"), empty = element("div");
  const rows = new Map();
  const lists = createLatestRequestController();
  let loadError = null, lookup = null;
  let saved = [], diagramStatus = "", refocusDiagram;
  filter.before(pickerIcon("search"));
  list.append(designs, diagrams, empty);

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

  function renderWorkspaces() {
    if (!dialog.open) return;
    rows.clear();
    if (reload.disabled || loadError) {
      replace(designs, loadError
        ? errorPanel(loadError, { retryLabel: "Try again", onRetry: loadWorkspaces })
        : element("p", { text: "Loading workspaces…" }));
    } else replace(designs, ...state.workspaces.map(workspaceRow));
    filterWorkspaces();
  }

  // Diagrams have independent grants. Never replace a rename draft or an
  // expanded error in the other half of the library when a request finishes.
  function renderDiagrams({ entries, busy, message }) {
    const heading = byId("saved-workspaces");
    if (diagrams.contains(document.activeElement)) {
      refocusDiagram = saved.find(entry => entry.card.contains(document.activeElement))?.id;
      heading.focus();
    }
    saved = entries;
    diagramStatus = message;
    const status = message && element("p", { text: message, attrs: { role: "status" } });
    if (message && !busy) {
      const retry = element("button", { className: "ui-button compact", type: "button", text: "Reload diagrams" });
      retry.addEventListener("click", refreshSources);
      status.append(" ", retry);
    }
    replace(diagrams, status, ...entries.map(entry => entry.card));
    filterWorkspaces();
    if (refocusDiagram && !busy && document.activeElement === heading) {
      const restored = entries.find(entry => entry.id === refocusDiagram && !entry.card.hidden);
      if (restored) {
        restored.card.querySelector("button:not(.danger)")?.focus();
        refocusDiagram = null;
      }
    }
  }

  function filterWorkspaces() {
    if (!dialog.open) return;
    const total = rows.size + saved.length;
    const query = filter.value.trim().toLowerCase();
    search.hidden = !lookup && !total && !query;
    let matches = 0;
    for (const [workspace, { card, description, open, rename, remove }] of rows) {
      const source = lookup ? lookup.description : describe(workspace);
      if (description.textContent !== source) {
        description.textContent = source;
        const name = workspace.connectionId ? `${workspace.name}, ${source}` : workspace.name;
        open.setAttribute("aria-label", `${open.textContent} ${name}`);
        rename.setAttribute("aria-label", `Rename ${name}`);
        remove.setAttribute("aria-label", `Delete ${name}`);
      }
      card.hidden = lookup ? !lookup.matches(workspace) : Boolean(query && !card.querySelector("form") &&
        ![workspace.name, source].some(text => text.toLowerCase().includes(query)));
      if (!card.hidden) matches++;
    }
    for (const { card, text } of saved) {
      card.hidden = Boolean(lookup) || !text.toLowerCase().includes(query);
      if (!card.hidden) matches++;
    }
    count.textContent = lookup ? `· ${lookup.status}` : query ? `${matches} of ${total}` : `(${total})`;
    replace(empty);
    if (matches || reload.disabled || loadError || (!lookup && !total && diagramStatus)) return;
    const panel = element("div", { className: "workspace-empty" }, [
      pickerIcon(query ? "search" : "workspaces"),
      element("strong", { text: lookup?.empty ?? (query ? "No matching workspaces" : "Your designs will appear here") }),
    ]);
    if (query) {
      const clear = element("button", { className: "ui-button compact", type: "button", text: "Clear search" });
      clear.addEventListener("click", () => { lookup = null; filter.value = ""; filterWorkspaces(); filter.focus(); });
      panel.append(clear);
    }
    empty.append(panel);
  }

  function actionTarget(workspace) {
    return workspace.connectionId ? `“${workspace.name}” (${describe(workspace)})` : `“${workspace.name}”`;
  }

  function workspaceRow(workspace) {
    const current = workspace.id === state.activeWorkspace?.id;
    const card = element("article", { className: workspace.connectionId ? "workspace-row connected" : "workspace-row" });
    const heading = element("strong", { text: workspace.name });
    if (current) heading.append(element("span", { text: "Current" }));
    const description = element("span");
    const details = element("div", { className: "workspace-summary" }, [heading, description]);
    if (current && state.design) details.append(element("small", { text: `Open design revision ${state.design.revision}` }));
    details.append(element("small", {
      text: `${workspace.importSummary?.complete ? "Imported · " : ""}Workspace revision ${workspace.revision} · Workspace updated ${formatTimestamp(workspace.updatedAt)}`,
    }));
    const open = element("button", { className: "ui-button compact", type: "button", text: current ? "Reload" : "Open" });
    open.addEventListener("click", () => enter(workspace));
    const rename = createIconButton({ icon: "edit", label: "Rename workspace", className: "compact" });
    rename.addEventListener("click", () => editName(card, workspace, rename));
    const remove = createIconButton({ icon: "delete", label: "Delete workspace", className: "compact danger" });
    rows.set(workspace, { card, description, open, rename, remove });
    remove.addEventListener("click", () => askConfirmation({
      title: "Delete workspace",
      message: `Delete ${actionTarget(workspace)} and its design, history, baseline and layout? This leaves the database unchanged.`,
      label: "Delete workspace",
      callback: async () => {
        try {
          await deleteWorkspaceRecord(workspace);
          showToast("Workspace deleted.");
        } catch (error) {
          designs.prepend(errorPanel(error, { retryLabel: "Reload workspaces", onRetry: loadWorkspaces }));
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
    const label = element("label", { text: `Rename ${actionTarget(workspace)}`, attrs: { for: id } });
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

  reload.addEventListener("click", () => { void loadWorkspaces(); refreshSources(); }, { signal });
  filter.addEventListener("input", () => { lookup = null; filterWorkspaces(); }, { signal });
  signal?.addEventListener("abort", lists.cancel, { once: true });
  return {
    loadWorkspaces, remember, deleteWorkspaceRecord, renderDiagrams, filterWorkspaces,
    open(create) {
      lookup = refocusDiagram = null;
      filter.value = "";
      renderWorkspaces();
      if (!create && !search.hidden && matchMedia("(min-width: 781px) and (pointer: fine)").matches) filter.focus();
      else byId("new-workspace-title").focus();
    },
  };
}
