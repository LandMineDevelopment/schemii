import { element } from "#common/dom.js";

export function draftError(kind, error) {
  return element("div", { className: "error-panel draft-error", attrs: { role: "alert" } }, [
    element("strong", { text: `Check the ${kind} draft` }),
    element("p", { text: error.message }),
  ]);
}

// Keep server and conflict feedback intact. Clear old validation before a
// change handler can reject a new choice and report a different error.
export function clearDraftErrorOnEdit(form, signal) {
  const clear = () => form.querySelector(".draft-error")?.remove();
  form.addEventListener("input", clear, { signal });
  form.addEventListener("change", clear, { capture: true, signal });
  return clear;
}
