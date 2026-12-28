import { decorateIconControl, installOverflowDisclosure } from "#common/ui.js";

export function workspaceStatus(state) {
  if (state.runtimeError) return ["error", "Active server check failed"];
  if (!state.readiness) return ["loading", "Checking active server"];
  if (!state.readiness.ready) return ["error", "Server not ready"];
  if (state.layoutConflict) return ["error", "Layout conflict"];
  if (state.layoutError) return ["error", "Layout save failed"];
  if (state.layoutSaving) return ["loading", "Saving layout"];
  if (state.catalogLoading) return ["loading", "Loading saved design"];
  if (state.layoutDirty) return ["loading", "Unsaved positions"];
  return ["ready", `Ready · ${state.readiness.persistence}`];
}

export function bindWorkspaceIdentity({ workspaceTitle, runtimeDot, runtimeStatus }) {
  const disclosure = installOverflowDisclosure(workspaceTitle, { targets: [workspaceTitle], label: "workspace name" });
  return {
    update(state) {
      const name = state.activeWorkspace?.name ?? "No workspace open";
      if (workspaceTitle.textContent !== name) {
        workspaceTitle.textContent = name;
        workspaceTitle.setAttribute("aria-description", name);
        if (disclosure.expanded) disclosure.toggle();
        disclosure.measure();
      }
      const [kind, label] = workspaceStatus(state);
      runtimeDot.className = `status-dot ${kind}`;
      if (runtimeStatus.textContent !== label) runtimeStatus.textContent = label;
    },
    destroy: disclosure.destroy,
  };
}

const WORKSPACE_LAYERS = new Set(["tables", "views", "sql"]);

function controlLayers(control) {
  return new Set((control.dataset.toolLayers || "").split(/\s+/).filter(Boolean));
}

export function syncWorkspaceToolbar(root, layer) {
  if (!root) throw new TypeError("A workspace toolbar root is required");
  if (!WORKSPACE_LAYERS.has(layer)) throw new TypeError(`Unknown workspace toolbar layer: ${layer}`);

  root.dataset.workspace = layer;
  root.setAttribute("aria-label", `${layer === "sql" ? "SQL" : `${layer[0].toUpperCase()}${layer.slice(1)}`} tools`);
  for (const control of root.querySelectorAll("[data-tool-layers]")) {
    control.toggleAttribute("data-tool-active", controlLayers(control).has(layer));
  }
  return layer;
}

// Keep one control per command, including its enabled state and shortcut bindings.
export function adaptWorkspaceActions(actions, fileMenu) {
  const compact = window.matchMedia("(max-width: 970px)");
  const secondary = actions.querySelectorAll(
    "#new-workspace-button, #refresh-catalog-button, #save-layout-button",
  );
  const anchor = fileMenu.closest("details");
  const trigger = anchor.querySelector("summary");
  function layout() {
    decorateIconControl(trigger, {
      icon: compact.matches ? "more" : "download",
      label: compact.matches ? "Workspace actions" : "Download",
      placement: "bottom",
    });
    if (compact.matches) fileMenu.prepend(...secondary);
    else anchor.before(...secondary);
  }
  layout();
  compact.addEventListener("change", layout);
  return () => compact.removeEventListener("change", layout);
}

export function bindToolScrolling(rail, previous, next) {
  const bindings = new AbortController();
  const options = { signal: bindings.signal };
  const shell = rail.parentElement;
  function update() {
    // Compare against the full row, excluding the cost of the scroll buttons.
    const overflow = rail.scrollWidth > shell.clientWidth + 1;
    previous.hidden = next.hidden = !overflow;
    previous.disabled = rail.scrollLeft <= 1;
    next.disabled = rail.scrollLeft + rail.clientWidth >= rail.scrollWidth - 1;
  }
  function scroll(direction) {
    // Keep one tool in common between pages so no partially visible tool is skipped.
    rail.scrollBy({ left: direction * Math.max(40, rail.clientWidth - 64) });
  }
  previous.addEventListener("click", () => scroll(-1), options);
  next.addEventListener("click", () => scroll(1), options);
  rail.addEventListener("scroll", update, options);
  const size = new ResizeObserver(() => {
    update();
    const focused = rail.ownerDocument.activeElement;
    if (!rail.contains(focused)) return;
    const bounds = rail.getBoundingClientRect();
    const tool = focused.getBoundingClientRect();
    if (tool.left < bounds.left || tool.right > bounds.right) {
      rail.scrollBy({ left: tool.left - bounds.left - (bounds.width - tool.width) / 2, behavior: "instant" });
    }
  });
  size.observe(shell);
  const tools = new MutationObserver(changes => {
    if (changes.some(change => change.attributeName === "data-workspace")) rail.scrollLeft = 0;
    update();
  });
  tools.observe(rail, { subtree: true, attributes: true, attributeFilter: ["data-workspace", "hidden"] });
  update();
  return () => {
    bindings.abort();
    size.disconnect();
    tools.disconnect();
  };
}
