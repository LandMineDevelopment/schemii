import { element } from "./dom.js";

// Default to destructive styling. Additive actions opt into primary styling
// while keeping the same focus containment and one-shot async confirmation.
export function confirmAction({
  title, message, details, confirmLabel = "Delete", busyLabel = "Deleting…", destructive = true, onConfirm, signal,
}) {
  if (signal?.aborted) return Promise.resolve(false);
  const previousFocus = document.activeElement;
  const dialog = element("dialog", { className: "ui-dialog ui-confirmation", attrs: { "aria-label": title } });
  const error = element("p", { className: "ui-confirmation__error", attrs: { role: "alert" } });
  const cancel = element("button", { type: "button", className: "ui-button", text: "Cancel", attrs: { autofocus: "" } });
  const confirm = element("button", { type: "button", className: destructive ? "ui-button ui-confirmation__submit" : "ui-button primary", text: confirmLabel });
  const body = element("div", { className: "ui-confirmation__body" }, [element("p", { text: message }), element("p", { className: "hint", text: details }), error]);
  dialog.append(element("header", { className: "ui-dialog__head" }, [element("h2", { text: title })]), body, element("footer", { className: "ui-dialog__actions" }, [cancel, confirm]));
  let pending = false, succeeded = false;
  return new Promise(resolve => {
    const retire = () => dialog.close();
    signal?.addEventListener("abort", retire, { once: true });
    dialog.addEventListener("cancel", event => { if (pending) event.preventDefault(); });
    dialog.addEventListener("close", () => {
      signal?.removeEventListener("abort", retire);
      dialog.remove();
      if (previousFocus?.isConnected && !signal?.aborted) previousFocus.focus({ preventScroll: true });
      resolve(succeeded);
    }, { once: true });
    cancel.onclick = () => { if (!pending) dialog.close(); };
    confirm.onclick = async () => {
      if (signal?.aborted || pending || confirm.disabled) return;
      pending = true; cancel.disabled = true; confirm.disabled = true;
      confirm.textContent = busyLabel; dialog.setAttribute("aria-busy", "true");
      try {
        await onConfirm();
        succeeded = true; dialog.close();
      } catch (failure) {
        error.textContent = failure.message || "The action could not be completed. Refresh and review its current state before trying again.";
        cancel.textContent = "Close";
        confirm.textContent = confirmLabel;
      } finally {
        pending = false; cancel.disabled = false; dialog.removeAttribute("aria-busy");
        if (!succeeded && !signal?.aborted) cancel.focus();
      }
    };
    document.body.append(dialog); dialog.showModal(); cancel.focus();
  });
}
