import { ApiError } from "#common/http.js";
import { createDialogFocusController } from "#common/ui.js";
import { bindUnavailableControls } from "./unavailable.js";
import { byId } from "./workspace-elements.js";

export function bindWorkspaceFeedback({ signal, requestCloseDialog }) {
  const focus = createDialogFocusController(document);
  const openDialog = dialog => focus.open(dialog);
  const toast = byId("toast");
  const dialog = byId("confirm-dialog");
  const action = byId("confirm-action");
  let pending = null;
  let toastTimer;

  function showToast(message, { error = false } = {}) {
    if (signal.aborted) return;
    clearTimeout(toastTimer);
    toast.textContent = message;
    toast.classList.toggle("error", error);
    toast.hidden = false;
    toastTimer = setTimeout(() => { toast.hidden = true; }, 4500);
  }

  function errorToast(error) {
    const suffix = error instanceof ApiError && error.requestId ? ` Request ID: ${error.requestId}` : "";
    showToast(`${error instanceof Error ? error.message : "The request failed"}.${suffix}`, { error: true });
  }

  function cancel() {
    const current = pending;
    pending = null;
    current?.onCancel?.();
  }

  function askConfirmation({ title, message, label, callback, onCancel, cancelLabel = "Cancel", tone = "danger" }) {
    cancel();
    if (signal.aborted) return onCancel?.();
    pending = { callback, onCancel };
    for (const button of dialog.querySelectorAll("[data-confirm-cancel]")) {
      if (button.hasAttribute("aria-label")) button.setAttribute("aria-label", cancelLabel);
      else button.textContent = cancelLabel;
    }
    byId("confirm-title").textContent = title;
    byId("confirm-message").textContent = message;
    action.textContent = label;
    action.classList.toggle("danger", tone === "danger");
    action.classList.toggle("primary", tone === "primary");
    openDialog(dialog);
  }

  dialog.addEventListener("click", event => {
    if (!event.target.closest("[data-confirm-cancel]")) return;
    cancel();
    dialog.close();
  }, { signal });
  dialog.addEventListener("close", () => {
    if (!dialog.open) cancel();
  }, { signal });
  action.addEventListener("click", async () => {
    if (!pending) return;
    const { callback } = pending;
    pending = null;
    dialog.close();
    try {
      await callback();
    } catch (error) {
      errorToast(error);
    }
  }, { signal });
  document.addEventListener("click", event => {
    const close = event.target.closest("[data-close-dialog]");
    if (!close) return;
    const target = close.closest("dialog");
    if (!requestCloseDialog(target)) target?.close();
  }, { signal });
  bindUnavailableControls({
    dialog: byId("unavailable-dialog"),
    title: byId("unavailable-title"),
    description: byId("unavailable-description"),
    identifier: byId("unavailable-id"),
    signal,
  });
  signal.addEventListener("abort", () => {
    cancel();
    clearTimeout(toastTimer);
  }, { once: true });
  return { openDialog, askConfirmation, showToast, errorToast };
}
