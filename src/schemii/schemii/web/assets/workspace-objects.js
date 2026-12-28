import { replace } from "#common/dom.js";
import { allViews, renderFunctions, renderObjects, renderTypes } from "./catalog.js";
import { renderRelationBrowser } from "./relation-browser.js";
import { createLatestRequestController } from "./request-coordinator.js";

export function createObjectBrowsers({
  signal, elements, api, getContext, designEditors, views, openDialog, onPreview, onTable, onView, canReview, notify,
}) {
  let typeFilter = "all";
  let updateAnalysis;
  const requests = createLatestRequestController();
  const { functionsDialog, typesDialog, objectsDialog, objectsSearch, objectsList, objectsCount } = elements;
  let live = {};
  let searchTimer;
  let target;

  function showTypes() {
    const { catalog } = getContext();
    const desired = catalog?.source === "design";
    elements.createTypeButton.hidden = !desired;
    const result = renderTypes(
      elements.typesList,
      catalog,
      elements.typesSearch.value,
      typeFilter,
      {
        onEdit: desired ? designType => {
          elements.typesDialog.close();
          designEditors.openDesignTypeEditor(designType.designId);
        } : null,
        onDelete: desired ? designType => {
          elements.typesDialog.close();
          designEditors.confirmDeleteDesignType(designType.designId);
        } : null,
      },
    );
    elements.typesCount.textContent = catalog
      ? `${result.shown} shown · ${result.matching} matching · ${result.total} designed`
      : "No design loaded";
  }

  function showFunctions() {
    const { catalog } = getContext();
    const desired = catalog?.source === "design";
    elements.functionsSource.textContent = desired ? "Desired schema" : "Live PostgreSQL catalog";
    elements.functionsCopy.textContent = desired
      ? "Create and inspect source-first routines. Every displayed contract is derived from its saved PostgreSQL statement."
      : "Definitions are read-only and come from the open workspace catalog.";
    elements.createFunctionButton.hidden = !desired;
    const result = renderFunctions(elements.functionsList, catalog, elements.functionsSearch.value, {
      onEdit: desired ? routine => {
        elements.functionsDialog.close();
        designEditors.openDesignRoutineEditor(routine.designId);
      } : null,
      onDelete: desired ? routine => {
        elements.functionsDialog.close();
        designEditors.confirmDeleteDesignRoutine(routine.designId);
      } : null,
    });
    const source = desired ? "designed" : "live";
    elements.functionsCount.textContent = catalog ? `${result.shown} shown · ${result.matching} matching · ${catalog.functions.length} ${source}` : "No catalog loaded";
  }

  function openObject(object) {
    objectsDialog.close();
    if (object.target === "table") onTable(object.table);
    else if (object.target === "view") onView(object.view);
    else if (object.target === "trigger") designEditors.openDesignTriggerEditor(object.trigger.designId);
    else if (object.target === "type") designEditors.openDesignTypeEditor(object.designType.designId);
    else {
      showFunctions();
      openDialog(functionsDialog);
    }
  }

  function openLive(relation) {
    const { catalog } = getContext();
    if (relation.kind === "view" || relation.kind === "materialized_view") {
      const view = allViews(catalog).find(item => item.name === relation.name && item.catalogKind === relation.kind);
      if (view) return openObject({ target: "view", view });
    } else if (catalog.tables.some(table => table.name === relation.name)) {
      return openObject({ target: "table", table: relation.name });
    }
    notify("Refresh the workspace catalog to inspect this relation.", { error: true });
  }

  function showObjects() {
    const { catalog } = getContext();
    const desired = catalog?.source === "design";
    objectsSearch.disabled = !catalog;
    elements.objectsSource.textContent = !catalog ? "Workspace catalog" : desired ? "Desired schema" : "Live PostgreSQL catalog";
    elements.objectsCopy.textContent = !catalog ? "Browse tables, views, constraints and routines." : desired
      ? "Search types, relations, constraints, routines, and source-derived triggers from the same desired schema used by the canvas."
      : "Search live tables and views, open their existing inspector or query story, or preview a bounded page of rows.";
    elements.createTriggerButton.hidden = !desired;
    elements.reviewMigrationButton.disabled = !canReview();
    if (catalog && !desired) {
      updateAnalysis = null;
      const { shown } = renderRelationBrowser(objectsList, { ...live, onOpen: openLive, onPreview });
      objectsCount.textContent = `${shown} live relations`;
      return;
    }
    const result = renderObjects(objectsList, catalog, objectsSearch.value, openObject, {
      getViewAnalysis: views.summary,
      onAnalyzeView: views.analyze,
      onRetryViewAnalysis: view => views.analyze(view, { force: true, notify: true }),
    });
    updateAnalysis = result.updateViewAnalysis;
    objectsCount.textContent = catalog ? `${result.shown} shown · ${result.matching} matching` : "No catalog loaded";
  }

  function clear() {
    window.clearTimeout(searchTimer);
    requests.cancel();
    target = null;
    live = {};
    updateAnalysis = null;
  }

  function search(delay = 0) {
    clear();
    const { catalog, workspace } = getContext();
    target = catalog;
    if (!catalog || catalog.source === "design" || !workspace?.connectionId) return showObjects();
    live = { loading: true };
    showObjects();
    const request = requests.begin();
    const load = async () => {
      try {
        const response = await api.listRelations(workspace.id, {
          search: objectsSearch.value.trim(), pageSize: 250, signal: request.signal,
        });
        if (request.isCurrent()) live = { response };
      } catch (error) {
        if (request.isCurrent()) live = { error };
      } finally {
        if (request.isCurrent()) showObjects();
        request.finish();
      }
    };
    if (delay) searchTimer = window.setTimeout(load, delay);
    else void load();
  }

  function sync() {
    const { catalog } = getContext();
    if (functionsDialog.open) showFunctions();
    else {
      replace(elements.functionsList);
      const source = catalog?.source === "design" ? "designed" : "live";
      elements.functionsCount.textContent = catalog ? `${catalog.functions.length} ${source} · open to browse` : "No catalog loaded";
    }
    if (typesDialog.open) showTypes();
    else {
      replace(elements.typesList);
      elements.typesCount.textContent = catalog?.source === "design"
        ? `${catalog.types.length} designed · open to browse` : "Open a local or imported design";
    }
    if (!objectsDialog.open) {
      clear();
      replace(objectsList);
      objectsCount.textContent = catalog ? "Open to browse live objects" : "No catalog loaded";
    } else if (target !== catalog) search();
    else showObjects();
  }

  const typeButtons = document.querySelectorAll("[data-type-filter]");
  function setTypeFilter(value) {
    typeFilter = value;
    for (const item of typeButtons) {
      const active = item.dataset.typeFilter === value;
      item.classList.toggle("active", active);
      item.setAttribute("aria-pressed", String(active));
    }
    showTypes();
  }

  elements.functionsButton.addEventListener("click", () => {
    showFunctions();
    openDialog(functionsDialog);
  }, { signal });
  elements.functionsSearch.addEventListener("input", showFunctions, { signal });
  elements.typesButton.addEventListener("click", () => {
    showTypes();
    openDialog(typesDialog);
  }, { signal });
  elements.typesSearch.addEventListener("input", showTypes, { signal });
  for (const button of typeButtons) button.addEventListener("click", () => setTypeFilter(button.dataset.typeFilter), { signal });
  elements.objectsButton.addEventListener("click", () => {
    search();
    openDialog(objectsDialog);
  }, { signal });
  objectsDialog.addEventListener("close", () => { if (!objectsDialog.open) clear(); }, { signal });
  objectsSearch.addEventListener("input", () => search(180), { signal });

  return {
    clear, sync, showTypes, showFunctions,
    updateSummary(id, value) {
      if (!objectsDialog.open) return;
      // Analysis counts can change which objects match the current search.
      if (objectsSearch.value) showObjects();
      else updateAnalysis?.(id, value);
    },
    revealType() {
      elements.typesSearch.value = "";
      setTypeFilter("all");
      openDialog(typesDialog);
    },
    revealRoutine() {
      elements.functionsSearch.value = "";
      showFunctions();
      openDialog(functionsDialog);
    },
  };
}
