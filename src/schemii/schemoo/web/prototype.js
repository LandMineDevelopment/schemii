import { setModelName, setEditorAvailable, resetEditor, renderDraftStatus, explainTools } from "./model-header.js";
import { getSavedModel, domainOptions } from "./model-api.js";
import { createQueryPreview } from "./query-preview.js";
import { createIconButton, initializeUi } from "#common/ui.js";
import { helpButton, helpHeading } from "./help.js";
import { importedDraft, staffingDraft } from "./model-draft.js";
import { openModelLibrary, confirmModelDeletion, refreshModelLibraryActions } from "./model-library.js";
import { createPreviewLibrary } from "./preview-library.js";
import { installProductNavigation } from "#common/product-navigation.js";
import { createModelAssistant } from "#common/model-assistant.js";
import { initializeExposureFromPreview } from "./model-state.js";
import { createModelSession } from "./model-session.js";
import { reviewModelImpact } from "./model-impact.js";
import { createModelGraph } from "./model-graph.js";
import { previewOutputs } from "./preview-state.js";
import { createPreviewValidation } from "./preview-validation.js";

const $ = id => document.getElementById(id);
const lifetime = new AbortController();
const { signal } = lifetime;
const session = createModelSession({
  async reviewDefinition(model, definition, reviewSignal) {
    $("draft-status").textContent = "Checking model impact…";
    const approved = await reviewModelImpact(model, definition, reviewSignal);
    if (approved && !reviewSignal.aborted) syncDraft();
    return approved;
  },
});
let busy = false, saving = false, needsSave = false;
const name = () => $("model-name").value.trim();
const dirty = () => session.dirty(name()) || !!document.querySelector(".measure-editor[open][data-modified]");
const blocked = () => busy || saving || session.opening || session.conflicted;
const context = () => ({
  model: session.model, draft: session.draft, catalog: session.catalog, definitionDirty: session.definitionDirty(name()),
  access: session.catalog?.previewAccess, name: name(),
  ready: Boolean(validation.plan && session.model && !blocked() && !session.definitionDirty(name())),
});
const loadDomainOptions = options => domainOptions(context(), options);
function showError(message = "") { $("error").textContent = message; $("error").hidden = !message; }

resetEditor();
const validation = createPreviewValidation(result => {
  graph.showValidation(result);
  query.enable(context().ready);
});
const query = createQueryPreview({
  signal, getContext: context, showError, syncTools: () => graph.syncInspectorTools(),
  setBusy(value) {
    if (signal.aborted) return;
    busy = value;
    $("model-shell").inert = value;
    document.querySelector(".topbar").inert = value;
    syncDraft();
  },
});
const graph = createModelGraph({ signal, query, validation, changed, showError, loadDomainOptions, getContext: context });
const previewLibrary = createPreviewLibrary({
  host: $("saved-previews"), signal,
  onPendingChange: () => { refreshModelLibraryActions(); syncDraft(); },
  getContext: context,
  isBlocked: () => blocked() || !session.model,
  applyExplore: graph.applyExplore,
});

function syncDraft({ layoutOnly = false, nameOnly = false } = {}) {
  if (!session.model || signal.aborted) return;
  query.enable(context().ready);
  needsSave = session.definitionDirty(name());
  renderDraftStatus({
    model: session.model, dirty: dirty(), needsSave,
    saving, conflicted: session.conflicted, blocked: blocked() || previewLibrary.isPending(),
  });
  const { draft, model } = session;
  if (!blocked() && draft.measure && !needsSave && previewOutputs(draft, model).issue) {
    const pending = session.pendingExplore();
    $("draft-status").textContent = pending ? "Explore unsaved · reselect a measure" : "Review measure in Explore";
    if (!session.pendingLayout()) $("save-model").disabled = true;
  }
  if (!layoutOnly) previewLibrary.update({ nameOnly });
}

function changed(event = {}) {
  if (!session.model || signal.aborted) return;
  session.track(event);
  if (!event.layoutOnly) {
    query.enable(false);
    const definitionDirty = session.definitionDirty(name());
    validation.schedule(session.model, session.draft, event.immediate, definitionDirty);
    graph.reflectEdit({ ...event, definitionStatus: definitionDirty !== needsSave });
  }
  syncDraft(event);
}

