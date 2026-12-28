import { element, replace } from "#common/dom.js";
import { allViews, renderViewsList } from "./catalog.js";
import { viewAnalysisContextSignature } from "./design-change.js";
import { createViewAnalysisCollection, createViewAnalysisController } from "./view-analysis.js";
import { renderDesignViewStory } from "./view-story.js";

export function createWorkspaceViews({
  signal, elements, api, source, getContext, getView, isActive, onSelect, onEdit, onDelete,
  onSummary, updateDesignControls,
}) {
  let contexts = new Map();
  let projection = null;
  let signature = null;
  let workspaceId = null;
  let generation = 0;
  let outputOrdinal = null;
  let filter = "all";
  const { viewDetail: detail, viewsList, viewsSearch, viewsSourceLabel } = elements;

  const desired = createViewAnalysisCollection({
    load: (context, { signal }) => api.analyzeDesignView(context.workspaceId, {
      viewId: context.view.designId,
      name: context.view.name,
      definition: context.view.queryDefinition,
    }, { signal }),
    onChange(value, { view }) {
      if (isActive() && getView()?.designId === view.designId) renderDetail();
      onSummary(view.designId, value);
    },
  });
  const live = createViewAnalysisController({
    keyOf: context => context.key,
    maximumEntries: 1,
    async load({ view, id }, { signal }) {
      signal.throwIfAborted();
      const relation = await source.resolve(view.name, view.catalogKind, signal);
      signal.throwIfAborted();
      if (!relation) throw new Error("The selected view is no longer present in PostgreSQL.");
      return (await api.getRelationLineage(id, relation.ref, { signal })).analysis;
    },
    onChange() { if (isActive()) renderDetail(); },
  });

  function clear() {
    desired.clear();
    live.clear();
    contexts.clear();
    workspaceId = null;
    projection = null;
    signature = null;
    outputOrdinal = null;
  }

  function sync(options) {
    const { workspace, catalog, design } = getContext();
    const next = workspace && design && catalog?.source === "design" ? catalog : null;
    // Ignore layout-only changes. Recompute context once per projection, including
    // optimistic undo, and keep per-view keys independent of definition length.
    if (next !== projection || workspace?.id !== workspaceId) {
      const analyze = next && design.content.views.length;
      const key = analyze ? viewAnalysisContextSignature(design.content) : null;
      if (workspace?.id !== workspaceId || key !== signature) generation++;
      workspaceId = workspace?.id;
      projection = next;
      signature = key;
      contexts = new Map(analyze ? allViews(next).map(view => [view.designId, {
        key: `${workspaceId}:${generation}:${view.designId}`, workspaceId, view,
      }]) : []);
      desired.sync([...contexts.values()]);
    }
    if (projection || live.snapshot().key !== liveKey()) live.clear();
    return desired.select(contexts.get(getView()?.designId), options);
  }

  function liveKey() {
    const { workspace, catalog } = getContext();
    const view = getView();
    if (!workspace?.connectionId || !view || catalog?.source === "design") return null;
    return JSON.stringify([workspace.id, workspace.connectionId, workspace.namespace,
      catalog?.fingerprint, view.catalogKind, view.name]);
  }

  function selectOutput(output) {
    outputOrdinal = output.ordinal;
    renderDetail();
  }

  function renderDetail() {
    const view = getView();
    if (!view || !projection) {
      delete detail.dataset.analysisKey;
      const key = liveKey();
      const context = { key, view, id: getContext().workspace?.id };
      if (key !== live.snapshot().key) void live.select(context, { notify: false });
      const state = live.snapshot();
      renderDesignViewStory(detail, {
        view, live: !projection, analysis: state.analysis,
        loading: state.status === "loading", error: state.error,
        selectedOutputOrdinal: outputOrdinal, onSelectOutput: selectOutput,
        onRetry: () => live.retry(context),
      });
      return;
    }

    const context = contexts.get(view.designId);
    const state = desired.snapshot(context);
    if (state.status === "loading" && state.analysis && detail.dataset.analysisKey === context.key) {
      if (!detail.querySelector(".query-story-refreshing")) {
        detail.querySelector(".query-story-actions")?.prepend(element("span", {
          className: "query-story-refreshing", text: "Refreshing analysis…", attrs: { role: "status" },
        }));
      }
      return;
    }
    renderDesignViewStory(detail, {
      view, analysis: state.analysis, loading: state.status === "loading", error: state.error,
      selectedOutputOrdinal: outputOrdinal, onSelectOutput: selectOutput,
      onEdit: () => onEdit(view.designId),
      onDelete: () => onDelete(view.designId),
      onRetry: () => sync({ force: true, notify: true }),
    });
    syncActions();
    if (context) detail.dataset.analysisKey = context.key;
    else delete detail.dataset.analysisKey;
  }

  function syncActions() {
    for (const action of detail.querySelectorAll(".query-story-actions .ui-action-group button")) {
      action.disabled = elements.createViewTool.disabled;
    }
  }

  function render() {
    if (!isActive()) {
      replace(viewsList);
      delete detail.dataset.analysisKey;
      renderDesignViewStory(detail, { view: null });
      return;
    }
    const { catalog } = getContext();
    viewsSourceLabel.textContent = catalog?.source === "design" ? "Desired schema" : "Live PostgreSQL";
    renderViewsList(viewsList, {
      catalog, query: viewsSearch.value, filter, selectedName: getView()?.name || null, onSelect,
    });
    renderDetail();
    updateDesignControls();
  }

  const filters = document.querySelectorAll("[data-view-filter]");
  function setFilter(value) {
    filter = value;
    for (const button of filters) {
      const active = button.dataset.viewFilter === filter;
      button.classList.toggle("active", active);
      button.setAttribute("aria-pressed", String(active));
    }
  }

  viewsSearch.addEventListener("input", render, { signal });
  for (const button of filters) button.addEventListener("click", () => {
    setFilter(button.dataset.viewFilter);
    render();
  }, { signal });

  return {
    clear, render, sync, syncActions,
    resetOutput() { outputOrdinal = null; },
    resetSearch() { viewsSearch.value = ""; setFilter("all"); },
    summary: view => desired.summary(contexts.get(view.designId)),
    analyze: (view, options) => desired.ensure(contexts.get(view.designId), options),
  };
}
