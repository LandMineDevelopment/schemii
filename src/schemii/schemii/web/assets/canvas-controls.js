import { readWorkspacePreferences, updateWorkspacePreferences } from "./workspace-navigation.js";
import { bindCanvasFitControl } from "./loading-controls.js";

export function bindCanvasControls(canvas, zoomIn, zoomOut, onChange = () => {}, signal) {
  const reveal = element => {
    if (element && canvas.revealElement(element)) onChange();
  };
  canvas.layer.addEventListener("focusin", event => {
    if (event.target.matches(":focus-visible")) reveal(event.target);
  }, { signal });
  canvas.layer.addEventListener("click", event => reveal(event.target.closest(".table-card.selected")), { signal });
  canvas.layer.addEventListener("keydown", event => {
    if (event.defaultPrevented && event.target.matches(".table-card")) reveal(event.target);
  }, { signal });
  for (const [button, step] of [[zoomIn, .1], [zoomOut, -.1]]) {
    button.addEventListener("click", () => {
      canvas.zoomBy(step);
      onChange();
    }, { signal });
  }
}

// Camera preferences follow the workspace, independently of server layout saves.
export function bindWorkspaceCamera({ elements, state, canvas, workspaceStorage, restoring, showToast }) {
  const bindings = new AbortController();
  const { signal } = bindings;
  let timer;
  let resizeFrame = null;

  function persist() {
    clearTimeout(timer);
    if (!state.activeWorkspace) return;
    updateWorkspacePreferences(workspaceStorage(), state.activeWorkspace.id, { camera: { ...canvas.view } });
  }

  function schedule() {
    if (!state.activeWorkspace || restoring()) return;
    clearTimeout(timer);
    timer = setTimeout(persist, 120);
  }

  function restore(workspaceId) {
    const { camera } = readWorkspacePreferences(workspaceStorage(), workspaceId);
    canvas.view = camera || (window.matchMedia("(max-width: 680px)").matches
      ? { x: Math.min(-54, (window.innerWidth - canvas.measuredCardWidth) / 2 - 100), y: -78, zoom: 1 }
      : { x: -54, y: -56, zoom: 1 });
  }

  const updateFit = bindCanvasFitControl({
    button: elements.fitButton, canvas, getState: () => state, showToast, onFit: schedule, signal,
  });
  bindCanvasControls(canvas, elements.zoomInButton, elements.zoomOutButton, schedule, signal);
  for (const type of ["pointerup", "pointercancel", "lostpointercapture", "wheel"]) {
    elements.canvas.addEventListener(type, schedule, { signal });
  }
  window.addEventListener("resize", () => {
    if (state.activeLayer !== "tables" || resizeFrame !== null) return;
    resizeFrame = window.requestAnimationFrame(() => {
      resizeFrame = null;
      canvas.refreshGeometry();
    });
  }, { signal });
  window.addEventListener("pagehide", () => {
    canvas.viewport.cancelInteractions();
    persist();
  }, { signal });

  return {
    updateFit, persist, schedule, restore,
    destroy() {
      bindings.abort();
      clearTimeout(timer);
      if (resizeFrame !== null) window.cancelAnimationFrame(resizeFrame);
      canvas.viewport.destroy();
    },
  };
}
