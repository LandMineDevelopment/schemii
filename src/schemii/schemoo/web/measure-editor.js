import { element } from "#common/dom.js";
import { confirmAction } from "#common/confirmation.js";
import { aggregateChoices, fieldLabel, isCalendarColumn, isNumericColumn, resolveField } from "./model-columns.js";
import { exposedFields, sameDocument } from "./model-state.js";
import { boundFilterSources } from "./model-filter-links.js";
import { summaryLookup } from "./summary-lookup.js";
import { fieldKey } from "./preview-state.js";
import { validationKey, clearEditorValidation, showEditorValidation } from "./editor-validation.js";

const scalar = new Set(["integer", "numeric", "float", "text", "date", "time", "timestamp", "boolean", "uuid"]);
const numericOutput = (input, aggregate) => isNumericColumn(input) || ["count", "count_distinct"].includes(aggregate);
const additive = aggregate => aggregate === "sum" || aggregate === "count";
const note = text => element("p", { className: "hint", text });
const row = (...children) => element("div", { className: "measure-row" }, children);
function labeled(label, control) {
  control.setAttribute("aria-label", label);
  return element("label", { className: "mf-label" }, [label, validationKey(control, label)]);
}

function keysFor(table) {
  const required = new Set(table?.columns.filter(column => column.nullable === false).map(column => column.name));
  const keys = [table?.primaryKey, ...(table?.uniqueKeys || [])];
  return keys.filter(key => key?.length && key.length <= 32 && key.every(name => required.has(name)));
}

// Use the catalog's complete key proofs and the same alias-aware path checks
// as the summary editor. Scopes can test a many-side match without grouping it.
function bindings(draft, catalog, fact) {
  const paths = new Map();
  for (const node of draft.nodes) {
    if (!node.derivation) paths.set(node.id, summaryLookup(draft, catalog, fact, node.id));
  }
  const compatible = new Set(["source", "many_to_one"]);
  const dimensions = new Map(), times = new Map(), inputs = new Map();
  for (const { table, column } of exposedFields(draft, catalog)) {
    if (!compatible.has(paths.get(table)?.status)) continue;
    const field = { table, column };
    const source = resolveField(draft, catalog, field).column;
    if (!scalar.has(source?.family)) continue;
    if (table === fact) inputs.set(column, { ...field, family: source.family });
    dimensions.set(fieldKey(field), field);
    if (isCalendarColumn(source)) times.set(fieldKey(field), field);
  }
  const scopes = draft.scopes.filter(scope => scope.kind === "required" && scope.rowBehavior !== "keep_unmatched"
    && scope.alternatives.length && scope.alternatives.every(option => option.conditions.length)
    && [...boundFilterSources(scope)].every(id => compatible.has(paths.get(id)?.status) || paths.get(id)?.status === "multiplying"));
  return { inputs, dimensions, times, scopes, paths };
}

function select(label, choices, value, change, previous = value) {
  const control = element("select");
  const available = choices.some(([key]) => key === value);
  if (!available) {
    const missing = new Option(previous ? `Unavailable · ${previous}` : "Choose…", "");
    missing.disabled = true;
    control.add(missing);
  }
  for (const [key, text] of choices) control.add(new Option(text, key));
  if (available) control.value = value;
  else control.selectedIndex = 0;
  control.onchange = () => change(control.value);
  return labeled(label, control);
}

function checklist(title, choices, selected, onChange, empty) {
  const count = element("span");
  const group = validationKey(element("fieldset", { className: "measure-checks" }, [
    element("legend", {}, [title, count]),
  ]), title);
  const list = element("div");
  const update = () => { count.textContent = selected.size ? ` · ${selected.size}` : ""; };
  for (const [id, label, unavailable] of choices) {
    const input = element("input", { type: "checkbox" });
    input.checked = selected.has(id);
    input.onchange = () => {
      if (input.checked) selected.add(id);
      else selected.delete(id);
      onChange([...selected]);
      update();
    };
    list.append(element("label", { className: unavailable ? "unavailable" : "" }, [input, label]));
  }
  if (choices.length > 8) {
    const find = element("input", { type: "search", attrs: { placeholder: "Find a field", "aria-label": `Search ${title}` } });
    const none = note("No matches. Try a different name.");
    none.hidden = true;
    find.oninput = () => {
      const query = find.value.toLocaleLowerCase().trim();
      for (const label of list.children) label.hidden = !label.textContent.toLocaleLowerCase().includes(query);
      none.hidden = !!list.querySelector("label:not([hidden])");
    };
    group.append(find, none);
  }
  group.append(choices.length ? list : note(empty));
  update();
  return group;
}

