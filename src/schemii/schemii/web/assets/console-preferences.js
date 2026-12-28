import { element } from "#common/dom.js";
import { createIconButton } from "#common/ui.js";

/** The main console and inspector use this setting for future result pages. */
export function createResultPreferences(api) {
  const preferences = element("details", { className: "sql-console-preferences" });
  const pageSize = element("input", { type: "number", attrs: { min: "1", step: "1", required: "", "aria-label": "Rows per page" } });
  const save = createIconButton({ icon: "save", label: "Save result preferences", className: "compact" });
  save.type = "submit";
  save.disabled = true;
  const feedback = element("small", { attrs: { role: "status" } });
  const form = element("form", { className: "sql-console-preferences-form" }, [
    element("label", {}, ["Rows per page", pageSize]), save,
    element("small", { text: "Sets read-only page size and write-session preview size. Use COPY for full write-session output." }), feedback,
  ]);
  preferences.append(element("summary", { text: "Result preferences" }), form);

  let revision = null, request = 0, edited = false, saving = false;
  pageSize.addEventListener("input", () => { edited = true; });
  async function reload(conflict = false) {
    const pending = ++request;
    revision = null;
    save.disabled = true;
    feedback.textContent = "Loading…";
    try {
      const current = await api.getConsoleSettings();
      if (pending !== request) return;
      revision = current.revision;
      if (!edited) pageSize.value = current.rowPageSize;
      pageSize.max = current.maximumRowPageSize;
      const warning = conflict ? `Changed elsewhere to ${current.rowPageSize}. Review your value and save again. ` : "";
      feedback.textContent = `${warning}Administrator maximum: ${pageSize.max} rows per page.`;
      save.disabled = false;
    } catch (error) {
      if (pending === request) feedback.textContent = `${error.message} Reopen preferences to retry.`;
    }
  }
  preferences.addEventListener("toggle", () => {
    if (saving) return;
    if (preferences.open) void reload();
    else {
      ++request;
      edited = false;
      save.disabled = true;
    }
  });
  form.addEventListener("submit", async event => {
    event.preventDefault();
    if (saving || save.disabled || !form.reportValidity()) return;
    saving = pageSize.disabled = save.disabled = true;
    try {
      const updated = await api.updateConsoleSettings({ expectedRevision: revision, rowPageSize: Number(pageSize.value) });
      revision = updated.revision;
      edited = false;
      feedback.textContent = "Saved for future queries. Existing results and transactions are unchanged.";
    } catch (error) {
      if (error.code === "console_settings_changed") await reload(true);
      else feedback.textContent = error.message;
    } finally {
      saving = pageSize.disabled = false;
      save.disabled = revision == null;
    }
  });
  return preferences;
}
