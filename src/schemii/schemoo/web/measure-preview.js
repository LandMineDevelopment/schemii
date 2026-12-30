import { element } from "#common/dom.js";
import { createIconButton, createIconElement } from "#common/ui.js";
import { confirmAction } from "#common/confirmation.js";
import { canAuthor, currentAccount } from "#common/accounts-session.js";
import { dashboardLink } from "./dashboard-link.js";
import { modelSelect, disposeSelects, modelPickerFor } from "./select.js";
import { previewOutputs } from "./preview-state.js";
import { openMeasureEditor } from "./measure-editor.js";
import { bindMeasure, calculationDetails, measureIndex, measureLabel } from "./measure-choices.js";

const hint = text => element("p", { className: "hint", text });

export function renderMeasurePlan(plan, draft) {
  const index = measureIndex(draft);
  const measure = index.get(plan.calculation ? plan.componentIds[0] : plan.id);
  const fact = draft.nodes.find(node => node.id === plan.grain.table);
  const details = plan.calculation ? calculationDetails(plan.calculation, index)
    : [`${plan.aggregate.replaceAll("_", " ")}(${measure.input.column})`];
  const format = [plan.units, plan.displayFormat !== "auto" && plan.displayFormat].filter(Boolean);
  if (plan.calculation && format.length) details.push(`Display · ${format.join(" · ")}`);
  else if (format.length) details[0] += ` · ${format.join(" · ")}`;
  const filters = plan.effectiveScopes.map(({ id, alternativeId, requiredByMeasure }) => {
    const scope = draft.scopes.find(item => item.id === id);
    const option = scope?.alternatives.find(item => item.id === alternativeId);
    const choice = scope?.alternatives.length > 1 ? ` · ${option?.label || alternativeId}` : "";
    return `${scope?.label || id}${choice}${requiredByMeasure ? " (required by measure)" : ""}`;
  });
  for (const [index, filter] of draft.reportFilters.entries()) filters.push(filter.label || `Report filter ${index + 1}`);
  return element("section", { className: "measure-plan", attrs: { "aria-label": "Measure details" } }, [
    element("strong", { text: `${plan.label} · revision ${plan.modelRevision}` }),
    ...details.map(hint),
    hint(`Fact grain · ${fact?.label || plan.grain.table} (${measure.factKey.join(" + ")})`),
    hint(`Effective filters · ${filters.join(", ") || "None"}`),
  ]);
}