/** Until Apply, every control edits only this dialog's private copy. */
export function openMeasureEditor({ draft, catalog, existing, onApply }) {
  const sources = draft.nodes.filter(node => !node.derivation);
  const keys = new Map(sources.map(node => [node.id, keysFor(catalog.tables.find(t => t.name === node.table))]));
  const initial = keys.get(draft.root)?.length ? draft.root : sources.find(node => keys.get(node.id).length)?.id || sources[0]?.id || "";
  const value = structuredClone(existing || {
    id: crypto.randomUUID(), label: "", visibility: "visible", input: { table: initial, column: "" },
    aggregate: "sum", factKey: keys.get(initial)?.[0] || [], dimensions: [], timeField: null,
    requiredScopeIds: [], units: "", displayFormat: "auto", additivity: "additive",
  });
  const original = structuredClone(value);
  const title = existing ? "Edit measure" : "New measure";
  const dialog = element("dialog", { className: "mf-dialog measure-editor", attrs: { "aria-label": title } });
  const body = element("div", { className: "measure-body" });
  const error = element("p", { className: "mf-dialog-error", attrs: { role: "alert" } });
  const name = element("input", { attrs: { maxlength: 100, placeholder: "Units sold", autofocus: "" } });
  name.value = value.label;
  name.oninput = () => { value.label = name.value; };
  const units = element("input", { attrs: { maxlength: 64, placeholder: "e.g. pieces" } });
  units.value = value.units;
  units.oninput = () => { value.units = units.value; };
  const calculation = row(), presentation = row();
  const labelFor = field => fieldLabel(draft, catalog, field);
  let options, aggregateChosen = !!existing;
  function calculationControls() {
    const input = options.inputs.get(value.input.column);
    const aggregates = aggregateChoices(draft, catalog, value.input).filter(([key]) => key !== "none");
    const numeric = numericOutput(input, value.aggregate);
    const formats = [["auto", "Automatic"]];
    if (numeric) formats.push(["number", "Number"], ["percent", "Percent"]);
    const totals = [["non_additive", "Non-additive"]];
    if (additive(value.aggregate)) totals.unshift(["additive", "Additive"]);
    const changeAggregate = key => {
      aggregateChosen = true;
      value.aggregate = key;
      if (!additive(key)) value.additivity = "non_additive";
      if (!numericOutput(input, key)) value.displayFormat = "auto";
      calculationControls();
      calculation.querySelector("select").focus();
    };
    calculation.replaceChildren(
      select("Aggregate", aggregates, input ? value.aggregate : "", changeAggregate),
      select("Additivity", totals, value.additivity, key => { value.additivity = key; }),
    );
    for (const control of calculation.querySelectorAll("select")) control.disabled = !input;
    presentation.replaceChildren(labeled("Units", units), select("Display format", formats, value.displayFormat, key => { value.displayFormat = key; }));
  }

  function render() {
    const fact = value.input.table;
    options = bindings(draft, catalog, fact);
    const factKeys = keys.get(fact) || [];
    const factControl = select("Fact table", sources.map(node => [node.id, node.label]), fact, table => {
      value.input = { table, column: "" };
      value.factKey = keys.get(table)?.[0] || [];
      render();
      body.querySelector('[data-validation-key="Fact table"]').focus();
    });
    const keyControl = select("Ordered fact key", factKeys.map(key => [JSON.stringify(key), key.join(" + ")]),
      value.factKey.length ? JSON.stringify(value.factKey) : "", key => { value.factKey = JSON.parse(key); }, value.factKey.join(" + "));
    const inputs = [...options.inputs].map(([name, field]) => [name, `${name} · ${field.family}`]);
    const typed = options.inputs.get(value.input.column)?.family === value.input.family;
    const inputControl = select("Input field", inputs, typed ? value.input.column : "", column => {
      value.input = options.inputs.get(column);
      inputControl.querySelector(".hint")?.remove();
      if (!aggregateChosen || !aggregateChoices(draft, catalog, value.input).some(([key]) => key === value.aggregate)) {
        value.aggregate = isNumericColumn(value.input) ? "sum" : "count";
      }
      if (!numericOutput(value.input, value.aggregate)) value.displayFormat = "auto";
      calculationControls();
    });
    if (!factKeys.length) factControl.append(note("Choose a table with a complete, non-null primary or unique key."));
    if (!inputs.length) inputControl.append(note("Expose a supported physical field on this table first."));
    if (!typed && value.input.column) inputControl.append(note(`Review the source or type of ${value.input.column}.`));
    const dimensions = [...options.dimensions].map(([key, field]) => [key, labelFor(field)]);
    const selected = new Map(value.dimensions.map(field => [fieldKey(field), field]));
    for (const [key, field] of selected) {
      if (!options.dimensions.has(key)) dimensions.unshift([key, `${labelFor(field)} · unavailable`, true]);
    }
    const groups = checklist("Compatible dimensions", dimensions, new Set(selected.keys()), ids => {
      value.dimensions = ids.map(id => options.dimensions.get(id) || selected.get(id));
    }, "Expose a field on the fact table or a connected lookup.");
    const repeating = sources.filter(node => options.paths.get(node.id)?.status === "multiplying");
    if (repeating.length) groups.append(note(`Excluded to prevent repeated facts · ${repeating.map(node => node.label).join(", ")}`));
    const filters = options.scopes.map(scope => [scope.id, scope.label || scope.id]);
    for (const id of value.requiredScopeIds) {
      if (!options.scopes.some(scope => scope.id === id)) filters.unshift([id, `${draft.scopes.find(scope => scope.id === id)?.label || id} · unavailable`, true]);
    }
    const times = [["", "No time field"], ...[...options.times].map(([key, field]) => [key, labelFor(field)])];
    const time = select("Time field", times, value.timeField ? fieldKey(value.timeField) : "",
      key => { value.timeField = options.times.get(key) || null; }, value.timeField && labelFor(value.timeField));
    calculationControls();
    body.replaceChildren(
      row(labeled("Measure name", name), select("Visibility", [["visible", "Visible in Explore"], ["hidden", "Hidden"]], value.visibility, key => { value.visibility = key; })),
      row(factControl, keyControl), row(inputControl, time), calculation, presentation,
      groups, checklist("Required filters", filters, new Set(value.requiredScopeIds), ids => { value.requiredScopeIds = ids; },
        "Add an always-evaluated filter that requires matching rows in Filters."),
    );
  }
  function apply() {
    const issues = [];
    const issue = (key, message) => issues.push({ key, message });
    if (!value.label.trim()) issue("Measure name", "Give this measure a name.");
    const factKeys = keys.get(value.input.table);
    if (!factKeys?.length) issue("Fact table", "Choose a table with a complete, non-null key.");
    else if (!factKeys.some(key => sameDocument(value.factKey, key))) issue("Ordered fact key", "Choose a valid ordered key.");
    if (!sameDocument(options.inputs.get(value.input.column), value.input)) issue("Input field", "Choose an exposed input with its current type.");
    if (value.timeField && !options.times.has(fieldKey(value.timeField))) issue("Time field", "Choose an available date or timestamp.");
    if (value.dimensions.length > 64 || value.dimensions.some(field => !options.dimensions.has(fieldKey(field)))) {
      issue("Compatible dimensions", "Choose up to 64 compatible dimensions. Uncheck unavailable fields.");
    }
    if (value.requiredScopeIds.some(id => !options.scopes.some(scope => scope.id === id))) {
      issue("Required filters", "Uncheck unavailable filters or repair them in Filters.");
    }
    if (showEditorValidation(body, error, issues)) return;
    value.label = value.label.trim();
    dialog.close();
    onApply(value);
  }
  const button = (text, action, style = "") => {
    const control = element("button", { type: "button", className: `ui-button ${style}`, text });
    control.onclick = action;
    return control;
  };
  const remove = button("Remove", async () => {
    if (await confirmAction({ title: "Remove measure?", message: `Remove “${existing.label}” from this model?`,
      details: "Previews using it will need a new selection. Save the model to keep this change.",
      confirmLabel: "Remove measure", onConfirm() {} })) {
      dialog.close();
      onApply(null);
    }
  }, "danger");
  dialog.append(element("header", { className: "mf-dialog-header" }, [
    element("div", {}, [element("small", { text: "MODEL MEASURES" }), element("h2", { text: title })]),
  ]), body, element("footer", { className: "mf-dialog-footer" }, [
    element("div", {}, [error, note("Apply to the draft, then save the model to use it in Explore.")]),
    existing ? remove : null, button("Cancel", () => dialog.close()), button("Apply to model", apply, "primary"),
  ]));
  body.oninput = () => {
    clearEditorValidation(body, error);
    dialog.toggleAttribute("data-modified", !sameDocument(value, original));
  };
  body.onchange = body.oninput;
  dialog.addEventListener("close", () => { clearEditorValidation(body, error); dialog.remove(); }, { once: true });
  render();
  document.body.append(dialog);
  dialog.showModal();
}
