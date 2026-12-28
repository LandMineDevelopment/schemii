import { element, errorPanel, replace } from "#common/dom.js";
import { createDraftAnalysisLifecycle } from "./draft-analysis.js";
import { renderContract, routineSignature, triggerIdentity } from "./design-contracts.js";
import { saveDesignView, saveDesignType, saveDesignRoutine, saveDesignTrigger } from "./design-objects.js";
import { renderDesignViewStory } from "./view-story.js";
import { quoteSqlIdentifier } from "./sql-identifier.js";

export function createDesignEditorControllers({
  api, state, elements, isDesignWorkspace, showToast, openDialog, replaceActiveDesign, conflictPanel,
  updateDesignControls, updateHeader, syncWorkspaceNavigation, requestDesignObjectDeletion,
  resetViewOutput, renderTypesBrowser, renderFunctionsBrowser, selectedDesignTable, askConfirmation,
}) {
  const editorIds = { view: null, type: null, routine: null, trigger: null };
  const editors = {
    view: {
      dialog: elements.designViewDialog,
      read: () => [elements.designViewName.value, elements.designViewKind.value,
        elements.designViewDefinition.value,
        elements.designViewKind.value === "materialized_view" ? elements.designViewPopulate.checked : null],
    },
    type: { dialog: elements.designTypeDialog, read: () => [elements.designTypeDefinition.value] },
    routine: { dialog: elements.designRoutineDialog, read: () => [elements.designRoutineDefinition.value] },
    trigger: { dialog: elements.designTriggerDialog, read: () => [elements.designTriggerDefinition.value] },
  };
  const savedDrafts = new Map();
  let discardPending = false;
  const draftSnapshot = kind => JSON.stringify(editors[kind].read());
  const hasDraft = kind => editors[kind].dialog.open
    && savedDrafts.has(kind) && savedDrafts.get(kind) !== draftSnapshot(kind);

  function resetEditor(kind) {
    savedDrafts.delete(kind);
    editors[kind].source = null;
    draftAnalysis[kind].reset();
    editorIds[kind] = null;
  }

  function discardDrafts(kinds = Object.keys(editors)) {
    for (const kind of kinds) {
      resetEditor(kind);
      if (editors[kind].dialog.open) editors[kind].dialog.close();
    }
  }

  async function requestDiscardDrafts(kinds = Object.keys(editors)) {
    if (state.designSubmitting) {
      showToast("Wait for the design save to finish before leaving the editor.");
      return false;
    }
    if (discardPending) return false;
    const dirty = kinds.filter(hasDraft);
    if (dirty.length) {
      discardPending = true;
      const discard = await new Promise(resolve => askConfirmation({
        title: "Discard unsaved changes?",
        message: `Your unsaved ${dirty.join(", ")} ${dirty.length === 1 ? "draft has" : "drafts have"} not been saved to this design. Keep editing to preserve your changes.`,
        label: "Discard changes",
        cancelLabel: "Keep editing",
        callback: () => resolve(true),
        onCancel: () => resolve(false),
      }));
      discardPending = false;
      if (!discard) return false;
    }
    discardDrafts(kinds);
    return true;
  }

  function requestCloseDialog(dialog) {
    const kind = Object.keys(editors).find(key => editors[key].dialog === dialog);
    if (!kind) return false;
    void requestDiscardDrafts([kind]);
    return true;
  }

  function finishSavedDraft(kind, submittedDraft, objectId) {
    savedDrafts.set(kind, submittedDraft);
    // Edits made during the request belong to the next save.
    if (hasDraft(kind)) {
      editorIds[kind] = objectId;
      editors[kind].source = state.design;
      const label = kind[0].toUpperCase() + kind.slice(1);
      elements[`saveDesign${label}Button`].textContent = `Save ${kind}`;
      elements[`design${label}Title`].textContent = `Edit ${kind}`;
      replace(elements[`design${label}Status`], element("span", {
        text: "The submitted draft was saved. Your newer changes still need to be saved.",
      }));
      return false;
    }
    resetEditor(kind);
    editors[kind].dialog.close();
    return true;
  }

  let previewOutputOrdinal = null;
  const draftAnalysis = {
    view: createDraftAnalysisLifecycle({
      isActive: () => elements.designViewDialog.open,
      onChange: renderDesignViewPreview,
    }),
    type: createDraftAnalysisLifecycle({
      isActive: () => elements.designTypeDialog.open && Boolean(state.activeWorkspace),
      onChange: () => renderSource("type"),
    }),
    routine: createDraftAnalysisLifecycle({
      isActive: () => elements.designRoutineDialog.open && Boolean(state.activeWorkspace),
      onChange: () => renderSource("routine"),
    }),
    trigger: createDraftAnalysisLifecycle({
      isActive: () => elements.designTriggerDialog.open && Boolean(state.activeWorkspace),
      onChange: () => renderSource("trigger"),
    }),
  };

  function designViewDraft() {
    return {
      designId: editorIds.view,
      namespace: "desired",
      name: elements.designViewName.value.trim() || "new_view",
      catalogKind: elements.designViewKind.value,
      queryDefinition: elements.designViewDefinition.value,
      populateOnCreate: elements.designViewKind.value === "materialized_view"
        ? elements.designViewPopulate.checked
        : null,
    };
  }

  function renderDesignViewPreview() {
    const analysisState = draftAnalysis.view.snapshot();
    renderDesignViewStory(elements.designViewPreview, {
      view: designViewDraft(),
      analysis: analysisState.result,
      loading: analysisState.loading,
      error: analysisState.error,
      selectedOutputOrdinal: previewOutputOrdinal,
      onSelectOutput: output => {
        previewOutputOrdinal = output.ordinal;
        renderDesignViewPreview();
      },
      compact: true,
    });
  }

  async function analyzeDesignViewDraft() {
    const definition = elements.designViewDefinition.value.trim();
    const workspaceId = state.activeWorkspace.id;
    return api.analyzeDesignView(workspaceId, {
      viewId: editorIds.view,
      name: elements.designViewName.value.trim() || "new_view",
      definition,
    });
  }

  function scheduleDesignViewPreview(delay = 280) {
    draftAnalysis.view.schedule(analyzeDesignViewDraft, {
      wait: delay,
      canAnalyze: () => Boolean(elements.designViewDefinition.value.trim()),
    });
  }

  function updateDesignViewPopulation() {
    elements.designViewPopulationRow.hidden = elements.designViewKind.value !== "materialized_view";
    renderDesignViewPreview();
  }

  async function openDesignViewEditor(viewId = null) {
    if (!isDesignWorkspace() || !state.design || state.catalogLoading) return;
    const view = viewId ? state.design.content.views.find(item => item.id === viewId) : null;
    if (viewId && !view) {
      showToast("The selected view is no longer in this design.", { error: true });
      return;
    }
    const source = state.design;
    if (!await requestDiscardDrafts() || state.design !== source) return;
    editorIds.view = view?.id || null;
    draftAnalysis.view.reset();
    previewOutputOrdinal = null;
    elements.designViewForm.reset();
    replace(elements.designViewStatus);
    elements.designViewTitle.textContent = view ? `Edit ${view.name}` : "Create view";
    elements.designViewCopy.textContent = view
      ? "Change the query and Schemii will re-derive its relational meaning before anything is saved."
      : "Write one SELECT query. Schemii derives its result grain, relations, rules, and column lineage without contacting PostgreSQL.";
    elements.saveDesignViewButton.textContent = view ? "Save view" : "Create view";
    elements.designViewName.value = view?.name || "";
    elements.designViewKind.value = view?.kind || "view";
    elements.designViewPopulate.checked = view?.populateOnCreate !== false;
    const firstTable = state.design.content.tables[0];
    elements.designViewDefinition.value = view?.definition || (firstTable
      ? `SELECT\n    *\nFROM ${quoteSqlIdentifier(firstTable.name)}`
      : "SELECT\n    1 AS example");
    updateDesignViewPopulation();
    editors.view.source = source;
    savedDrafts.set("view", draftSnapshot("view"));
    openDialog(elements.designViewDialog);
    renderDesignViewPreview();
    scheduleDesignViewPreview(0);
    elements.designViewName.focus();
  }

  async function submitDesignView(event) {
    event.preventDefault();
    if (state.designSubmitting || !isDesignWorkspace() || !state.design) return;
    const submittedDraft = draftSnapshot("view");
    const editing = Boolean(editorIds.view);
    let result;
    try {
      result = saveDesignView(editors.view.source.content, {
        viewId: editorIds.view,
        name: elements.designViewName.value,
        kind: elements.designViewKind.value,
        populateOnCreate: elements.designViewPopulate.checked,
        definition: elements.designViewDefinition.value,
      });
    } catch (error) {
      replace(elements.designViewStatus, errorPanel(error));
      return;
    }
    state.designSubmitting = true;
    elements.saveDesignViewButton.disabled = true;
    updateDesignControls();
    replace(elements.designViewStatus, element("span", { text: "Validating the query and saving the desired view…" }));
    try {
      const design = await replaceActiveDesign(result.content, {
        selectedViewId: result.view.id, source: editors.view.source,
      });
      if (!design) return;
      finishSavedDraft("view", submittedDraft, result.view.id);
      resetViewOutput();
      syncWorkspaceNavigation("replace");
      showToast(`${editing ? "Updated" : "Created"} ${result.view.name} in design revision ${design.revision}.`);
    } catch (error) {
      replace(elements.designViewStatus, conflictPanel(error));
    } finally {
      state.designSubmitting = false;
      elements.saveDesignViewButton.disabled = false;
      updateHeader();
    }
  }

  function confirmDeleteDesignView(viewId) {
    requestDesignObjectDeletion(viewId, { statusTarget: elements.designViewStatus });
  }

  const sources = {
    type: {
      label: "Type", object: "designType", summary: "custom type", save: saveDesignType,
      analyze: api.analyzeDesignType, describe: analysis => `${analysis.kind} ${analysis.name}`,
      refresh: renderTypesBrowser, browser: elements.typesDialog,
    },
    routine: {
      label: "Routine", object: "routine", summary: "routine", save: saveDesignRoutine,
      analyze: api.analyzeDesignRoutine, describe: routineSignature,
      refresh: renderFunctionsBrowser, browser: elements.functionsDialog,
    },
    trigger: {
      label: "Trigger", object: "trigger", summary: "trigger", save: saveDesignTrigger,
      analyze: api.analyzeDesignTrigger, describe: triggerIdentity,
    },
  };

  function definitionFor(kind) {
    return elements[`design${sources[kind].label}Definition`].value.trim();
  }

  function renderSource(kind) {
    const panel = elements[`design${sources[kind].label}Preview`];
    renderContract(kind, panel, definitionFor(kind), draftAnalysis[kind].snapshot(), state.design);
  }

  function scheduleSource(kind, wait = 280) {
    draftAnalysis[kind].schedule(async () => {
      const definition = definitionFor(kind);
      const analysis = await sources[kind].analyze(state.activeWorkspace.id, { definition });
      return { analysis, definition };
    }, { wait, canAnalyze: () => Boolean(definitionFor(kind)) });
  }

  async function submitSource(event, kind) {
    event.preventDefault();
    if (state.designSubmitting || !isDesignWorkspace() || !state.design) return;
    const { label, summary, analyze, save, describe, object, refresh, browser } = sources[kind];
    const { source } = editors[kind];
    const id = editorIds[kind];
    const submitted = draftSnapshot(kind);
    const definition = definitionFor(kind);
    const button = elements[`saveDesign${label}Button`];
    const status = elements[`design${label}Status`];
    state.designSubmitting = true;
    button.disabled = true;
    updateDesignControls();
    replace(status, element("span", { text: `Deriving the contract and saving the ${summary}…` }));
    try {
      if (source !== state.design) throw new Error("The design changed. Reopen the editor before saving.");
      const analysis = await analyze(state.activeWorkspace.id, { definition });
      const result = save(source.content, { [`${kind}Id`]: id, definition });
      const table = kind === "trigger" && source.content.tables.find(item => item.name === analysis.relationName);
      const design = await replaceActiveDesign(result.content, { source, selectedTableId: table?.id ?? state.selectedTableId });
      if (!design) return;
      const closed = finishSavedDraft(kind, submitted, result[object].id);
      refresh?.();
      if (browser && closed) openDialog(browser);
      showToast(`${id ? "Updated" : "Created"} ${describe(analysis)} in design revision ${design.revision}.`);
    } catch (error) {
      replace(status, conflictPanel(error));
    } finally {
      state.designSubmitting = false;
      button.disabled = false;
      updateHeader();
    }
  }

  async function openDesignTypeEditor(typeId = null) {
    if (!isDesignWorkspace() || !state.design || state.catalogLoading) return;
    const designType = typeId ? (state.design.content.types || []).find(item => item.id === typeId) : null;
    if (typeId && !designType) {
      showToast("The selected type is no longer in this design.", { error: true });
      return;
    }
    const source = state.design;
    if (!await requestDiscardDrafts() || state.design !== source) return;
    editorIds.type = designType?.id || null;
    draftAnalysis.type.reset();
    elements.designTypeForm.reset();
    replace(elements.designTypeStatus);
    elements.designTypeTitle.textContent = designType ? `Edit ${designType.name}` : "Create enum or domain";
    elements.saveDesignTypeButton.textContent = designType ? "Save type" : "Create type";
    elements.designTypeDefinition.value = designType?.definition || "CREATE TYPE order_status AS ENUM (\n    'draft',\n    'submitted',\n    'fulfilled',\n    'cancelled'\n);";
    editors.type.source = source;
    savedDrafts.set("type", draftSnapshot("type"));
    openDialog(elements.designTypeDialog);
    renderSource("type");
    scheduleSource("type", 0);
    elements.designTypeDefinition.focus();
  }

  function confirmDeleteDesignType(typeId) {
    requestDesignObjectDeletion(typeId, { statusTarget: elements.designTypeStatus });
  }

  async function openDesignRoutineEditor(routineId = null) {
    if (!isDesignWorkspace() || !state.design || state.catalogLoading) return;
    const routine = routineId ? state.design.content.functions.find(item => item.id === routineId) : null;
    if (routineId && !routine) {
      showToast("The selected routine is no longer in this design.", { error: true });
      return;
    }
    const source = state.design;
    if (!await requestDiscardDrafts() || state.design !== source) return;
    editorIds.routine = routine?.id || null;
    draftAnalysis.routine.reset();
    elements.designRoutineForm.reset();
    replace(elements.designRoutineStatus);
    elements.designRoutineTitle.textContent = routine ? `Edit ${routine.name}` : "Create function or procedure";
    elements.saveDesignRoutineButton.textContent = routine ? "Save routine" : "Create routine";
    elements.designRoutineDefinition.value = routine?.definition || "";
    editors.routine.source = source;
    savedDrafts.set("routine", draftSnapshot("routine"));
    openDialog(elements.designRoutineDialog);
    renderSource("routine");
    if (routine) scheduleSource("routine", 0);
    elements.designRoutineDefinition.focus();
  }

  function confirmDeleteDesignRoutine(routineId) {
    requestDesignObjectDeletion(routineId, { statusTarget: elements.designRoutineStatus });
  }

  function defaultTriggerDefinition(relationName) {
    if (!relationName) return "";
    const triggerRoutine = state.design.content.functions.find(routine => (
      routine.kind === "function"
      && routine.identityArguments === ""
      && routine.returnType?.toLocaleLowerCase() === "trigger"
    ));
    const functionName = triggerRoutine?.name || `handle_${relationName.replaceAll(/[^a-zA-Z0-9_]+/g, "_")}_change`;
    return [
      `CREATE TRIGGER ${quoteSqlIdentifier(`${relationName}_changed`)}`,
      `AFTER INSERT OR UPDATE OR DELETE ON ${quoteSqlIdentifier(relationName)}`,
      "FOR EACH ROW",
      `EXECUTE FUNCTION ${quoteSqlIdentifier(functionName)}();`,
    ].join("\n");
  }

  async function openDesignTriggerEditor(triggerId = null, relationName = null) {
    if (!isDesignWorkspace() || !state.design || state.catalogLoading) return;
    const trigger = triggerId ? (state.design.content.triggers || []).find(item => item.id === triggerId) : null;
    if (triggerId && !trigger) {
      showToast("The selected trigger is no longer in this design.", { error: true });
      return;
    }
    const fallbackRelation = relationName || selectedDesignTable()?.name || state.design.content.tables[0]?.name || state.design.content.views[0]?.name || null;
    if (!trigger && !fallbackRelation) {
      showToast("Create a table or view before adding a trigger.", { error: true });
      return;
    }
    const source = state.design;
    if (!await requestDiscardDrafts() || state.design !== source) return;
    editorIds.trigger = trigger?.id || null;
    draftAnalysis.trigger.reset();
    elements.designTriggerForm.reset();
    replace(elements.designTriggerStatus);
    elements.designTriggerTitle.textContent = trigger ? `Edit ${trigger.name}` : "Create trigger";
    elements.saveDesignTriggerButton.textContent = trigger ? "Save trigger" : "Create trigger";
    elements.deleteDesignTriggerButton.hidden = !trigger;
    elements.designTriggerDefinition.value = trigger?.definition || defaultTriggerDefinition(fallbackRelation);
    editors.trigger.source = source;
    savedDrafts.set("trigger", draftSnapshot("trigger"));
    openDialog(elements.designTriggerDialog);
    renderSource("trigger");
    scheduleSource("trigger", 0);
    elements.designTriggerDefinition.focus();
  }

  function confirmDeleteDesignTrigger(trigger) {
    const triggerId = trigger?.designId || trigger?.id || editorIds.trigger;
    requestDesignObjectDeletion(triggerId, { statusTarget: elements.designTriggerStatus });
  }

  const bindings = new AbortController();
  const listen = (node, type, action) => node.addEventListener(type, action, { signal: bindings.signal });
  for (const [kind, { dialog }] of Object.entries(editors)) {
    listen(dialog, "cancel", event => {
      event.preventDefault();
      requestCloseDialog(dialog);
    });
    listen(dialog, "close", () => { if (!dialog.open) resetEditor(kind); });
  }
  listen(elements.createViewTool, "click", () => openDesignViewEditor());
  listen(elements.designViewForm, "submit", submitDesignView);
  listen(elements.designViewName, "input", () => scheduleDesignViewPreview());
  listen(elements.designViewDefinition, "input", () => scheduleDesignViewPreview());
  listen(elements.designViewKind, "change", updateDesignViewPopulation);
  listen(elements.designViewPopulate, "change", renderDesignViewPreview);
  for (const [kind, { label }] of Object.entries(sources)) {
    listen(elements[`design${label}Form`], "submit", event => submitSource(event, kind));
    listen(elements[`design${label}Definition`], "input", () => scheduleSource(kind));
  }
  listen(elements.createFunctionButton, "click", () => {
    elements.functionsDialog.close();
    openDesignRoutineEditor();
  });
  listen(elements.createTypeButton, "click", () => {
    elements.typesDialog.close();
    openDesignTypeEditor();
  });
  listen(elements.createTriggerButton, "click", () => {
    elements.objectsDialog.close();
    openDesignTriggerEditor();
  });
  listen(elements.deleteDesignTriggerButton, "click", async () => {
    const id = editorIds.trigger;
    if (await requestDiscardDrafts(["trigger"])) confirmDeleteDesignTrigger({ id });
  });

  return {
    get hasDraft() { return Object.keys(editors).some(hasDraft); },
    requestDiscardDrafts, discardDrafts, requestCloseDialog,
    openDesignViewEditor, confirmDeleteDesignView,
    openDesignTypeEditor, confirmDeleteDesignType,
    openDesignRoutineEditor, confirmDeleteDesignRoutine,
    openDesignTriggerEditor, confirmDeleteDesignTrigger,
    destroy() {
      bindings.abort();
      for (const kind of Object.keys(editors)) resetEditor(kind);
    },
  };
}
