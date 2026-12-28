import { applyJsonDelta } from "#common/json-delta.js";
import { elementFullyVisible, resolveChangeTargetElements } from "#common/change-transition.js";
import { allViews } from "./catalog.js";
import { designChangePresentation, designChangeTargets } from "./design-change.js";
import { catalogViewId } from "./workspace-state.js";

export function createDesignReveal({
  state, canvas, views, browsers, changeCues, changeTransitions,
  commitWorkspaceState, setLayerState, setLayer, syncWorkspaceNavigation, renderPreview,
}) {
  let frame = null;

  function clear() {
    if (frame !== null) window.cancelAnimationFrame(frame);
    frame = null;
    changeCues.clear();
  }

  function afterPaint(callback) {
    const catalog = state.catalog;
    const layer = state.activeLayer;
    const selection = layer === "views" ? "selectedViewId" : "selectedTableId";
    const selected = state[selection];
    if (frame !== null) window.cancelAnimationFrame(frame);
    frame = window.requestAnimationFrame(() => {
      frame = null;
      if (catalog === state.catalog && layer === state.activeLayer && selected === state[selection]) callback();
    });
  }

  function changeElement(target, { preferInspector = false } = {}) {
    const candidates = resolveChangeTargetElements(document, target);
    if (preferInspector) {
      const inspectorCandidates = candidates.filter(item => item.closest("#inspector, .inspector"));
      const visibleInspector = inspectorCandidates.find(item => elementFullyVisible(item, { root: document }));
      if (visibleInspector) return { element: visibleInspector, onScreen: true };
      if (inspectorCandidates.length) return { element: inspectorCandidates[0], onScreen: false };
    }
    const onScreen = candidates.find(item => elementFullyVisible(item, { root: document }));
    if (onScreen) return { element: onScreen, onScreen: true };
    return {
      element: candidates.find(item => !item.closest("#tables-layer"))
        || candidates[0]
        || null,
      onScreen: false,
    };
  }

  function scrollChangeElementIntoView(target, options = {}) {
    const current = changeElement(target, options).element;
    current?.scrollIntoView?.({ behavior: "auto", block: "center", inline: "nearest" });
    return current;
  }

  function focusChangedViewState(target) {
    setLayerState("views");
    const view = allViews(state.catalog).find(item => item.designId === target.objectId) || null;
    if (!view) return null;
    views.resetSearch();
    commitWorkspaceState({ selectedViewId: catalogViewId(view) }, { render: false, canvas: false });
    views.resetOutput();
    return view;
  }

  function revealChangedView(target) {
    focusChangedViewState(target);
    views.render();
    syncWorkspaceNavigation("replace");
    afterPaint(() => scrollChangeElementIntoView(target));
  }

  function revealChangedSchema(target) {
    setLayer("tables", { historyMode: "replace" });
    const table = state.catalog?.tables.find(item => (
      item.designId === target.objectId
      || item.designId === target.fallbackId
      || item.name === target.relationName
      || item.columns.some(column => column.designId === target.objectId)
    )) || null;
    if (!table) return;
    const wasRestoring = state.restoringNavigation;
    state.restoringNavigation = true;
    try {
      canvas.select(table, { focus: true, notify: true });
    } finally {
      state.restoringNavigation = wasRestoring;
    }
    syncWorkspaceNavigation("replace");
    scrollChangeElementIntoView(target, { preferInspector: true });
    afterPaint(() => {
      const current = changeElement(target, { preferInspector: true });
      if (!current.onScreen) scrollChangeElementIntoView(target, { preferInspector: true });
    });
  }

  function reveal(target, after) {
    if (!target) return;
    if (after && target.scope === "views") return revealChangedView(target);
    if (after && target.scope === "schema" && target.kind === "column" && target.fields?.includes("dataType")) {
      return revealChangedSchema(target);
    }
    const current = changeElement(target);
    if (current.onScreen) return;
    if (current.element && !current.element.closest("#tables-layer")) return scrollChangeElementIntoView(target);
    if (target.kind === "routine" || target.kind === "type") {
      if (target.kind === "routine") browsers.revealRoutine();
      else browsers.revealType();
      return scrollChangeElementIntoView(target);
    }
    if (target.scope === "views") revealChangedView(target);
    else if (target.scope === "schema") revealChangedSchema(target);
  }

  function highlight(targets) {
    const visible = targets.filter(target => target.operation === "add" || target.operation === "update");
    if (visible.length) changeCues.show(visible);
  }

  function show(before, after) {
    clear();
    highlight(designChangeTargets(before, after));
  }

  async function prepare(content, focus) {
    clear();
    const targets = designChangeTargets(state.design.content, content);
    if (focus) reveal(targets.find(item => item.operation === "remove"), false);
    const prepared = await changeTransitions.prepare(targets);
    let finished = false;
    const target = targets.find(item => item.operation === "add") || targets.find(item => item.operation === "update");
    return {
      targets, target,
      restore() {
        if (!finished) changeTransitions.restore(prepared);
      },
      finish({ focusedView = false } = {}) {
        if (focus && !focusedView) reveal(target, true);
        changeTransitions.reflow(prepared);
        finished = true;
        highlight(targets);
        if (focusedView) afterPaint(() => scrollChangeElementIntoView(target));
      },
    };
  }

  async function preview(delta, { isCurrent, mutation }) {
    const design = mutation?.design || {
      ...state.design, content: applyJsonDelta(state.design.content, delta),
    };
    const transition = await prepare(design.content, true);
    try {
      if (!isCurrent()) return {};
      commitWorkspaceState({ design }, { render: false });
      const { target, targets } = transition;
      const focusedView = target?.scope === "views" && focusChangedViewState(target);
      // Wait for evicted analysis before replacing the mounted view.
      if (focusedView) await views.sync();
      if (!isCurrent()) return {};
      renderPreview();
      transition.finish({ focusedView });
      syncWorkspaceNavigation("replace");
      return { presentation: designChangePresentation(targets) };
    } finally {
      transition.restore();
    }
  }

  return { clear, prepare, preview, show };
}