document.querySelector(".top-actions").prepend(helpButton("overview"));
$("graph-status").after(helpButton("connectionColors"));
$("relationship-count").parentElement.after(helpButton("cycles"));
$("root").before(helpHeading("Starting object", "root"));
$("field-count").parentElement.after(helpButton("fields"));
document.querySelector("#query-dock .dock-header .tabs").after(helpButton("preview"));
explainTools();
installProductNavigation(document.getElementById("product-navigation"), { activeProduct: "schemoo" });
const assistantButton = createIconButton({ icon: "assistant", label: "Open model assistant" });
assistantButton.id = "ai-assistant-button";
document.querySelector(".toolbar .tools").append(assistantButton);
const assistant = createModelAssistant({
  trigger: assistantButton,
  getModelId: () => session.model?.id || null,
  onModelChanged: async (id, revision, operations) => {
    if (session.opening || signal.aborted) return;
    const { model } = session;
    if (!model && id && operations?.some(item => item.operation === "create_model")) {
      await loadModel(id);
      return "Your first model is open. Continue building it in this conversation.";
    }
    if (id !== model?.id) return;
    session.cancelReview();
    if (operations?.length && operations.every(item => ["create_preview", "update_preview", "delete_preview"].includes(item.operation))) {
      if (previewLibrary.isPending()) return "Saved previews changed. Refresh the preview list after your current operation finishes.";
      await previewLibrary.load(id, false);
      return "Saved preview list refreshed. Your current query choices and model edits are preserved.";
    }
    if (operations?.some(item => item.operation === "delete_model")) {
      try { await getSavedModel(id, signal); }
      catch (error) {
        if (model !== session.model || session.opening || signal.aborted) return;
        if (error.status !== 404) throw error;
        session.markConflict(); syncDraft();
        return "The assistant deleted the saved model. The current canvas is preserved for reference. Open the model library to choose another model.";
      }
    }
    if (model !== session.model || session.opening || signal.aborted) return;
    if (dirty() || saving || busy) {
      session.markConflict(); syncDraft();
      return "The assistant saved model changes. Your local edits are preserved. Use Reload saved model to review the saved version when ready.";
    }
    await loadModel(id);
    return "Model refreshed with the assistant’s saved changes.";
  },
});
initializeUi();

function replaceDraft(factory) {
  if (!session.catalog || busy || saving || session.opening) return;
  if (!confirm("Replace the editable model? Save afterward to keep it. The warehouse will not be changed.")) return;
  try {
    session.replace(factory);
    validation.clear();
    graph.replaceDraft(session.draft);
    changed();
  } catch (error) { showError(error.message); }
}
$("reset").onclick=()=>replaceDraft(importedDraft); $("example").onclick=()=>replaceDraft(staffingDraft);

function confirmModelOpen() {
  if (busy || saving || previewLibrary.isPending()) throw new Error("Wait for the current operation to finish.");
  return !dirty() || confirm("Discard unsaved model, layout, and Explore changes?");
}
async function loadModel(id) {
  return confirmModelOpen() && loadConfirmedModel(id);
}

async function loadConfirmedModel(id, options = {}) {
  const pending = session.open(id, options);
  $("graph-status").classList.remove("has-cycles");
  $("graph-status").textContent = "Opening model…";
  refreshModelLibraryActions();
  validation.cancel();
  showError();
  setEditorAvailable(false);
  query.enable(false);
  try {
    if (!await pending || signal.aborted) return false;
  } catch (error) {
    if (signal.aborted) return false;
    refreshModelLibraryActions();
    setEditorAvailable(Boolean(session.model));
    if (session.model) {
      $("graph-status").textContent = "Checking relationships…";
      changed({ immediate: true });
    } else if (options.signal?.aborted) resetEditor();
    else $("graph-status").textContent = error.status === 403
      ? "Model access denied. Use Open models to choose another source."
      : "Model unavailable. Use Open models to try again.";
    if (options.signal?.aborted) return false;
    throw error;
  }
  refreshModelLibraryActions();
  validation.clear();
  const { model, catalog, draft } = session;
  setModelName(model.name);
  $("target").textContent = catalog.sourceName;
  $("limitations").textContent = catalog.notice;
  const storageKey=catalog.workspaceId ? `schemoo-prototype-v2:${catalog.workspaceId}` : null;
  let saved; try { saved=storageKey && JSON.parse(localStorage.getItem(storageKey)); } catch { /* Optional prototype import, never silently replace. */ }
  $("import-browser").hidden=!saved?.draft?.nodes?.length;
  $("import-browser").onclick=()=>replaceDraft(()=>{const imported=structuredClone(saved.draft);initializeExposureFromPreview(imported);return imported;});
  $("example").hidden=!catalog.tables.some(t=>t.name==="org_hier");
  graph.open(draft, catalog);
  const url=new URL(location.href); url.searchParams.set("model",model.id); history.replaceState(null,"",url);
  session.captureLayout();
  changed({ immediate: true });
  setEditorAvailable(true);
  void previewLibrary.load(model.id);
  void assistant.modelChanged();
  if (session.sourceNotice) showError(session.sourceNotice);
  else if (model.definition.sourceContract?.scope !== "model" && model.catalogFingerprint !== catalog.fingerprint) showError("The source schema changed. Your model is preserved. Review the labeled source changes before saving. Reload never replaces your model with a fresh import.");
  return true;
}