export function createMeasurePreview({ getContext, changed, onSelect }) {
  const modelHost = document.getElementById("model-measures");
  const host = document.getElementById("measure-preview");
  let inline, edited;

  function edit(existing, trigger, calculated = !!existing?.operation) {
    const { draft, catalog, model } = getContext();
    const target = modelHost.contains(trigger) ? modelHost : host;
    const collection = calculated ? "calculations" : "measures";
    openMeasureEditor({ draft, catalog, existing, calculated, onApply(value) {
      const items = draft[collection] ||= [];
      if (!existing) items.push(value);
      else if (value) items[items.indexOf(existing)] = value;
      else items.splice(items.indexOf(existing), 1);
      if (!items.length && !model.definition[collection]) delete draft[collection];
      edited = value;
      changed({ measures: true, immediate: true });
      const button = [...target.querySelectorAll("button")].find(item => value && item.dataset.measureId === value.id);
      (button || target.querySelector(calculated ? ".new-calculation" : ".new-measure"))?.focus();
    } });
  }

  function addButtons(draft) {
    const add = (kind, items) => {
      const button = element("button", { className: `ui-button new-${kind}`, type: "button", text: `New ${kind}` });
      button.disabled = items?.length >= 100;
      button.onclick = () => edit(null, button, kind === "calculation");
      return button;
    };
    return element("div", { className: "measure-actions" }, [add("measure", draft.measures), add("calculation", draft.calculations)]);
  }

  async function choose(id) {
    const { model, draft } = getContext();
    const pin = id && { id, modelRevision: model.revision };
    const { measure, groups } = previewOutputs({ ...draft, measure: pin }, model);
    if (id && !measure) return render();
    const selections = Object.entries(draft.selections || {});
    const compatible = selections.filter(([scopeId, selection]) => {
      const scope = draft.scopes.find(item => item.id === scopeId);
      return scope && (!selection.alternativeId || scope.alternatives.some(item => item.id === selection.alternativeId));
    });
    const removed = id ? draft.fields.length - groups.length : 0;
    const unavailable = selections.length - compatible.length;
    const changes = [];
    if (removed) changes.push(`${removed} incompatible output${removed === 1 ? "" : "s"}`);
    if (unavailable) changes.push(`${unavailable} unavailable filter selection${unavailable === 1 ? "" : "s"}`);
    if (changes.length && !await confirmAction({
      title: id ? "Use this measure?" : "Use inline fields?",
      message: `Switching to ${measure ? "“" + measure.label + "”" : "inline fields"} removes ${changes.join(" and ")} from this preview.`,
      details: "Review the remaining filters before running. Saved previews only change when you save them.",
      confirmLabel: id ? "Use measure" : "Use inline fields", busyLabel: "Selecting…", destructive: false, onConfirm() {},
    })) {
      render();
      focusPicker();
      return;
    }
    if (getContext().draft !== draft) return;
    if (unavailable) draft.selections = Object.fromEntries(compatible);
    if (!id) {
      if (inline) Object.assign(draft, inline);
      else draft.root ||= draft.defaultRoot;
      inline = null;
      delete draft.measure;
    } else {
      if (!draft.measure) inline = { root: draft.root, fields: draft.fields };
      Object.assign(draft, { measure: pin, root: measure.input.table, fields: groups });
    }
    onSelect();
    focusPicker();
  }

  function focusPicker() {
    const input = host.querySelector("input");
    if (!input) return host.querySelector("button")?.focus();
    input.focus();
    modelPickerFor(input)?.close();
  }

  function dashboardAction() {
    const action = element("button", { className: "ui-button", type: "button", text: "Use in dashboard",
      attrs: { "aria-describedby": "dashboard-link-hint" } });
    const icon = createIconElement("schemer");
    icon.classList.add("ui-leading-icon");
    action.prepend(icon);
    const description = "Opens Schemer in a new tab. Explore filters stay here.";
    const note = hint(description);
    note.id = "dashboard-link-hint";
    note.setAttribute("role", "status");
    const section = element("div", { className: "dashboard-action", hidden: true }, [action, note]);
    action.onclick = () => {
      // Output edits update the field list without remounting this action.
      try {
        const url = dashboardLink(getContext());
        note.textContent = description;
        window.open(url, "_blank", "noopener,noreferrer");
      }
      catch (error) { note.textContent = error.message; }
    };
    currentAccount().then(account => {
      if (canAuthor(account) && canAuthor(account, "schemoo")) section.hidden = false;
    }).catch(() => {
      section.hidden = false;
      note.textContent = "Couldn’t check dashboard access. Select the measure again to retry.";
      action.disabled = true;
    });
    return section;
  }

  function render() {
    const { draft, model, definitionDirty } = getContext();
    const items = [...measureIndex(draft).values()];
    const heading = element("h3", {}, ["Measures", element("span", { text: items.length || "" })]);
    const list = element("div", { className: "measure-list" });
    for (const item of items) {
      const summary = item.aggregate ? `${item.aggregate.replaceAll("_", " ")}(${item.input.column})`
        : item.operation === "ratio" ? "Ratio" : "Percent of total";
      const button = element("button", { type: "button", dataset: { measureId: item.id },
        attrs: { "aria-label": `Edit ${item.operation ? "calculation" : "measure"} ${item.label}` } }, [
        element("strong", { text: item.label }),
        element("small", { text: `${summary}${item.visibility === "hidden" ? " · Hidden" : ""}` }),
      ]);
      const pencil = createIconElement("edit");
      pencil.classList.add("ui-leading-icon");
      button.prepend(pencil);
      button.onclick = () => edit(item, button);
      list.append(button);
    }
    modelHost.replaceChildren(element("div", { className: "section-heading" }, [heading, addButtons(draft)]), list);
    const saved = measureIndex(model.definition);
    const visible = [...saved.values()].filter(item => item.visibility === "visible" && !bindMeasure(saved, item).issue);
    const { measure, reselect } = previewOutputs(draft, model);
    const row = element("div", { className: "measure-choice" });
    const active = items.find(item => item.id === draft.measure?.id);
    if (visible.length || draft.measure) {
      const choices = [["", inline ? "Restore inline fields" : "Inline fields"], ...visible.map(item => [
        item.id, measureLabel(item, visible),
      ])];
      const picker = modelSelect("Saved measure", choices, reselect ? null : measure?.id || "", id => void choose(id));
      const input = picker.querySelector("input");
      if (reselect) input.placeholder = "Choose measure";
      modelPickerFor(input).setDisabled(definitionDirty);
      row.append(picker);
      if (active) {
        const button = createIconButton({ icon: "edit", label: "Edit selected measure" });
        button.dataset.measureId = active.id;
        button.onclick = () => edit(active, button);
        row.append(button);
      }
    } else row.append(element("span", { className: "hint", text: "Inline fields" }));
    disposeSelects(host);
    host.replaceChildren(row, addButtons(draft));
    if (measure && !definitionDirty) host.append(dashboardAction());
    if (definitionDirty && edited && items.includes(edited)) {
      const notice = hint(`“${edited.label}” is in your draft. Save the model to keep it.`);
      notice.setAttribute("role", "status");
      host.append(notice);
    } else if (definitionDirty && items.length && !draft.measure) host.append(hint("Save the model to use its measures."));
    if (draft.measure && !measure) {
      host.prepend(hint(`Pinned to revision ${draft.measure.modelRevision}${active?.visibility === "visible" ? " · Now called “" + active.label + "”" : ""}`));
    }
  }

  function reset() {
    document.querySelector(".measure-editor[open]")?.close();
    inline = edited = null;
    disposeSelects(host);
    host.replaceChildren();
    modelHost.replaceChildren();
  }
  return { render, reset };
}
