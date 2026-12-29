import { element } from "#common/dom.js";
import { requestJson } from "#common/http.js";
import { createIconButton } from "#common/ui.js";
import { confirmAction } from "#common/confirmation.js";
import { namedAction } from "#common/named-action.js";
import { modelSelect, disposeSelects } from "./select.js";
import { draftExplore } from "./model-state.js";
import { previewOutputs, previewState, reconcilePreview, samePreview } from "./preview-state.js";

function icon(name, label, callback) {
  const button = createIconButton({ icon: name, label });
  button.onclick = callback; return button;
}

function nameDialog({ title, initial, onSave }) {
  return namedAction({ title, initial, onSave, inputLabel: "Preview name", submitLabel: "Save preview",
    description: "Saves query choices only. Model rules and source data stay unchanged. Results are never stored." });
}

/** Named query setups are independent records; the canvas/model remains shared. */
export function createPreviewLibrary({ host, getContext, applyExplore, isBlocked, signal, onPendingChange = () => {} }) {
  let modelId = null, records = [], activeId = "", baseline = null, working = null;
  let pending = false, loaded = false, ticket = 0, notice = "", error = "";
  function setPending(value) {
    if (pending === value) return;
    pending = value;
    onPendingChange(value);
  }
  const path = () => `/api/v1/schemoo/models/${encodeURIComponent(modelId)}/previews`;
  const current = () => {
    const { draft } = getContext();
    return draft ? previewState(draft) : null;
  };
  const active = () => records.find(preview => preview.id === activeId);
  const modified = () => {
    const { draft } = getContext();
    if (!baseline || !draft) return false;
    // A model save replaces the submitted choices with the server's expanded
    // defaults. Both representations describe the same saved preview.
    const query = draftExplore(draft), saved = active()?.explore;
    return !samePreview(query, draftExplore(baseline))
      && (!saved || saved === baseline || !samePreview(query, draftExplore(saved)));
  };
  const blocked = () => pending || isBlocked() || !loaded;
  function checkSave() {
    if (blocked()) throw new Error("Wait for the current operation to finish.");
    const { draft, model, definitionDirty } = getContext();
    if (definitionDirty) throw new Error("Save model changes before saving a named preview, so its fields and filters exist in the saved model.");
    const { issue } = previewOutputs(draft, model);
    if (issue) throw new Error(issue);
  }
  async function choose(id) {
    if (blocked() || id === activeId) { render(); return; }
    if (activeId && modified() && !await confirmAction({ title: "Switch preview?", message: "Discard the unsaved changes to this preview?",
      details: "Model rules and canvas layout edits will be kept.", confirmLabel: "Switch preview", onConfirm: async () => {} })) { render(); return; }
    if (!activeId) working = current();
    const selected = id ? records.find(preview => preview.id === id)?.explore : working;
    if (!selected) { render(); return; }
    const reconciled = reconcilePreview(selected, getContext().draft, getContext().catalog);
    activeId = id; baseline = selected; error = "";
    notice = reconciled.changed ? `${reconciled.removedOutputs} unavailable output${reconciled.removedOutputs === 1 ? "" : "s"} removed. Review and save this updated preview. Filters are kept for repair.` : "";
    applyExplore(reconciled.explore); render();
  }
  async function saveAs() {
    try { checkSave(); } catch (failure) { error = failure.message; render(); return; }
    const origin = modelId, explore = current();
    const names = new Set(records.map(p => p.name.toLocaleLowerCase()));
    let initial = active() ? `${active().name} copy` : "Preview";
    for (let n = 2; names.has(initial.toLocaleLowerCase()); n++) initial = `Preview ${n}`;
    await nameDialog({ title: "Save preview as", initial, onSave: async name => {
      checkSave(); if (modelId !== origin) throw new Error("The selected model changed. Close this dialog and try again.");
      setPending(true); update();
      try {
        const saved = await requestJson(path(), { method: "POST", body: { name, explore } });
        // Keep the submission separate so edits during the request stay dirty.
        records.push(saved); activeId = saved.id; baseline = explore; error = ""; notice = "Preview saved";
      } finally { setPending(false); render(); }
    } });
  }
  async function saveSelected() {
    try {
      checkSave(); const selected = active(); if (!selected) return;
      setPending(true); update();
      const explore = current();
      const saved = await requestJson(`${path()}/${selected.id}`, { method: "PUT", body: {
        expectedRevision: selected.revision, name: selected.name, explore: draftExplore(explore, selected.explore),
      } });
      records = records.map(record => record.id === saved.id ? saved : record); baseline = explore; notice = "Preview saved"; error = "";
    } catch (failure) { error = `${failure.message} Your preview edits are kept. Refresh the saved preview list to review newer changes before retrying.`; }
    finally { setPending(false); render(); }
  }
  async function removeSelected() {
    if (blocked() || !active()) return;
    const selected = active(), origin = modelId;
    const deleted = await confirmAction({ title: "Delete saved preview?", message: `Delete “${selected.name}”?`,
      details: "Only this saved query setup is removed. The model, other previews, and source data remain unchanged. Your current choices stay available as a working preview.",
      confirmLabel: "Delete preview", busyLabel: "Deleting…", onConfirm: async () => {
        if (modelId !== origin || blocked()) throw new Error("The model changed or is busy. Close this dialog and try again.");
        setPending(true); update();
        try { await requestJson(`${path()}/${selected.id}?expected_revision=${selected.revision}`, { method: "DELETE" }); }
        finally { setPending(false); render(); }
      } });
    if (deleted) { records = records.filter(record => record.id !== selected.id); activeId = ""; working = baseline = current(); notice = "Saved preview deleted; current choices kept"; error = ""; render(); }
  }
  let loading;
  signal?.addEventListener("abort", () => { ticket++; loading?.abort(); }, { once: true });
  async function load(id, reset = true) {
    loading?.abort();
    loading = new AbortController();
    const version = ++ticket;
    modelId = id; setPending(true); loaded = false; error = "";
    if (reset) { records = []; activeId = ""; working = baseline = current(); notice = ""; }
    render();
    if (!id) { setPending(false); render(); return; }
    try {
      const response = await requestJson(path(), { signal: loading.signal });
      if (version !== ticket) return;
      records = response.previews; loaded = true;
      // Never silently adopt a new revision as permission to overwrite it.
      if (!reset) {
        activeId = ""; working = baseline = current();
        notice = "List refreshed. Current choices kept as a working preview; open a saved preview to review its latest version.";
      }
    } catch (failure) { if (version === ticket) error = failure.message; }
    finally { if (version === ticket) { setPending(false); render(); } }
  }
  // Draft edits only change the action states and status, never the options.
  let controls;
  function update({ nameOnly = false } = {}) {
    if (!controls) return;
    const { select, save, add, remove, refresh, message } = controls;
    if (!nameOnly) controls.modified = modified();
    const dirty = controls.modified;
    select.inert = blocked();
    const { draft, model, definitionDirty: needsSave } = getContext();
    const invalid = draft && previewOutputs(draft, model).issue;
    save.disabled = blocked() || needsSave || !!invalid || !active() || !dirty;
    add.disabled = blocked() || needsSave || !!invalid;
    remove.disabled = blocked() || !active();
    refresh.disabled = pending || isBlocked();
    const status = notice === "Preview saved" && dirty ? "" : notice;
    message.className = error ? "warning" : "hint";
    message.setAttribute("role", error ? "alert" : "status");
    const hint = !dirty || needsSave || invalid || blocked() ? "" : active()
      ? "Modified preview · save changes or save as a copy"
      : "Use Save preview as to keep these choices as a named preview.";
    message.textContent = error || (pending ? "Loading or saving previews…" : status || hint);
  }

  function render() {
    disposeSelects(host);
    const select = modelSelect("Saved preview", [["", "Working preview"], ...records.map(p => [p.id, p.name])], activeId, id => void choose(id));
    const save = icon("save", "Save changes to selected preview", () => void saveSelected());
    const add = element("button", { type: "button", className: "ui-button", text: "Save preview as" });
    add.onclick = () => void saveAs();
    const remove = icon("delete", "Delete selected preview", () => void removeSelected());
    save.hidden = remove.hidden = !active();
    const refresh = icon("refresh", "Refresh saved preview list", () => void load(modelId, false));
    const message = element("p");
    controls = { select, save, add, remove, refresh, message };
    host.replaceChildren(element("div", { className: "saved-preview-controls" }, [
      select, element("div", { className: "actions" }, [save, add, remove, refresh]),
    ]), message);
    update();
  }
  return { load, update, isPending: () => pending };
}
