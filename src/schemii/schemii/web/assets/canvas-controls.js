import { readWorkspacePreferences, updateWorkspacePreferences } from "./workspace-navigation.js";
import { bindCanvasFitControl } from "./loading-controls.js";
import { cardHeight, HEADER_HEIGHT } from "./canvas-geometry.js";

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
  let size;

  function persist() {
    clearTimeout(timer);
    if (!state.activeWorkspace || !state.catalog) return;
    // A page can close before the resize notification, or while the layer is hidden.
    updateWorkspacePreferences(workspaceStorage(), state.activeWorkspace.id, { camera: { ...canvas.view, ...size } });
  }

  function schedule() {
    if (!state.activeWorkspace || restoring()) return;
    clearTimeout(timer);
    timer = setTimeout(persist, 120);
  }

  function resize() {
    if (!state.catalog || state.activeLayer !== "tables") return;
    // Match locateTable's usable area: the inspector overlays the bottom
    // on phones and the right edge on larger screens.
    const { right = 0, bottom = 0 } = canvas.getViewportInsets();
    const width = elements.canvas.clientWidth - right;
    const height = elements.canvas.clientHeight - bottom;
    if (width <= 0 || height <= 0) return;
    canvas.refreshGeometry();
    const previous = size;
    size = { width, height };
    if (!canvas.selectedId || canvas.drag || canvas.pan || canvas.viewport.pinch) return;
    if (previous) {
      // A legacy camera has no dimensions. Keep it intact until a known resize.
      if (!previous.width || (previous.width <= width && previous.height <= height)) return;
      // A cropped card can be a deliberate pan. For a card taller than the
      // previous canvas, only the header could have been kept in view.
      const position = canvas.positionFor(canvas.selectedId);
      const { x, y, zoom } = canvas.view;
      const left = x + position.x * zoom;
      const top = y + position.y * zoom;
      const fullHeight = cardHeight(canvas.selectedTable()) * zoom;
      const visibleHeight = fullHeight > previous.height ? HEADER_HEIGHT * zoom : fullHeight;
      if (left < 0 || left + canvas.measuredCardWidth * zoom > previous.width
          || top < 0 || top + visibleHeight > previous.height) return;
    }
    canvas.locateTable(canvas.selectedId, { preserveView: true, focus: false });
  }

  function restore(workspaceId) {
    const { camera } = readWorkspacePreferences(workspaceStorage(), workspaceId);
    size = camera && { width: camera.width, height: camera.height };
    canvas.view = camera || (window.matchMedia("(max-width: 680px)").matches
      ? { x: Math.min(-54, (window.innerWidth - canvas.measuredCardWidth) / 2 - 100), y: -78, zoom: 1 }
      : { x: -54, y: -56, zoom: 1 });
    resize();
  }

  const updateFit = bindCanvasFitControl({
    button: elements.fitButton, canvas, getState: () => state, showToast, onFit: schedule, signal,
  });
  bindCanvasControls(canvas, elements.zoomInButton, elements.zoomOutButton, schedule, signal);
  for (const type of ["pointerup", "pointercancel", "lostpointercapture", "wheel"]) {
    elements.canvas.addEventListener(type, schedule, { signal });
  }
  const observer = new ResizeObserver(resize);
  observer.observe(elements.canvas);
  observer.observe(elements.inspector);
  window.addEventListener("pagehide", () => {
    canvas.viewport.cancelInteractions();
    persist();
  }, { signal });

  return {
    updateFit, persist, schedule, restore,
    destroy() {
      bindings.abort();
      clearTimeout(timer);
      observer.disconnect();
      canvas.viewport.destroy();
    },
  };
}
