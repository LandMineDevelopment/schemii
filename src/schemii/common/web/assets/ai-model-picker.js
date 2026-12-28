import { createSearchableSelect } from "./searchable-select.js";

/** Keep model persistence on the original select; refresh its popup on each opening. */
export function enhanceModelPicker(select, { refresh, label = select.getAttribute("aria-label") || "AI model" }) {
  const original = ["hidden", "required", "aria-hidden", "tabindex"].map(name => [name, select.getAttribute(name)]);
  const picker = createSearchableSelect({
    label, displayLabel: true, placeholder: "Choose an AI model", required: select.required,
    noResultsText: "No matching AI models. Clear the search or check provider settings.",
    onOpen: async () => {
      try { await refresh(); }
      catch (error) { throw new Error(`${error.message || "Could not check available models."} Showing the last available model list.`); }
    },
  });
  picker.root.classList.add("ai-model-picker");
  select.before(picker.root);
  select.hidden = true;
  select.required = false;
  select.setAttribute("aria-hidden", "true");
  select.tabIndex = -1;
  picker.input.addEventListener("change", () => {
    select.value = picker.getValue();
    select.dispatchEvent(new Event("change", { bubbles: true }));
  });
  let previous = null;
  function sync() {
    const options = [...select.options].filter(option => option.value);
    if (!previous || previous.length !== options.length || options.some((option, index) => option !== previous[index])) {
      picker.setOptions(options.map(option => ({
        value: option.value, label: option.textContent,
        group: option.disabled ? "Unavailable" : option.dataset.provider || "Models", disabled: option.disabled,
      })));
      previous = options;
    }
    if (picker.getValue() !== select.value) picker.setValue(select.value);
    picker.input.title = picker.input.value || "Choose an AI model";
    if (picker.input.disabled !== select.disabled) picker.setDisabled(select.disabled);
  }
  const observer = new MutationObserver(sync);
  observer.observe(select, { childList: true, subtree: true, attributes: true, attributeFilter: ["disabled"] });
  select.addEventListener("change", sync);
  sync();
  function destroy() {
    observer.disconnect();
    select.removeEventListener("change", sync);
    picker.destroy();
    picker.root.remove();
    for (const [name, value] of original) {
      if (value === null) select.removeAttribute(name);
      else select.setAttribute(name, value);
    }
  }
  return Object.freeze({ ...picker, sync, destroy });
}
