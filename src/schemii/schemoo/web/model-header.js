const $ = id => document.getElementById(id);

export function setModelName(value) {
  const input = $("model-name");
  if (input.value !== value) input.value = value;
  input.title = value;
  $("model-name-display").textContent = value;
  if (value) $("model-name-heading").setAttribute("aria-label", value);
  else $("model-name-heading").removeAttribute("aria-label");
}

export function setEditorAvailable(available) {
  $("workbench").inert = !available;
  for (const id of ["model-name", "reload-model", "delete-model", "show-model", "show-filters",
    "show-explore", "show-query", "add-table", "zoom-in", "zoom-out", "fit"]) $(id).disabled = !available;
  if (!available) $("save-model").disabled = true;
}

export function resetEditor() {
  setModelName("");
  setEditorAvailable(false);
  $("inspector").hidden = $("table-inspector").hidden = $("query-dock").hidden = true;
  $("show-query").setAttribute("aria-pressed", "false");
  $("show-explore").classList.remove("has-warning");
  $("show-filters").classList.remove("has-warning");
  $("show-filters").removeAttribute("aria-description");
  delete $("show-filters").dataset.uiTooltip;
  for (const id of ["root", "sources", "relationships", "source-count", "relationship-count", "limitations",
    "model-filters", "filters-status", "preview-root", "plan-status", "warnings", "fields", "field-count",
    "parameter-values", "report-filters", "selection-inspector", "alias-tools", "zoom-level"]) $(id).replaceChildren();
  $("find-source").value = "";
  $("sql").textContent = "Select fields to build a query.";
  $("graph-status").classList.remove("has-cycles");
  $("graph-status").textContent = "Use Open models to choose or create a model.";
  $("target").textContent = "";
  $("draft-status").classList.remove("dirty");
  $("draft-status").textContent = "No model open";
}

export function explainTools() {
  const tooltips = {
    example: "Load the acyclic staffing example with organization and time filters. Save afterward to keep this model.",
    reset: "Replace this editable model with warehouse foreign keys, including cycles. Does not change the database. Save afterward to keep it.",
    "show-model": "Edit model: starting table and connections.",
    "show-explore": "Configure preview: independent output fields, measures, column order, parameters, and report filters.",
    "show-query": "Inspect the generated SQL and the last preview's rows.",
    "sql-tab": "SQL compiled from the selected fields, model rules, and report filters.",
    "results-tab": "Rows from your last read-only preview. Changed selections require another run.",
    run: "Run a read-only preview of up to 100 rows. Required active parameters must have values and the model must be cycle-free.",
    fit: "Zoom and center to show all model objects.",
  };
  for (const [id, text] of Object.entries(tooltips)) {
    // Focusing the newly opened pane on touch must not leave a hover tip over it.
    if (id.endsWith("-tab") && matchMedia("(hover: none)").matches) $(id).setAttribute("aria-description", text);
    else $(id).dataset.uiTooltip = text;
  }
}

export function renderDraftStatus({ model, dirty, needsSave, saving, conflicted, blocked }) {
  $("save-model").disabled = blocked || !dirty;
  const status = conflicted ? "Save conflict · reload to continue"
    : saving ? "Saving model…"
    : needsSave ? "Save model to run preview"
    : dirty ? "Unsaved changes"
    : `Saved · revision ${model.revision} · read-only preview`;
  if ($("draft-status").textContent !== status) $("draft-status").textContent = status;
  $("draft-status").classList.toggle("dirty", dirty || conflicted);
}
