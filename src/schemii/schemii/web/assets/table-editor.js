import { element, replace } from "#common/dom.js";
import { clearDraftErrorOnEdit, draftError } from "./draft-validation.js";
import { updateDesignTable } from "./design.js";
import { api } from "./api.js";
import { columnTypeKey, conversionCheckMessage, createColumnTypeAnalysis, supportsIdentity } from "./column-type-analysis.js";
import { createIconButton } from "/assets/common/ui.js";
import { createSearchableSelect } from "/assets/common/searchable-select.js";
import { installSortableList } from "/assets/common/sortable.js";
import {
  composePostgresTypeModifier,
  parsePostgresTypeModifier,
  postgresTypeModifierSummary,
  postgresTypeOptions,
} from "/assets/common/postgres-types.js";

export function createTableEditor({
  elements, signal, getContext,
  setSubmitting, onDraftChange, onSettled,
  saveTable,
  onSaved,
  conflictPanel,
  requestDesignObjectDeletion,
  changeTransitions,
  notify,
  showExpressionHelp,
  analyzeColumnType,
  loadTypeAnalysisHistory = api.getDesignHistory,
}) {
  let editingId = null;
  let dirty = false;
  let populating = false;
  let savedTable = null;
  let primaryIds = new Set();
  const savedByRow = new Map();
  const changedRows = new Set();
  const unsavedStatus = element("span", { text: "Unsaved changes · save to edit related objects." });
  let designColumnDraftSequence = 0;
  const clearTableError = clearDraftErrorOnEdit(elements.designTableForm);
  const message = element("p", { attrs: { role: "status", "aria-atomic": "true" } });
  const action = element("button", { type: "button", className: "ui-button compact", hidden: true });
  const progress = element("div", { className: "design-type-progress" }, [message, action]);
  elements.inspectorDesignColumns.before(progress);
  let checks = null;

  function showProgress(status) {
    const text = conversionCheckMessage(status);
    if (text === message.textContent) return;
    if (!text && document.activeElement === action) elements.inspectorTableName.focus();
    message.textContent = text;
    action.hidden = !text;
    progress.classList.toggle("design-type-warning", Boolean(status.error));
    const retry = status.stopped || Boolean(status.error);
    action.onclick = !text ? null : retry ? checks.retry : checks.stop;
    action.textContent = retry ? "Retry" : "Stop";
    action.setAttribute("aria-label", `${action.textContent} conversion checks`);
  }

  // A new revision can retain the mounted draft. Compare its inputs to the
  // new saved types by ID, even if the analyst reordered or removed rows.
  function syncTypeAnalysis() {
    if (checks?.active()) return;
    const { activeWorkspace, design } = getContext();
    if (!activeWorkspace?.connectionId && !checks) return;
    checks?.dispose();
    const container = elements.inspectorDesignColumns;
    checks = activeWorkspace?.connectionId ? createColumnTypeAnalysis({
      workspaceId: activeWorkspace.id, design, loadHistory: loadTypeAnalysisHistory, analyze: analyzeColumnType,
      isActive: () => getContext().activeWorkspace?.id === activeWorkspace.id
        && getContext().activeWorkspace?.connectionId === activeWorkspace.connectionId
        && getContext().design === design && container.isConnected,
      onStatus: showProgress,
    }) : null;
    const saved = design?.content.tables.find(table => table.id === editingId);
    const types = new Map(saved?.columns.map(column => [column.id, column.dataType]));
    showProgress({ remaining: 0 });
    for (const row of container.children) row.__watchType(checks, types.get(row.dataset.designColumnId));
  }

  function appendDesignColumn({
    id = null,
    name = "",
    dataType = "text",
    nullable = true,
    primary = false,
    defaultExpression = null,
    identity = null,
    generatedExpression = null,
  } = {}, {
    container = elements.designColumns,
    sorter = designTableColumnSorter,
    onMutate = clearTableError,
  } = {}) {
    designColumnDraftSequence += 1;
    const unnamed = `new column ${designColumnDraftSequence}`;
    const transitionId = id || `draft-column-${designColumnDraftSequence}`;
    const row = element("div", {
      className: "design-column-row",
      dataset: {
        designColumnId: id || "",
        sortKey: transitionId,
        changeObjectId: transitionId,
        changeRoot: "",
        changeField: "order check index relationship",
      },
    });
    const sortHandle = createIconButton({
      icon: "drag",
      label: `Reorder ${name || "new column"}`,
      tooltip: `Drag to reorder ${name || "new column"}`,
      className: "compact design-sort-handle",
    });
    sortHandle.dataset.sortHandle = "";
    const nameInput = element("input", { attrs: { required: "", maxlength: "63", autocomplete: "off", value: name, placeholder: "column_name", "aria-label": "Column name" }, dataset: { designColumnName: "" } });
    const typeSelector = createSearchableSelect({
      value: dataType,
      options: postgresTypeOptions({ customTypes: getContext().catalog?.types, currentValue: dataType }),
      label: `PostgreSQL type for ${name || unnamed}`,
      placeholder: "Search types",
      required: true,
      dataset: { designColumnType: "" },
      noResultsText: "No matching PostgreSQL type",
    });
    const typeInput = typeSelector.input;
    const typeWarning = element("p", { className: "design-type-warning", hidden: true });
    typeWarning.id = `conversion-warning-${designColumnDraftSequence}`;
    typeInput.setAttribute("aria-describedby", typeWarning.id);
    const showAnalysis = ({ status, analysis }) => {
      typeWarning.hidden = status !== "conversion-required";
      typeWarning.textContent = typeWarning.hidden ? ""
        : `${analysis.reason}. You can save this design. Choose how to convert existing values during migration. Strict conversion is recommended.`;
    };
    row.__watchType = (session, originalType) => {
      row.__typeAnalysis = id && originalType && session?.add({
        columnId: id, originalType, targetType: typeInput.value, isActive: () => row.isConnected, onChange: showAnalysis,
      });
      if (!row.__typeAnalysis) showAnalysis({ status: "idle" });
    };
    typeSelector.root.dataset.changeObjectId = transitionId;
    typeSelector.root.dataset.changeField = "dataType";
    const typeModifierCopy = element("span", { className: "design-type-modifier-summary" });
    const lengthInput = element("input", {
      type: "number",
      attrs: { min: "1", step: "1", inputmode: "numeric", placeholder: "Unlimited", "aria-label": "Maximum type length" },
      dataset: { designTypeLength: "" },
    });
    const precisionInput = element("input", {
      type: "number",
      attrs: { min: "1", max: "1000", step: "1", inputmode: "numeric", placeholder: "Any", "aria-label": "Numeric precision" },
      dataset: { designTypePrecision: "" },
    });
    const scaleInput = element("input", {
      type: "number",
      attrs: { min: "-1000", max: "1000", step: "1", inputmode: "numeric", placeholder: "0", "aria-label": "Numeric scale" },
      dataset: { designTypeScale: "" },
    });
    const fractionalInput = element("input", {
      type: "number",
      attrs: { min: "0", max: "6", step: "1", inputmode: "numeric", placeholder: "Default", "aria-label": "Fractional seconds precision" },
      dataset: { designTypeFractional: "" },
    });
    const lengthField = element("label", { className: "design-type-modifier-field" }, [
      element("span", { text: "Maximum length" }),
      lengthInput,
      element("small", { text: "Leave blank for the PostgreSQL default." }),
    ]);
    const precisionField = element("label", { className: "design-type-modifier-field" }, [
      element("span", { text: "Precision" }),
      precisionInput,
      element("small", { text: "Total significant digits · 1–1000." }),
    ]);
    const scaleField = element("label", { className: "design-type-modifier-field" }, [
      element("span", { text: "Scale" }),
      scaleInput,
      element("small", { text: "Digits after the decimal · −1000–1000." }),
    ]);
    const fractionalField = element("label", { className: "design-type-modifier-field" }, [
      element("span", { text: "Fractional seconds" }),
      fractionalInput,
      element("small", { text: "Digits after the second · 0–6." }),
    ]);
    const typeModifierDetails = element("details", { className: "design-type-modifiers" }, [
      element("summary", {}, [
        element("span", { text: "Customize type limits" }),
        typeModifierCopy,
      ]),
      element("div", { className: "design-type-modifier-fields" }, [lengthField, precisionField, scaleField, fractionalField]),
    ]);
    typeModifierDetails.dataset.changeObjectId = transitionId;
    typeModifierDetails.dataset.changeField = "dataType";

    const typeOptions = currentValue => postgresTypeOptions({ customTypes: getContext().catalog?.types, currentValue });
    const clearModifierValidity = () => {
      for (const input of [lengthInput, precisionInput, scaleInput, fractionalInput]) input.setCustomValidity("");
    };
    const syncTypeModifierEditor = ({ expand = false } = {}) => {
      const modifier = parsePostgresTypeModifier(typeInput.value);
      clearModifierValidity();
      typeModifierDetails.hidden = !modifier;
      row.classList.toggle("has-type-modifiers", Boolean(modifier));
      if (!modifier) {
        typeModifierDetails.open = false;
        return;
      }
      lengthField.hidden = modifier.kind !== "length";
      precisionField.hidden = modifier.kind !== "numeric";
      scaleField.hidden = modifier.kind !== "numeric";
      fractionalField.hidden = modifier.kind !== "fractional";
      lengthInput.max = String(modifier.maxLength || "");
      lengthInput.value = modifier.length ?? "";
      precisionInput.value = modifier.kind === "numeric" ? (modifier.precision ?? "") : "";
      scaleInput.value = modifier.kind === "numeric" ? (modifier.scale ?? "") : "";
      fractionalInput.value = modifier.kind === "fractional" ? (modifier.precision ?? "") : "";
      typeModifierCopy.textContent = postgresTypeModifierSummary(modifier);
      if (expand) typeModifierDetails.open = true;
    };
    const applyTypeModifiers = event => {
      const modifier = parsePostgresTypeModifier(typeInput.value);
      if (!modifier) return;
      clearModifierValidity();
      try {
        const revisedType = composePostgresTypeModifier(modifier, {
          length: lengthInput.value,
          precision: precisionInput.value,
          scale: scaleInput.value,
        });
        const finalType = modifier.kind === "fractional"
          ? composePostgresTypeModifier(modifier, { precision: fractionalInput.value })
          : revisedType;
        typeSelector.setOptions(typeOptions(finalType));
        typeSelector.setValue(finalType);
        typeModifierCopy.textContent = postgresTypeModifierSummary(parsePostgresTypeModifier(finalType));
        row.__typeAnalysis?.select(typeInput.value);
      } catch (error) {
        event.currentTarget.setCustomValidity(error.message);
      }
    };
    for (const input of [lengthInput, precisionInput, scaleInput, fractionalInput]) {
      input.addEventListener("input", applyTypeModifiers);
    }
    typeInput.addEventListener("change", () => {
      typeSelector.setOptions(typeOptions(typeInput.value));
      syncTypeModifierEditor({ expand: true });
      syncBehavior();
      row.__typeAnalysis?.select(typeInput.value);
    });
    const nullableInput = element("input", { type: "checkbox", dataset: { designColumnNullable: "" } });
    nullableInput.checked = nullable && !primary;
    const primaryInput = element("input", { type: "checkbox", dataset: { designColumnPrimary: "" } });
    primaryInput.checked = primary;
    const behaviorSelect = element("select", { dataset: { designColumnBehavior: "" }, attrs: { "aria-label": `Value behavior for ${name || unnamed}` } });
    const behaviorOptions = [
      ["none", "Entered by the application"],
      ["default", "Default expression"],
      ["identity_by_default", "Identity · by default"],
      ["identity_always", "Identity · always"],
      ["generated", "Generated from columns"],
    ];
    for (const [value, label] of behaviorOptions) behaviorSelect.append(element("option", { text: label, attrs: { value } }));
    behaviorSelect.value = generatedExpression ? "generated"
      : identity ? `identity_${identity}` : defaultExpression ? "default" : "none";
    const expressionInput = element("input", {
      attrs: { maxlength: "262144", autocomplete: "off", value: generatedExpression || defaultExpression || "" },
      dataset: { designColumnExpression: "" },
    });
    const expressionTitle = element("span");
    const expressionHelp = createIconButton({
      icon: "info",
      label: "Allowed calculated-column expression syntax",
      tooltip: "Allowed calculated-column expression syntax",
      className: "compact",
    });
    expressionHelp.addEventListener("click", () => showExpressionHelp());
    const expressionHeading = element("span", { className: "design-expression-heading" }, [expressionTitle, expressionHelp]);
    const expressionField = element("div", { className: "design-expression-field" }, [expressionHeading, expressionInput]);
    const cueField = (node, fields) => {
      node.dataset.changeObjectId = transitionId;
      node.dataset.changeField = fields;
    };
    cueField(nameInput, "name");
    cueField(nullableInput, "nullable");
    cueField(primaryInput, "primary unique");
    cueField(behaviorSelect, "defaultExpression identity generatedExpression");
    cueField(expressionInput, "defaultExpression generatedExpression");
    const syncBehavior = () => {
      const generated = behaviorSelect.value === "generated";
      const defaulted = behaviorSelect.value === "default";
      const identityBehavior = behaviorSelect.value.startsWith("identity_");
      const compatible = supportsIdentity(typeInput.value);
      for (const option of behaviorSelect.options) {
        if (option.value.startsWith("identity_")) option.disabled = !compatible;
      }
      behaviorSelect.setCustomValidity(identityBehavior && !compatible
        ? "Choose smallint, integer or bigint for identity, or select another value behavior." : "");
      expressionField.hidden = !generated && !defaulted;
      expressionTitle.textContent = generated ? "Generation expression" : "Default expression";
      expressionHelp.hidden = !generated;
      expressionInput.placeholder = generated ? "quantity * unit_price" : "now()";
      expressionInput.setAttribute("aria-label", generated ? "Generation expression" : "Default expression");
      expressionInput.required = generated || defaulted;
      nullableInput.disabled = primaryInput.checked || identityBehavior;
      if (nullableInput.disabled) nullableInput.checked = false;
    };
    primaryInput.addEventListener("change", syncBehavior);
    behaviorSelect.addEventListener("change", syncBehavior);
    const remove = createIconButton({
      icon: "delete",
      label: `Remove ${name || unnamed}`,
      tooltip: "Remove column",
      className: "compact danger design-column-remove",
    });
    nameInput.addEventListener("input", () => {
      const label = nameInput.value.trim() || unnamed;
      behaviorSelect.setAttribute("aria-label", `Value behavior for ${label}`);
      typeSelector.setLabel(`PostgreSQL type for ${label}`);
      remove.setAttribute("aria-label", `Remove ${label}`);
      sorter.refreshLabel(row);
    });
    remove.addEventListener("click", () => {
      if (container.childElementCount === 1) {
        notify("A designed table needs at least one column.");
        return;
      }
      const removeDraftRow = async () => {
        if (row.dataset.changeRemoving === "true") return;
        row.dataset.changeRemoving = "true";
        remove.disabled = true;
        const prepared = await changeTransitions.prepare([{
          objectId: transitionId,
          operation: "remove",
          tone: "amber",
        }]);
        typeSelector.destroy();
        row.__typeAnalysis?.dispose();
        row.remove();
        sorter.refresh();
        onMutate?.();
        changeTransitions.reflow(prepared);
      };
      if (!id) {
        void removeDraftRow();
        return;
      }
      requestDesignObjectDeletion(id, {
        statusTarget: container === elements.inspectorDesignColumns ? elements.inspectorTableStatus : elements.designTableStatus,
        onConfirmed: removeDraftRow,
      });
    });
    row.append(
      sortHandle,
      element("label", { className: "design-column-name" }, [element("span", { text: "Name" }), nameInput]),
      element("label", { className: "design-column-type" }, [element("span", { text: "PostgreSQL type" }), typeSelector.root]),
      element("label", { className: "design-column-check design-column-nullable" }, [nullableInput, element("span", { text: "Nullable" })]),
      element("label", { className: "design-column-check design-column-primary" }, [primaryInput, element("span", { text: "Primary" })]),
      remove,
      typeModifierDetails,
      element("div", { className: "design-column-value" }, [
        typeWarning,
        element("label", {}, [element("span", { text: "Value behavior" }), behaviorSelect]),
        expressionField,
      ]),
    );
    syncTypeModifierEditor();
    syncBehavior();
    row.__designTypeSelector = typeSelector;
    row.__readColumn = () => {
      const behavior = behaviorSelect.value;
      const type = typeInput.value;
      return {
        id,
        name: nameInput.value,
        dataType: type === dataType || columnTypeKey(type) === columnTypeKey(dataType) ? dataType : type,
        nullable: nullableInput.checked,
        primary: primaryInput.checked,
        defaultExpression: behavior === "default" ? expressionInput.value : null,
        identity: behavior === "identity_always" ? "always" : behavior === "identity_by_default" ? "by_default" : null,
        generatedExpression: behavior === "generated" ? expressionInput.value : null,
      };
    };
    container.append(row);
    if (!populating) sorter.refresh();
    return row;
  }

  function clearDesignColumns(container) {
    if (container === elements.inspectorDesignColumns) {
      savedTable = null;
      savedByRow.clear();
      changedRows.clear();
      primaryIds.clear();
      checks?.dispose();
      checks = null;
      showProgress({ remaining: 0 });
    }
    for (const row of container.children) row.__designTypeSelector?.destroy();
    replace(container);
  }

  function designColumnValues(container = elements.designColumns) {
    return Array.from(container.children, row => row.__readColumn());
  }

  function inspectorTableContext() {
    return {
      container: elements.inspectorDesignColumns,
      sorter: inspectorTableColumnSorter,
      onMutate: markInspectorTableDirty,
    };
  }

  function updateInspectorColumnCount() {
    elements.inspectorColumnCount.textContent = String(elements.inspectorDesignColumns.childElementCount);
  }

  function updateInspectorTableActions() {
    const busy = getContext().designSubmitting || getContext().catalogLoading || getContext().layoutConflict;
    elements.saveInspectorTableButton.disabled = !dirty || busy;
    elements.discardInspectorTableButton.disabled = !dirty || busy;
    elements.addInspectorColumnButton.disabled = busy;
    elements.inspectorTableForm.toggleAttribute("inert", busy);
    elements.inspectorTableForm.setAttribute("aria-busy", busy ? "true" : "false");
    elements.inspector.classList.toggle("has-table-draft", dirty);
    elements.inspectorContent.toggleAttribute("inert", dirty || busy);
  }

  function checkRow(row) {
    const saved = savedByRow.get(row);
    const value = row.__readColumn();
    const matches = saved && value.id === saved.id && value.name === saved.name
      && value.dataType === saved.dataType && value.nullable === saved.nullable
      && value.primary === primaryIds.has(saved.id)
      && value.defaultExpression === (saved.defaultExpression ?? null)
      && value.identity === (saved.identity ?? null)
      && value.generatedExpression === (saved.generatedExpression ?? null);
    if (matches) changedRows.delete(row);
    else changedRows.add(row);
  }

  function markInspectorTableDirty(event) {
    if (populating || !editingId) return;
    const row = event?.target?.closest?.(".design-column-row");
    if (row && savedByRow.has(row)) checkRow(row);
    else if (event?.target !== elements.inspectorTableName) {
      // Structural edits can change every ordinal. Ordinary input only needs
      // the edited row, including its dependent controls (type, primary, etc).
      savedTable = getContext().design?.content.tables.find(table => table.id === editingId);
      primaryIds = new Set(savedTable?.keys.find(key => key.kind === "primary")?.columnIds || []);
      changedRows.clear();
      savedByRow.clear();
      for (const row of elements.inspectorDesignColumns.children) {
        savedByRow.set(row, savedTable?.columns[savedByRow.size]);
        checkRow(row);
      }
      updateInspectorColumnCount();
    }
    const next = !savedTable || elements.inspectorTableName.value !== savedTable.name
      || savedByRow.size !== savedTable.columns.length || changedRows.size > 0;
    const changed = dirty !== next;
    if (changed) {
      dirty = next;
      updateInspectorTableActions();
      onDraftChange();
    }
    // A failed save can replace the status while the draft stays dirty.
    if (changed || (dirty && elements.inspectorTableStatus.children[0] !== unsavedStatus)) syncRevision();
  }

  function syncRevision() {
    if (!editingId) return;
    syncTypeAnalysis();
    replace(elements.inspectorTableStatus, dirty ? unsavedStatus : element("span", {
      text: `Saved in design revision ${getContext().design?.revision ?? "current"}.`,
    }));
  }

  function populateInspectorTableEditor(table) {
    const hadDraft = dirty;
    populating = true;
    editingId = table.id;
    dirty = false;
    elements.inspectorTableForm.dataset.changeObjectId = table.id;
    elements.inspectorTableForm.dataset.changeRoot = "";
    elements.inspectorTableName.dataset.changeObjectId = table.id;
    elements.inspectorTableName.dataset.changeField = "name";
    elements.inspectorTableName.value = table.name;
    clearDesignColumns(elements.inspectorDesignColumns);
    savedTable = table;
    primaryIds = new Set(table.keys.find(key => key.kind === "primary")?.columnIds || []);
    const context = inspectorTableContext();
    for (const column of table.columns) {
      const row = appendDesignColumn({ ...column, primary: primaryIds.has(column.id) }, context);
      savedByRow.set(row, column);
    }
    inspectorTableColumnSorter.refresh();
    populating = false;
    updateInspectorColumnCount();
    updateInspectorTableActions();
    if (hadDraft) onDraftChange();
    syncRevision();
  }

  function renderInspectorTableEditor(table) {
    const designedTable = table?.designId
      ? getContext().design?.content.tables.find(item => item.id === table.designId) || null
      : null;
    elements.inspector.classList.toggle("is-editable", Boolean(designedTable));
    elements.mainLayout.classList.toggle("inspector-table-editable", Boolean(designedTable));
    elements.inspectorTableForm.hidden = !designedTable;
    if (!designedTable) {
      delete elements.inspectorTableForm.dataset.changeObjectId;
      delete elements.inspectorTableForm.dataset.changeRoot;
      delete elements.inspectorTableName.dataset.changeObjectId;
      delete elements.inspectorTableName.dataset.changeField;
      editingId = null;
      dirty = false;
      elements.inspector.classList.remove("has-table-draft");
      elements.inspectorContent.removeAttribute("inert");
      clearDesignColumns(elements.inspectorDesignColumns);
      replace(elements.inspectorTableStatus);
      return;
    }
    if (editingId === designedTable.id && dirty) {
      if (savedTable !== designedTable) markInspectorTableDirty();
      syncTypeAnalysis();
      elements.inspectorTitle.textContent = elements.inspectorTableName.value.trim() || "Untitled table";
      updateInspectorColumnCount();
      updateInspectorTableActions();
      return;
    }
    populateInspectorTableEditor(designedTable);
  }

  function discardInspectorTableChanges() {
    const table = getContext().design?.content.tables.find(item => item.id === editingId) || null;
    if (!table || getContext().designSubmitting) return;
    populateInspectorTableEditor(table);
    elements.inspectorTitle.textContent = table.name;
    elements.inspectorTableName.focus();
  }

  function releaseDraft() { dirty = false; }

  async function save(afterSave) {
    const { design, editable, designSubmitting } = getContext();
    if (!editable || !design || !dirty || designSubmitting || elements.saveInspectorTableButton.disabled) return;
    if (!elements.inspectorTableForm.reportValidity()) return;
    const tableId = editingId;
    let table;
    try {
      table = updateDesignTable(design.content, tableId, elements.inspectorTableName.value,
        designColumnValues(elements.inspectorDesignColumns));
    } catch (error) {
      replace(elements.inspectorTableStatus, draftError("table", error));
      return;
    }

    setSubmitting(true);
    updateInspectorTableActions();
    onDraftChange();
    replace(elements.inspectorTableStatus, element("span", { text: "Validating and saving the table…" }));
    try {
      // Keep the draft through the layout wait, write and snapshot read.
      // Release it only when the confirmed row is about to be mounted.
      const saved = await saveTable(table, releaseDraft);
      if (saved) afterSave?.(table, saved);
      else if (editingId === tableId) syncRevision();
      return saved;
    } catch (error) {
      if (editingId === tableId) replace(elements.inspectorTableStatus, conflictPanel(error));
    } finally {
      setSubmitting(false);
      updateInspectorTableActions();
      onSettled();
    }
  }

  function syncDraftAfterDeletedObject(result) {
    if (!dirty) return;
    if (result.kind === "column") {
      const row = elements.inspectorDesignColumns.querySelector(`[data-design-column-id="${CSS.escape(result.object.id)}"]`);
      row?.__typeAnalysis?.dispose();
      row?.__designTypeSelector?.destroy();
      row?.remove();
      inspectorTableColumnSorter.refresh();
    }
    if (result.kind === "key" && result.object.kind === "primary") {
      const ids = new Set(result.object.columnIds);
      for (const row of elements.inspectorDesignColumns.children) {
        if (ids.has(row.dataset.designColumnId)) row.querySelector("[data-design-column-primary]").checked = false;
      }
    }
    markInspectorTableDirty();
  }

  const sortable = {
    itemSelector: ".design-column-row",
    itemLabel: item => item.querySelector("[data-design-column-name]")?.value || "new column",
  };
  const designTableColumnSorter = installSortableList(elements.designColumns, sortable);
  const inspectorTableColumnSorter = installSortableList(elements.inspectorDesignColumns, {
    ...sortable, onReorder: () => markInspectorTableDirty(),
  });

  signal?.addEventListener("abort", () => {
    progress.remove();
    inspectorTableColumnSorter.destroy();
    designTableColumnSorter.destroy();
    clearDesignColumns(elements.inspectorDesignColumns);
    clearDesignColumns(elements.designColumns);
  }, { once: true });
  elements.addInspectorColumnButton.addEventListener("click", () => {
    const row = appendDesignColumn({}, inspectorTableContext());
    markInspectorTableDirty();
    row.querySelector("[data-design-column-name]")?.focus();
  }, { signal });
  elements.inspectorTableForm.addEventListener("input", event => {
    if (event.target === elements.inspectorTableName) {
      elements.inspectorTitle.textContent = event.target.value.trim() || "Untitled table";
    }
    markInspectorTableDirty(event);
  }, { signal });
  elements.inspectorTableForm.addEventListener("change", markInspectorTableDirty, { signal });
  // Only the form returns focus to the canvas. Other callers own their next action.
  elements.inspectorTableForm.addEventListener("submit", event => { event.preventDefault(); void save(onSaved); }, { signal });
  elements.discardInspectorTableButton.addEventListener("click", discardInspectorTableChanges, { signal });

  return {
    get hasDraft() { return dirty; },
    releaseDraft,
    save,
    appendColumn: appendDesignColumn,
    clearColumns: clearDesignColumns,
    columnValues: designColumnValues,
    render: renderInspectorTableEditor,
    updateActions: updateInspectorTableActions,
    syncRevision,
    syncDeletedObject: syncDraftAfterDeletedObject,
  };
}
