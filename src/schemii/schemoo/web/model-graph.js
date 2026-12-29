import { createModelOutline } from "./model-outline.js";
import { modelSelect, disposeSelects, modelPickerFor } from "./select.js";
import { createModelCanvas } from "./canvas.js";
import { renderParameterValues, renderReportFilters, updateParameterActivity } from "./filter-controls.js";
import { renderModelFilters, openModelFilter } from "./filter-dialog.js";
import { previewOutputs } from "./preview-state.js";
import { createMeasurePreview } from "./measure-preview.js";
import { renderPreviewFields } from "./preview-fields.js";
import { boundFilterSources } from "./model-filter-links.js";
import { createModelInspector } from "./model-inspector.js";
import { renderValidation } from "./preview-validation.js";

const $ = id => document.getElementById(id);

// One canvas per catalog. A saved definition or Explore revision replaces its
// draft, while a layout-only save leaves the whole workbench mounted.
export function createModelGraph({ query, validation, changed, loadDomainOptions, showError, signal, getContext }) {
  let draft, catalog, canvas, inspector, updateOutputs, fitFrame;
  let inspectorTab = "model", selectedFilterId = null;
  const outputs = () => previewOutputs(draft, getContext().model);
  const measures = createMeasurePreview({ getContext, changed, onSelect: previewChanged });
  // Match the overlay layout in prototype.css, including partially covered canvases.
  const inspectorOverlay = matchMedia("(max-width: 850px)");
  const outline = createModelOutline({
    onInspect: next => inspector.inspectSelection(next),
    onLocate(id) {
      if (inspectorOverlay.matches) $("inspector").hidden = true;
      syncInspectorTools();
      canvas.center(id);
      canvas.select({ node: id });
      canvas.focusSelection();
    },
    onToggle: changed,
  });
  function syncCanvasAccess() {
    const area = $("canvas-area");
    const tableOpen = !$("table-inspector").hidden;
    const covered = inspectorOverlay.matches && (tableOpen || !$("inspector").hidden);
    if (covered && area.contains(document.activeElement)) {
      $(tableOpen ? "close-table-inspector" : "close-inspector").focus();
    }
    area.inert = covered;
  }
  function syncInspectorTools() {
    syncCanvasAccess();
    for (const id of ["model","filters","explore"]) {
      const active=!$("inspector").hidden && !$("workbench").classList.contains("query-maximized") && inspectorTab===id;
      $(`show-${id}`).classList.toggle("active",active);
      $(`show-${id}`).setAttribute("aria-pressed",String(active));
    }
    $("inspector").setAttribute("aria-label",inspectorTab==="filters" ? "Model filters inspector" : inspectorTab==="explore" ? "Preview inspector" : "Model inspector");
  }
  function highlightFilter(scope) {
    selectedFilterId=scope?.id || null;
    canvas?.highlightFilters(scope ? [...boundFilterSources(scope)] : []);
  }
  function panel(tab) {
    inspectorTab = tab;
    $("table-inspector").hidden = true;
    $("inspector").hidden = false;
    $("inspector-title").textContent = $(`show-${tab}`).textContent;
    canvas?.select(null);
    for (const id of ["model", "filters", "explore"]) {
      $(`${id}-pane`).hidden = id !== tab;
    }
    if (tab !== "filters") highlightFilter(null);
    if (tab === "explore" && $("plan-status").classList.contains("invalid")) $("explore-pane").scrollTop = 0;
    query.maximize(false);
    if (inspectorOverlay.matches) $("close-inspector").focus();
  }

  function reveal(selected) {
    const opening = $("table-inspector").hidden;
    const close = $("close-table-inspector");
    const closeLabel = selected?.edge ? "Close relationship inspector" : "Close table inspector";
    $("table-inspector").setAttribute("aria-label", selected?.edge ? "Relationship inspector" : "Table inspector");
    close.setAttribute("aria-label", closeLabel);
    close.dataset.uiTooltip = closeLabel;
    $("inspector").hidden = true;
    $("table-inspector").hidden = false;
    canvas.select(selected);
    highlightFilter(null);
    query.maximize(false);
    if (opening && inspectorOverlay.matches) close.focus();
  }

  function filterOptions(force = false) {
    return { draft, catalog, onChange: changed, activeScopes: validation.diagnostics.activeScopes,
      effectiveScopes: validation.plan?.measure?.effectiveScopes,
      requiredScopeIds: outputs().measure?.requiredScopeIds, force, onLoadDomain: loadDomainOptions, onSelect: highlightFilter };
  }
  function refreshFilterNavigation() {
    if(!draft)return;
    const issues = renderModelFilters($("model-filters"), filterOptions());
    const description=`${draft.scopes.length} model filters${issues ? ` · ${issues} need attention` : ""}`;
    $("filters-status").textContent = issues ? description : "";
    $("show-filters").classList.toggle("has-warning",issues>0);
    $("show-filters").setAttribute("aria-description",description);
    $("show-filters").dataset.uiTooltip=`Model filters · ${description}. Define reusable rules and parameters.`;
    const focused=draft.scopes.find(scope=>scope.id===selectedFilterId);
    highlightFilter(focused);
  }
  function openContextFilter(scope, sourceId, returnTarget) {
    panel("filters");
    openModelFilter({...filterOptions(),sourceId},scope,returnTarget);
  }
  function renderRoot(host, label, value, choose) {
    disposeSelects(host);
    host.replaceChildren(modelSelect(label, draft.nodes.filter(n => !n.derivation).map(n => [n.id, n.label]), value, choose));
  }
  function renderPreviewRoot() {
    $("preview-root").parentElement.hidden = !!draft.measure;
    renderRoot($("preview-root"), "Preview starting object", draft.root, value => {
      draft.root = value;
      changed({ root: true, exploreOnly: true });
    });
  }
  function exploreOptions() {
    return { ...filterOptions(true), onChange: () => changed({ exploreOnly: true }) };
  }
  function previewChanged() {
    query.reset();
    $("result-status").textContent = "Preview changed · nothing run yet";
    refreshExplore();
    changed({ outputs: true, immediate: true });
  }
  function refreshExplore() {
    const stale = !!outputs().stale;
    $("parameter-values").hidden = $("report-filters").hidden = stale;
    renderReportFilters($("report-filters"), exploreOptions());
    renderParameterValues($("parameter-values"), exploreOptions());
    renderPreviewRoot();
    measures.render();
    renderFields();
  }
  function refreshForms(renamed) {
    refreshFilterNavigation();
    refreshExplore();
    renderRoot($("root"), "Starting model object", draft.defaultRoot ?? draft.root, value => {
      draft.defaultRoot = value;
      if (!draft.measure) draft.root = value;
      renderPreviewRoot();
      changed({ root: true });
    });
    outline.render(draft, catalog);
    if (renamed) {
      canvas.rename(renamed);
      $("table-inspector-title").textContent = renamed.label;
      inspector.renderTableColumns();
      outline.inspectNode(renamed.id);
      return;
    }
    canvas.render();
    if (!$("table-inspector").hidden) {
      if (inspector.selected) inspector.inspectSelection();
      else panel("model");
    }
  }
  // Validation and saved-preview notices can move an open list's anchor
  // without any scroll or window resize.
  const feedback = new ResizeObserver(() => {
    const input = document.activeElement;
    if (!$("fields").contains(input) || input.getAttribute("aria-expanded") !== "true") return;
    input.scrollIntoView({ block: "nearest" });
    modelPickerFor(input)?.reposition();
  });
  feedback.observe($("preview-feedback"));

  function renderFields(outputsOnly = false) {
    const rules = outputs();
    $("output-label").textContent = draft.measure ? "Group by" : "Preview outputs";
    $("field-count").textContent = `${draft.fields.length} / ${rules.limit}`;
    if (outputsOnly) return updateOutputs();
    updateOutputs = renderPreviewFields($("fields"), { draft, catalog, rules, onChange: () => changed({ outputs: true }) });
  }

  function updateGraph() {
    const cycles = new Set(validation.diagnostics.cycleEdges || []);
    const used = new Set(validation.plan?.usedRelationships || []);
    outline.update(draft, cycles, used);
    canvas.update({ cycleEdges: cycles, usedEdges: used, sourceIssues: validation.issues });
  }

  function reflectEdit(event) {
    $("plan-status").textContent = "Checking model and required parameters…"; $("sql").textContent = "Checking model…"; $("warnings").replaceChildren();
    if ($("results").querySelector("table")) $("result-status").textContent = "Previous preview · selections changed";
    $("plan-status").className = "checking";
    $("show-explore").classList.remove("has-warning");
    if (event.measures || event.definitionStatus) measures.render();
    if (event.structure) {
      renderParameterValues($("parameter-values"), exploreOptions());
      refreshFilterNavigation();
      inspector.renderObjectFilters();
      canvas.syncBindings();
    }
    if (event.exposure) {
      canvas.syncExposure(event.key, event.checked);
      outline.updateCounts(draft, catalog);
      if (!event.inspector && !$("table-inspector").hidden) inspector.renderTableColumns();
      renderReportFilters($("report-filters"), exploreOptions());
    }
    if (event.outputs || event.exposure) renderFields(event.outputs);
    if (event.outputs || event.root) canvas.updatePreview();
    updateGraph();
  }

  function showValidation(result) {
    const { diagnostics } = validation;
    const { editDerived, sourceIssueNotice } = inspector;
    renderValidation(result, {
      draft, diagnostics, editDerived, sourceIssueNotice,
      onRoot(id) { draft.root = id; refreshExplore(); changed({ root: true, exploreOnly: true }); },
      onRetry() { $("plan-status").focus(); changed({ immediate: true }); },
    });
    updateParameterActivity($("parameter-values"), filterOptions());
    inspector.renderObjectSourceIssues();
    updateGraph();
  }

  function bindDraft(next, selection = null) {
    inspector?.destroy();
    draft = next;
    inspector = createModelInspector({ draft, catalog, canvas, outline, validation }, {
      changed, loadDomainOptions, openContextFilter, showError, refreshForms, panel, reveal, selection,
    });
    refreshForms();
  }

  function open(nextDraft, nextCatalog) {
    cancelAnimationFrame(fitFrame);
    if (!canvas && !inspectorOverlay.matches) panel("model");
    measures.reset();
    catalog = nextCatalog;
    draft = nextDraft;
    selectedFilterId = null;
    disposeSelects($("table-inspector"));
    $("alias-tools").replaceChildren();
    $("selection-inspector").replaceChildren();
    canvas?.destroy();
    $("find-source").value = "";
    $("table-inspector").hidden = true;
    $("graph-status").textContent = "Checking relationships…";
    canvas = createModelCanvas({
      host: $("canvas-host"), connectionButton: $("draw-connection"), zoomOutput: $("zoom-level"),
      catalog, outputs, getDraft: () => draft, onChange: changed,
      onSelect: next => inspector.inspectSelection(next),
      onCreateConnection(edge) {
        draft.edges.push(edge);
        inspector.refreshRelationships({ edge: edge.id });
      },
    });
    query.reset();
    query.maximize(false);
    bindDraft(nextDraft);
  }

  function replaceDraft(next) {
    measures.reset();
    bindDraft(next);
    panel("model");
    $("model-pane").scrollTop = 0;
    $("inspector-title").focus({ preventScroll: true });
    cancelAnimationFrame(fitFrame);
    fitFrame = requestAnimationFrame(() => canvas?.fit());
  }

  function clear() {
    cancelAnimationFrame(fitFrame);
    canvas?.destroy();
    inspector?.destroy();
    outline.clear();
    measures.reset();
    disposeSelects($("model-shell"));
    catalog = draft = canvas = inspector = updateOutputs = selectedFilterId = null;
    inspectorTab = "model";
  }

  $("add-table").onclick = () => inspector?.openAddTable();
  $("add-relationship").onclick = () => {
    $("inspector").hidden = true;
    syncInspectorTools();
    canvas.startConnection();
    $("canvas-host").focus();
  };
  for (const tab of ["model", "filters", "explore"]) $(`show-${tab}`).onclick = () => panel(tab);
  $("close-inspector").onclick = () => {
    $("inspector").hidden = true;
    highlightFilter(null);
    syncInspectorTools();
    $(`show-${inspectorTab}`).focus();
  };
  $("close-table-inspector").onclick = () => {
    $("table-inspector").hidden = true;
    syncInspectorTools();
    if (inspector?.selected) canvas.focusSelection();
    else $("add-table").focus();
    canvas.select(null);
  };
  $("fit").onclick=()=>canvas?.fit(); $("zoom-in").onclick=()=>canvas?.zoomBy(1.2); $("zoom-out").onclick=()=>canvas?.zoomBy(1/1.2);

  inspectorOverlay.addEventListener("change", syncCanvasAccess, { signal });
  signal.addEventListener("abort", () => {
    feedback.disconnect();
    clear();
  }, { once: true });
  syncInspectorTools();

  return {
    open, clear, replaceDraft, reflectEdit, syncInspectorTools, showValidation,
    refreshMeasures: measures.render,
    applyExplore(explore) {
      measures.reset();
      Object.assign(draft, { measure: undefined }, explore);
      previewChanged();
    },
    showConflict() {
      $("plan-status").className = "invalid";
      $("plan-status").textContent = $("sql").textContent = "Save conflict · reload to continue";
      updateGraph();
    },
    savedDraft(next) { bindDraft(next, inspector.selected); },
  };
}
