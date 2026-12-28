import { closeDetailsMenus } from "./ui.js";

// Match the panel width in ai-chat.css. A side panel leaves the editor usable.
// A full-width modal makes the entire background inert, including new controls.
export function bindAssistantPanel(panel, trigger, dismiss, onClose, { signal } = {}) {
  const width = getComputedStyle(panel).getPropertyValue("--assistant-width");
  const fullWidth = matchMedia(`(max-width: ${width})`);
  trigger.setAttribute("aria-controls", panel.id);
  trigger.setAttribute("aria-expanded", "false");
  dismiss.autofocus = true;

  function present() {
    if (fullWidth.matches) {
      closeDetailsMenus();
      panel.showModal();
    } else panel.show();
  }

  function resize() {
    if (!panel.open || panel.matches(":modal") === fullWidth.matches) return;
    // Reopening above settings, history or another modal would bury it.
    const other = [...document.querySelectorAll("dialog:modal")].find(dialog => dialog !== panel);
    if (other) {
      other.addEventListener("close", resize, { once: true, signal });
      return;
    }
    const focused = document.activeElement;
    panel.close();
    present();
    if (panel.contains(focused)) focused.focus({ preventScroll: true });
  }

  function open() {
    if (panel.open) return;
    panel.classList.add("open");
    panel.inert = false;
    panel.setAttribute("aria-hidden", "false");
    trigger.setAttribute("aria-expanded", "true");
    present();
  }

  function close() {
    panel.close();
    panel.classList.remove("open");
    panel.inert = true;
    panel.setAttribute("aria-hidden", "true");
    trigger.setAttribute("aria-expanded", "false");
    onClose();
    // Native dialog restoration can focus a launcher outside its scrolled rail.
    trigger.focus();
    trigger.scrollIntoView({ block: "nearest", inline: "nearest" });
  }

  fullWidth.addEventListener("change", resize, { signal });
  dismiss.addEventListener("click", close, { signal });
  panel.addEventListener("cancel", event => { event.preventDefault(); close(); }, { signal });
  panel.addEventListener("keydown", event => {
    if (event.defaultPrevented || event.isComposing) return;
    if (event.key === "Escape") {
      event.preventDefault();
      close();
      return;
    }
    if (event.key !== "Tab" || !panel.matches(":modal")) return;
    // Keep both edges inside the panel even when the composer buttons change.
    const stops = [...panel.querySelectorAll("button, input, select, textarea, a[href], summary, [tabindex]")]
      .filter(node => node.tabIndex >= 0 && !node.matches(":disabled") && !node.closest("[inert]")
        && node.checkVisibility({ visibilityProperty: true }));
    const first = stops[0], last = stops.at(-1);
    if (event.target === (event.shiftKey ? first : last)) {
      event.preventDefault();
      (event.shiftKey ? last : first).focus();
    }
  }, { signal });

  return { open, close };
}
