import { element, errorPanel } from "#common/dom.js";

export function bindLayoutControls({ elements, state, canvas, layout, loadActiveDesign, showToast }) {
  const bindings = new AbortController();
  const { signal } = bindings;
  let displayedConflict;
  const reload = () => loadActiveDesign({ discardPositions: true });

  elements.saveLayoutButton.addEventListener("click", async () => {
    if (await layout.saveNow()) showToast("Layout saved.");
  }, { signal });
  elements.applyConnectionLayoutButton.addEventListener("click", layout.apply, { signal });
  elements.reloadConflictButton.addEventListener("click", () => {
    if (state.activeWorkspace && layout.conflict && !state.catalogLoading) reload();
  }, { signal });

  function update() {
    const { conflict, status } = layout;
    elements.saveLayoutButton.disabled = !state.catalog || state.catalogLoading || status.layoutSaving || Boolean(conflict);
    elements.reloadConflictButton.disabled = state.catalogLoading;
    elements.applyConnectionLayoutButton.disabled = state.catalogLoading || status.layoutSaving;
    if (conflict === displayedConflict) return;
    displayedConflict = conflict;
    elements.conflictBanner.hidden = !conflict;
    elements.conflictBanner.querySelector(".error-panel")?.remove();
    if (!conflict) return;
    const reviewing = conflict.kind === "review";
    elements.conflictMessage.replaceChildren(
      element("strong", { text: reviewing ? "Review table positions" : "Layout conflict" }),
      document.createTextNode(reviewing
        ? " Keep your unsaved positions or reload the server layout."
        : " Local table positions are preserved and saving has stopped."),
    );
    elements.applyConnectionLayoutButton.hidden = !reviewing;
    if (conflict.error) {
      elements.conflictMessage.after(errorPanel(conflict.error));
      canvas.revealElement(canvas.cards.get(canvas.selectedId));
    }
  }

  function failurePanel() {
    const { layoutError } = layout.status;
    if (!layoutError) return null;
    const panel = errorPanel(layoutError, { retryLabel: "Retry layout save", onRetry: layout.save });
    const button = element("button", { className: "ui-button compact", type: "button", text: "Reload saved design and layout" });
    button.addEventListener("click", reload);
    panel.append(button);
    return panel;
  }

  return { update, failurePanel, destroy: () => bindings.abort() };
}