async function saveModel() {
  if (!session.model || blocked() || previewLibrary.isPending()) return;
  if (!$("model-name").value.trim()) { showError("Give the model a name before saving."); $("model-name").focus(); return; }
  saving=true; $("workbench").inert=true; $("model-name").disabled=true; syncDraft();
  validation.cancel();
  let cancelled = false;
  try {
    const renewed = await session.save(name());
    if (signal.aborted) return;
    if (renewed === null) {
      cancelled = true;
      if (session.model && !session.opening && !session.conflicted) {
        void validation.schedule(session.model, session.draft, true, session.definitionDirty(name()));
      }
      return;
    }
    showError();
    if (renewed) {
      graph.savedDraft(session.draft);
      session.captureLayout();
      session.track();
    }
    await validation.schedule(session.model, session.draft, true, session.definitionDirty(name()));
  } catch (error) {
    if (signal.aborted) return;
    if (session.conflicted) {
      validation.clear();
      graph.showConflict();
    } else {
      // Saving superseded the pending validation. Recheck the retained draft
      // against the last accepted revision, without retrying any writes.
      changed({ immediate: true });
    }
    showError(`${error.message} Your edits remain here. If another tab saved newer work, use Reload saved model to inspect it before trying again.`);
  } finally {
    saving = false;
    if (!signal.aborted) {
      $("workbench").inert = false;
      $("model-name").disabled = false;
      syncDraft();
      if (cancelled) $("save-model").focus({ preventScroll: true });
    }
  }
}

$("model-name").oninput = () => {
  session.cancelReview();
  setModelName($("model-name").value);
  if (needsSave !== session.definitionDirty(name())) {
    if (session.draft?.measure) return changed({ nameOnly: true, immediate: true });
    if (session.draft?.measures?.length) graph.refreshMeasures();
  }
  syncDraft({ nameOnly: true });
};
$("save-model").onclick=saveModel;
function openLibrary() {
  return openModelLibrary(loadConfirmedModel, {
    confirmOpen: confirmModelOpen,
    onAssistant: () => assistant.open(),
    canWrite: () => !busy && !saving && !session.opening && !previewLibrary.isPending(),
    onDeleted: deleted => { if (deleted.id === session.model?.id) clearDeletedModel(); },
  });
}
function clearDeletedModel() {
  validation.clear();
  session.clear();
  graph.clear();
  void previewLibrary.load(null);
  resetEditor();
  query.reset();
  query.maximize(false);
  showError();
  $("open-models").focus();
  const url=new URL(location.href);url.searchParams.delete("model");history.replaceState(null,"",url);
  void assistant.modelChanged();
}
$("open-models").onclick=()=>{if(!busy&&!saving)openLibrary();};
$("close-model-library").onclick=()=>$("model-library").close();
$("reload-model").onclick = async () => {
  try { await loadModel(session.model.id); } catch (error) { showError(error.message); }
};
$("delete-model").onclick = async () => {
  const { model } = session;
  if (!model || session.opening || busy || saving || previewLibrary.isPending()) return;
  if (await confirmModelDeletion(model, session.catalog.sourceName) && model === session.model && !signal.aborted) {
    clearDeletedModel();
    await openLibrary();
  }
};
window.addEventListener("beforeunload", event => {
  if (dirty()) { event.preventDefault(); event.returnValue = ""; }
});
let paused;
window.addEventListener("schemii:sessionchange", session.cancelReview, { signal });
window.addEventListener("pagehide", event => {
  session.cancelReview();
  if (event.persisted) {
    paused = validation.pending && session.draft;
    validation.cancel();
    return;
  }
  lifetime.abort();
  validation.clear();
  session.clear();
  $("model-library").close();
});
window.addEventListener("pageshow", () => {
  if (paused && paused === session.draft && !validation.pending) changed({ immediate: true });
  paused = null;
}, { signal });

try {
  const id=new URL(location.href).searchParams.get("model");
  if(id) await loadModel(id); else await openLibrary();
}catch(error){showError(error.message);$("target").textContent="Model unavailable";}
