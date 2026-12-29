import { element } from "#common/dom.js";
import { createIconButton, createIconElement } from "#common/ui.js";
import { confirmAction } from "#common/confirmation.js";
import { modelSelect, disposeSelects, modelPickerFor } from "./select.js";
import { previewOutputs } from "./preview-state.js";
import { openMeasureEditor } from "./measure-editor.js";

const hint = text => element("p", { className: "hint", text });

export function renderMeasurePlan(plan, draft) {
  const measure = draft.measures.find(item => item.id === plan.id);
  const fact = draft.nodes.find(node => node.id === plan.grain.table);
  const filters = plan.effectiveScopes.map(({ id, alternativeId, requiredByMeasure }) => {
    const scope = draft.scopes.find(item => item.id === id);
    const option = scope?.alternatives.find(item => item.id === alternativeId);
    const choice = scope?.alternatives.length > 1 ? ` · ${option?.label || alternativeId}` : "";
    return `${scope?.label || id}${choice}${requiredByMeasure ? " (required by measure)" : ""}`;
  });
  for (const [index, filter] of draft.reportFilters.entries()) filters.push(filter.label || `Report filter ${index + 1}`);
  return element("section", { className: "measure-plan", attrs: { "aria-label": "Measure details" } }, [
    element("strong", { text: `${plan.label} · revision ${plan.modelRevision}` }),
    hint([`${plan.aggregate.replaceAll("_", " ")}(${measure.input.column})`, plan.units, plan.displayFormat !== "auto" && plan.displayFormat].filter(Boolean).join(" · ")),
    hint(`Fact grain · ${fact?.label || plan.grain.table} (${measure.factKey.join(" + ")})`),
    hint(`Effective filters · ${filters.join(", ") || "None"}`),
  ]);
}

export function createMeasurePreview({ getContext, changed, onSelect }) {
  const modelHost = document.getElementById("model-measures");
  const host = document.getElementById("measure-preview");
  let inline, edited;

  function edit(existing, trigger) {
    const { draft, catalog, model } = getContext();
    const target = modelHost.contains(trigger) ? modelHost : host;
    openMeasureEditor({ draft, catalog, existing, onApply(value) {
      const items = draft.measures ||= [];
      if (!existing) items.push(value);
      else if (value) items[items.indexOf(existing)] = value;
      else items.splice(items.indexOf(existing), 1);
      if (!items.length && !model.definition.measures) delete draft.measures;
      edited = value;
      changed({ measures: true, immediate: true });
      const button = [...target.querySelectorAll("button")].find(item => value && item.dataset.measureId === value.id);
      (button || target.querySelector(".new-measure"))?.focus();
    } });
  }

  function addButton(draft) {
    const add = element("button", { className: "ui-button new-measure", type: "button", text: "New measure" });
    add.disabled = draft.measures?.length >= 100;
    add.onclick = () => edit(null, add);
    return add;
  }

  async function choose(id) {
    const { model, draft } = getContext();
    const pin = id && { id, modelRevision: model.revision };
    const { measure, groups } = previewOutputs({ ...draft, measure: pin }, model);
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

  function render() {
    const { draft, model, definitionDirty } = getContext();
    const items = draft.measures || [];
    const heading = element("h3", {}, ["Measures", element("span", { text: items.length || "" })]);
    const list = element("div", { className: "measure-list" });
    for (const item of items) {
      const button = element("button", { type: "button", dataset: { measureId: item.id },
        attrs: { "aria-label": `Edit measure ${item.label}` } }, [
        element("strong", { text: item.label }),
        element("small", { text: `${item.aggregate.replaceAll("_", " ")}(${item.input.column})${item.visibility === "hidden" ? " · Hidden" : ""}` }),
      ]);
      const pencil = createIconElement("edit");
      pencil.classList.add("ui-leading-icon");
      button.prepend(pencil);
      button.onclick = () => edit(item, button);
      list.append(button);
    }
    modelHost.replaceChildren(element("div", { className: "section-heading" }, [heading, addButton(draft)]), list);
    const visible = (model.definition.measures || []).filter(item => item.visibility === "visible");
    const { measure, reselect } = previewOutputs(draft, model);
    const row = element("div", { className: "measure-choice" });
    const active = items.find(item => item.id === draft.measure?.id);
    if (visible.length || draft.measure) {
      const choices = [["", inline ? "Restore inline fields" : "Inline fields"], ...visible.map(item => [
        item.id, visible.some(other => other !== item && item.label === other.label) ? `${item.label} · ${item.id}` : item.label,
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
    row.append(addButton(draft));
    disposeSelects(host);
    host.replaceChildren(row);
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
