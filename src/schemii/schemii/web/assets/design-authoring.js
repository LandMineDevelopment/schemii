import { element, errorPanel, replace } from "#common/dom.js";
import { installSortableList, reorderedValues } from "/assets/common/sortable.js";
import { createIconButton } from "./ui.js";
import {
  alignRelationshipColumnTypes, createDesignRelationship, expressionColumnIds,
  relationshipDraftFromColumns, relationshipDraftFromExisting,
  saveDesignCheck, saveDesignIndex, saveDesignKey, suggestDesignCheckName,
  suggestDesignIndexName, suggestDesignKeyName, toggleDesignIndexColumn,
  updateDesignRelationship,
} from "./design.js";

// Only a confirmed edit crosses the workspace revision boundary. Selection,
// generated names and ordered columns are private to these authoring tools.
export function createDesignAuthoring({
  state, elements, canvas, isDesignWorkspace, selectedDesignTable, openDialog,
  showToast, conflictPanel, flushLayoutBeforeTransition, replaceActiveDesign,
  requestDesignObjectDeletion, updateDesignControls, updateHeader,
}) {
  const local = {
    designRelationshipAutoName: null,
    designRelationshipEditorId: null,
    relationshipAuthoring: false,
    relationshipSource: null,
    relationshipAuthoringEditId: null,
    relationshipAuthoringDefaults: null,
    designRelationshipAnchor: null,
    keyAuthoring: false,
    keySelection: null,
    designKeyEditorId: null,
    designKeyTableId: null,
    designKeyColumnIds: [],
    designKeyAutoName: null,
    designCheckEditorId: null,
    designCheckTableId: null,
    designCheckAutoName: null,
    indexAuthoring: false,
    indexSelection: null,
    designIndexEditorId: null,
    designIndexTableId: null,
    designIndexColumnIds: [],
    designIndexAutoName: null,
  };
  const bindings = new AbortController();
  const listen = (target, type, handler) => target.addEventListener(type, handler, { signal: bindings.signal });

  function designTableById(tableId) {
    return state.design?.content.tables.find(table => table.id === tableId) || null;
  }

  function designKeyById(tableId, keyId) {
    return designTableById(tableId)?.keys.find(key => key.id === keyId) || null;
  }

  function designCheckById(tableId, checkId) {
    return designTableById(tableId)?.checks.find(check => check.id === checkId) || null;
  }

  function designIndexById(tableId, indexId) {
    return designTableById(tableId)?.indexes.find(index => index.id === indexId) || null;
  }

  function designRelationshipById(relationshipId) {
    return state.design?.content.relationships.find(relationship => relationship.id === relationshipId) || null;
  }

  function updateKeyAuthoringPresentation() {
    const selection = local.keySelection;
    const table = designTableById(selection?.tableId);
    const columnNames = new Map((table?.columns || []).map(column => [column.id, column.name]));
    const selectedNames = (selection?.columnIds || []).map(columnId => columnNames.get(columnId)).filter(Boolean);
    elements.relationshipAuthoringStep.textContent = String(Math.max(1, selectedNames.length));
    elements.relationshipAuthoringInstruction.textContent = table
      ? selectedNames.length
        ? `${table.name}: ${selectedNames.join(" → ")}`
        : `Select key columns on ${table.name}`
      : "Select the first key column";
    elements.reviewKeyAuthoring.hidden = !selectedNames.length;
    elements.reviewKeyAuthoring.textContent = `Review key (${selectedNames.length})`;
    canvas.setKeyMode({
      enabled: local.keyAuthoring,
      tableName: table?.name || null,
      columnNames: selectedNames,
    });
  }

  function setKeyAuthoring(enabled, { tableId = null, keyId = null, columnIds = null } = {}) {
    const active = Boolean(enabled && isDesignWorkspace() && state.design && !state.catalogLoading && !state.designSubmitting);
    if (active && local.relationshipAuthoring) setRelationshipAuthoring(false);
    if (active && local.indexAuthoring) setIndexAuthoring(false);
    local.keyAuthoring = active;
    if (active) {
      const table = tableId ? designTableById(tableId) : null;
      const key = table && keyId ? designKeyById(table.id, keyId) : null;
      local.keySelection = {
        tableId: table?.id || null,
        keyId: key?.id || null,
        columnIds: [...(columnIds || key?.columnIds || [])],
      };
    } else {
      local.keySelection = null;
    }
    elements.relationshipAuthoringBanner.hidden = !active;
    if (active) updateKeyAuthoringPresentation();
    else {
      elements.reviewKeyAuthoring.hidden = true;
      canvas.setKeyMode({ enabled: false });
    }
    updateDesignControls();
  }

  function cancelColumnAuthoring() {
    if (local.relationshipAuthoring) setRelationshipAuthoring(false);
    else if (local.keyAuthoring) setKeyAuthoring(false);
    else if (local.indexAuthoring) setIndexAuthoring(false);
  }

  function startKeyAuthoring({ tableId = null, keyId = null } = {}) {
    if (local.keyAuthoring) return;
    if (!state.design?.content.tables.length) {
      showToast("Add a table before creating a key.");
      return;
    }
    if (keyId && !designKeyById(tableId, keyId)) {
      showToast("The selected key is no longer in this design.", { error: true });
      return;
    }
    setKeyAuthoring(true, { tableId, keyId });
  }

  function toggleKeyAuthoring() {
    if (local.keyAuthoring) setKeyAuthoring(false);
    else startKeyAuthoring();
  }

  function handleKeyColumnSelection(table, column) {
    if (!local.keyAuthoring || !table.designId || !column.designId) return;
    const selection = local.keySelection || { tableId: null, keyId: null, columnIds: [] };
    if (selection.tableId && selection.tableId !== table.designId) {
      showToast("All key columns must come from the same table.");
      return;
    }
    const columnIds = [...selection.columnIds];
    const existingIndex = columnIds.indexOf(column.designId);
    if (existingIndex >= 0) columnIds.splice(existingIndex, 1);
    else columnIds.push(column.designId);
    local.keySelection = {
      tableId: selection.tableId || table.designId,
      keyId: selection.keyId,
      columnIds,
    };
    updateKeyAuthoringPresentation();
  }

  function reviewKeyAuthoring() {
    if (!local.keyAuthoring || !local.keySelection?.columnIds.length) return;
    const draft = {
      tableId: local.keySelection.tableId,
      keyId: local.keySelection.keyId,
      columnIds: [...local.keySelection.columnIds],
    };
    setKeyAuthoring(false);
    openDesignKeyEditor(draft);
  }

  function updateIndexAuthoringPresentation() {
    const selection = local.indexSelection;
    const table = designTableById(selection?.tableId);
    const suggestedTable = designTableById(selection?.suggestedTableId);
    const columnNames = new Map((table?.columns || []).map(column => [column.id, column.name]));
    const selectedNames = (selection?.columnIds || []).map(columnId => columnNames.get(columnId)).filter(Boolean);
    elements.relationshipAuthoringStep.textContent = String(Math.max(1, selectedNames.length));
    elements.relationshipAuthoringInstruction.textContent = table
      ? selectedNames.length
        ? `${table.name}: ${selectedNames.join(" → ")}`
        : `Select ordered columns on ${table.name}, or configure an expression index`
      : suggestedTable
        ? `Select the first index column from any table, or configure an expression index on ${suggestedTable.name}`
        : "Select the first index column from any table";
    elements.reviewKeyAuthoring.hidden = !table && !suggestedTable;
    elements.reviewKeyAuthoring.textContent = selectedNames.length
      ? `Configure index (${selectedNames.length})`
      : suggestedTable && !table
        ? `Expression index on ${suggestedTable.name}`
        : "Configure expression index";
    canvas.setIndexMode({
      enabled: local.indexAuthoring,
      tableName: table?.name || null,
      columnNames: selectedNames,
    });
  }

  function setIndexAuthoring(enabled, {
    tableId = null,
    suggestedTableId = null,
    indexId = null,
    columnIds = null,
  } = {}) {
    const active = Boolean(enabled && isDesignWorkspace() && state.design && !state.catalogLoading && !state.designSubmitting);
    if (active && local.relationshipAuthoring) setRelationshipAuthoring(false);
    if (active && local.keyAuthoring) setKeyAuthoring(false);
    local.indexAuthoring = active;
    if (active) {
      const table = designTableById(tableId);
      const index = table && indexId ? designIndexById(table.id, indexId) : null;
      local.indexSelection = {
        tableId: table?.id || null,
        suggestedTableId: index?.id ? null : designTableById(suggestedTableId)?.id || null,
        indexId: index?.id || null,
        columnIds: [...(columnIds || index?.columnIds || [])],
      };
    } else {
      local.indexSelection = null;
    }
    elements.relationshipAuthoringBanner.hidden = !active;
    if (active) updateIndexAuthoringPresentation();
    else {
      elements.reviewKeyAuthoring.hidden = true;
      canvas.setIndexMode({ enabled: false });
    }
    updateDesignControls();
  }

  function startIndexAuthoring({ tableId = null, indexId = null } = {}) {
    if (local.indexAuthoring) return;
    if (!state.design?.content.tables.length) {
      showToast("Add a table before creating an index.");
      return;
    }
    const table = tableId ? designTableById(tableId) : null;
    if (indexId && (!table || !designIndexById(table.id, indexId))) {
      showToast("The selected index is no longer in this design.", { error: true });
      return;
    }
    setIndexAuthoring(true, {
      tableId: indexId ? table.id : null,
      suggestedTableId: indexId ? null : table?.id || selectedDesignTable()?.id || null,
      indexId,
    });
  }

  function toggleIndexAuthoring() {
    if (local.indexAuthoring) setIndexAuthoring(false);
    else startIndexAuthoring();
  }

  function handleIndexColumnSelection(table, column) {
    if (!local.indexAuthoring || !table.designId || !column.designId) return;
    const nextSelection = toggleDesignIndexColumn(
      local.indexSelection,
      table.designId,
      column.designId,
    );
    if (!nextSelection) {
      showToast("Remove the selected columns before choosing a different table.");
      return;
    }
    local.indexSelection = nextSelection;
    updateIndexAuthoringPresentation();
  }

  function reviewIndexAuthoring() {
    if (!local.indexAuthoring || !(local.indexSelection?.tableId || local.indexSelection?.suggestedTableId)) return;
    const draft = {
      tableId: local.indexSelection.tableId || local.indexSelection.suggestedTableId,
      indexId: local.indexSelection.indexId,
      columnIds: [...local.indexSelection.columnIds],
    };
    setIndexAuthoring(false);
    openDesignIndexEditor(draft);
  }

  function reviewColumnAuthoring() {
    if (local.indexAuthoring) reviewIndexAuthoring();
    else reviewKeyAuthoring();
  }

  function updateGeneratedKeyName() {
    const current = elements.designKeyName.value;
    const generated = suggestDesignKeyName(state.design.content, {
      tableId: local.designKeyTableId,
      keyId: local.designKeyEditorId,
      kind: elements.designKeyKind.value,
      columnIds: local.designKeyColumnIds,
    });
    if (!current || current === local.designKeyAutoName) elements.designKeyName.value = generated;
    local.designKeyAutoName = generated;
  }

  function moveDesignKeyColumn(index, offset) {
    const target = index + offset;
    if (target < 0 || target >= local.designKeyColumnIds.length) return;
    reorderDesignKeyColumns(index, target);
  }

  function reorderDesignKeyColumns(fromIndex, toIndex) {
    local.designKeyColumnIds = reorderedValues(local.designKeyColumnIds, fromIndex, toIndex);
    renderDesignKeyColumns();
    updateGeneratedKeyName();
  }

  function renderOrderedDesignColumns(container, table, columnIds, onMove, emptyCopy = null) {
    const columns = new Map((table?.columns || []).map(column => [column.id, column]));
    replace(container);
    if (!columnIds.length && emptyCopy) {
      container.append(element("p", { className: "none-reported", text: emptyCopy }));
      return;
    }
    columnIds.forEach((columnId, index) => {
      const column = columns.get(columnId);
      if (!column) return;
      const sortHandle = createIconButton({
        icon: "drag",
        label: `Reorder ${column.name}`,
        tooltip: `Drag to reorder ${column.name}`,
        className: "compact design-sort-handle",
      });
      sortHandle.dataset.sortHandle = "";
      const up = createIconButton({
        icon: "earlier",
        label: `Move ${column.name} earlier`,
        className: "compact",
      });
      const down = createIconButton({
        icon: "later",
        label: `Move ${column.name} later`,
        className: "compact",
      });
      up.disabled = index === 0;
      down.disabled = index === columnIds.length - 1;
      up.addEventListener("click", () => onMove(index, -1));
      down.addEventListener("click", () => onMove(index, 1));
      container.append(element("div", { className: "design-key-column", dataset: { sortKey: column.id } }, [
        sortHandle,
        element("span", { className: "design-key-column-order", text: String(index + 1).padStart(2, "0") }),
        element("span", { className: "design-key-column-copy" }, [element("strong", { text: column.name }), element("code", { text: column.dataType })]),
        element("span", { className: "design-key-column-actions" }, [up, down]),
      ]));
    });
    if (container === elements.designKeyColumns) designKeyColumnSorter.refresh();
    else if (container === elements.designIndexColumns) designIndexColumnSorter.refresh();
  }

  function renderDesignKeyColumns() {
    renderOrderedDesignColumns(
      elements.designKeyColumns,
      designTableById(local.designKeyTableId),
      local.designKeyColumnIds,
      moveDesignKeyColumn,
    );
  }

  function openDesignKeyEditor({ tableId, keyId = null, columnIds }) {
    if (!isDesignWorkspace() || !state.design || state.catalogLoading) return;
    const table = designTableById(tableId);
    const key = keyId ? designKeyById(tableId, keyId) : null;
    if (!table || (keyId && !key)) {
      showToast("The selected key is no longer in this design.", { error: true });
      return;
    }
    elements.designKeyForm.reset();
    replace(elements.designKeyStatus);
    local.designKeyEditorId = key?.id || null;
    local.designKeyTableId = table.id;
    local.designKeyColumnIds = [...columnIds];
    local.designKeyAutoName = null;
    elements.designKeyTitle.textContent = key ? `Edit ${key.name}` : "Confirm key";
    elements.saveDesignKeyButton.textContent = key ? "Save key" : "Create key";
    elements.designKeyTable.textContent = table.name;
    const primaryOption = elements.designKeyKind.querySelector('option[value="primary"]');
    primaryOption.disabled = table.keys.some(item => item.kind === "primary" && item.id !== key?.id);
    elements.designKeyKind.value = key?.kind || (primaryOption.disabled ? "unique" : "primary");
    elements.designKeyName.value = key?.name || "";
    renderDesignKeyColumns();
    updateGeneratedKeyName();
    openDialog(elements.designKeyDialog);
    elements.designKeyName.focus();
  }

  async function submitDesignKey(event) {
    event.preventDefault();
    if (state.designSubmitting || !isDesignWorkspace() || !state.design) return;
    let result;
    try {
      result = saveDesignKey(state.design.content, {
        tableId: local.designKeyTableId,
        keyId: local.designKeyEditorId,
        name: elements.designKeyName.value,
        kind: elements.designKeyKind.value,
        columnIds: local.designKeyColumnIds,
      });
    } catch (error) {
      replace(elements.designKeyStatus, errorPanel(error));
      return;
    }
    if (!await flushLayoutBeforeTransition()) return;
    state.designSubmitting = true;
    elements.saveDesignKeyButton.disabled = true;
    updateDesignControls();
    replace(elements.designKeyStatus, element("span", { text: "Validating and saving the key…" }));
    try {
      const table = designTableById(local.designKeyTableId);
      const editing = Boolean(local.designKeyEditorId);
      const design = await replaceActiveDesign(result.content, { selectedTableId: table.id });
      if (!design) return;
      elements.designKeyDialog.close();
      canvas.select(table.id, { notify: true });
      showToast(`${editing ? "Updated" : "Created"} ${result.key.name} in design revision ${design.revision}.`);
    } catch (error) {
      replace(elements.designKeyStatus, conflictPanel(error));
    } finally {
      state.designSubmitting = false;
      elements.saveDesignKeyButton.disabled = false;
      updateHeader();
    }
  }

  function editDesignKey(constraint) {
    const table = selectedDesignTable();
    if (!table || !constraint?.designId) return;
    startKeyAuthoring({ tableId: table.id, keyId: constraint.designId });
  }

  function confirmDeleteDesignKey(constraint) {
    if (constraint?.designId) requestDesignObjectDeletion(constraint.designId, { statusTarget: elements.designKeyStatus });
  }

  function renderDesignCheckDependencies() {
    const table = designTableById(local.designCheckTableId);
    replace(elements.designCheckDependencies);
    if (!table) return;
    const columnIds = new Set(expressionColumnIds(elements.designCheckExpression.value, table.columns));
    const dependencies = table.columns.filter(column => columnIds.has(column.id));
    if (!dependencies.length) {
      elements.designCheckDependencies.append(element("span", {
        className: "design-dependency-empty",
        text: "No table columns recognized yet.",
      }));
      return;
    }
    for (const column of dependencies) {
      elements.designCheckDependencies.append(element("span", {
        className: "design-dependency-chip",
        text: `${column.name} · ${column.dataType}`,
      }));
    }
  }

  function updateGeneratedCheckName() {
    if (!state.design || !local.designCheckTableId) return;
    const current = elements.designCheckName.value;
    const generated = suggestDesignCheckName(state.design.content, {
      tableId: local.designCheckTableId,
      checkId: local.designCheckEditorId,
      expression: elements.designCheckExpression.value,
    });
    if (!current || current === local.designCheckAutoName) elements.designCheckName.value = generated;
    local.designCheckAutoName = generated;
  }

  function updateDesignCheckDraft() {
    renderDesignCheckDependencies();
    updateGeneratedCheckName();
  }

  function openDesignCheckEditor({ tableId, checkId = null }) {
    if (!isDesignWorkspace() || !state.design || state.catalogLoading) return;
    const table = designTableById(tableId);
    const check = checkId ? designCheckById(tableId, checkId) : null;
    if (!table || (checkId && !check)) {
      showToast("The selected check is no longer in this design.", { error: true });
      return;
    }
    elements.designCheckForm.reset();
    replace(elements.designCheckStatus);
    local.designCheckEditorId = check?.id || null;
    local.designCheckTableId = table.id;
    local.designCheckAutoName = null;
    elements.designCheckTitle.textContent = check ? `Edit ${check.name}` : "Create check";
    elements.saveDesignCheckButton.textContent = check ? "Save check" : "Create check";
    elements.designCheckTable.textContent = table.name;
    elements.designCheckExpression.value = check?.expression || "";
    elements.designCheckName.value = check?.name || "";
    updateDesignCheckDraft();
    if (check) local.designCheckAutoName = null;
    openDialog(elements.designCheckDialog);
    (check ? elements.designCheckExpression : elements.designCheckName).focus();
  }

  async function submitDesignCheck(event) {
    event.preventDefault();
    if (state.designSubmitting || !isDesignWorkspace() || !state.design) return;
    let result;
    try {
      result = saveDesignCheck(state.design.content, {
        tableId: local.designCheckTableId,
        checkId: local.designCheckEditorId,
        name: elements.designCheckName.value,
        expression: elements.designCheckExpression.value,
      });
    } catch (error) {
      replace(elements.designCheckStatus, errorPanel(error));
      return;
    }
    if (!await flushLayoutBeforeTransition()) return;
    state.designSubmitting = true;
    elements.saveDesignCheckButton.disabled = true;
    updateDesignControls();
    replace(elements.designCheckStatus, element("span", { text: "Validating and saving the check…" }));
    try {
      const table = designTableById(local.designCheckTableId);
      const editing = Boolean(local.designCheckEditorId);
      const design = await replaceActiveDesign(result.content, { selectedTableId: table.id });
      if (!design) return;
      elements.designCheckDialog.close();
      canvas.select(table.id, { notify: true });
      showToast(`${editing ? "Updated" : "Created"} ${result.check.name} in design revision ${design.revision}.`);
    } catch (error) {
      replace(elements.designCheckStatus, conflictPanel(error));
    } finally {
      state.designSubmitting = false;
      elements.saveDesignCheckButton.disabled = false;
      updateHeader();
    }
  }

  function editDesignCheck(constraint) {
    const table = selectedDesignTable();
    if (!table || !constraint?.designId) return;
    openDesignCheckEditor({ tableId: table.id, checkId: constraint.designId });
  }

  function confirmDeleteDesignCheck(constraint) {
    if (constraint?.designId) requestDesignObjectDeletion(constraint.designId, { statusTarget: elements.designCheckStatus });
  }

  function updateGeneratedIndexName() {
    if (!state.design || !local.designIndexTableId) return;
    const current = elements.designIndexName.value;
    const generated = suggestDesignIndexName(state.design.content, {
      tableId: local.designIndexTableId,
      indexId: local.designIndexEditorId,
      columnIds: local.designIndexColumnIds,
      expression: elements.designIndexExpression.value,
    });
    if (!current || current === local.designIndexAutoName) elements.designIndexName.value = generated;
    local.designIndexAutoName = generated;
  }

  function renderDesignIndexDependency(container, label, expression) {
    const table = designTableById(local.designIndexTableId);
    replace(container);
    if (!table || !expression.trim()) {
      container.append(element("span", { text: `${label}: none` }));
      return;
    }
    const columnIds = new Set(expressionColumnIds(expression, table.columns));
    const dependencies = table.columns.filter(column => columnIds.has(column.id));
    container.append(element("strong", { text: `${label}:` }));
    if (!dependencies.length) {
      container.append(element("span", { text: "No table columns recognized" }));
      return;
    }
    for (const column of dependencies) {
      container.append(element("span", { className: "design-dependency-chip", text: column.name }));
    }
  }

  function updateDesignIndexDraft() {
    renderDesignIndexDependency(
      elements.designIndexExpressionDependencies,
      "Expression uses",
      elements.designIndexExpression.value,
    );
    renderDesignIndexDependency(
      elements.designIndexPredicateDependencies,
      "Predicate uses",
      elements.designIndexPredicate.value,
    );
    updateGeneratedIndexName();
  }

  function moveDesignIndexColumn(index, offset) {
    const target = index + offset;
    if (target < 0 || target >= local.designIndexColumnIds.length) return;
    reorderDesignIndexColumns(index, target);
  }

  function reorderDesignIndexColumns(fromIndex, toIndex) {
    local.designIndexColumnIds = reorderedValues(local.designIndexColumnIds, fromIndex, toIndex);
    renderDesignIndexColumns();
    updateGeneratedIndexName();
  }

  function renderDesignIndexColumns() {
    renderOrderedDesignColumns(
      elements.designIndexColumns,
      designTableById(local.designIndexTableId),
      local.designIndexColumnIds,
      moveDesignIndexColumn,
      "No plain columns selected. Enter an expression below to create an expression-only index.",
    );
  }

  function openDesignIndexEditor({ tableId, indexId = null, columnIds = [] }) {
    if (!isDesignWorkspace() || !state.design || state.catalogLoading) return;
    const table = designTableById(tableId);
    const index = indexId ? designIndexById(tableId, indexId) : null;
    if (!table || (indexId && !index)) {
      showToast("The selected index is no longer in this design.", { error: true });
      return;
    }
    elements.designIndexForm.reset();
    replace(elements.designIndexStatus);
    local.designIndexEditorId = index?.id || null;
    local.designIndexTableId = table.id;
    local.designIndexColumnIds = [...columnIds];
    local.designIndexAutoName = null;
    elements.designIndexTitle.textContent = index ? `Edit ${index.name}` : "Create index";
    elements.saveDesignIndexButton.textContent = index ? "Save index" : "Create index";
    elements.designIndexTable.textContent = table.name;
    elements.designIndexName.value = index?.name || "";
    elements.designIndexMethod.value = index?.method || "btree";
    elements.designIndexUnique.checked = index?.unique || false;
    elements.designIndexExpression.value = index?.expression || "";
    elements.designIndexPredicate.value = index?.predicate || "";
    renderDesignIndexColumns();
    updateDesignIndexDraft();
    if (index) local.designIndexAutoName = null;
    openDialog(elements.designIndexDialog);
    (index ? elements.designIndexExpression : elements.designIndexName).focus();
  }

  async function submitDesignIndex(event) {
    event.preventDefault();
    if (state.designSubmitting || !isDesignWorkspace() || !state.design) return;
    let result;
    try {
      result = saveDesignIndex(state.design.content, {
        tableId: local.designIndexTableId,
        indexId: local.designIndexEditorId,
        name: elements.designIndexName.value,
        method: elements.designIndexMethod.value,
        columnIds: local.designIndexColumnIds,
        expression: elements.designIndexExpression.value,
        predicate: elements.designIndexPredicate.value,
        unique: elements.designIndexUnique.checked,
      });
    } catch (error) {
      replace(elements.designIndexStatus, errorPanel(error));
      return;
    }
    if (!await flushLayoutBeforeTransition()) return;
    state.designSubmitting = true;
    elements.saveDesignIndexButton.disabled = true;
    updateDesignControls();
    replace(elements.designIndexStatus, element("span", { text: "Validating and saving the index…" }));
    try {
      const table = designTableById(local.designIndexTableId);
      const editing = Boolean(local.designIndexEditorId);
      const design = await replaceActiveDesign(result.content, { selectedTableId: table.id });
      if (!design) return;
      elements.designIndexDialog.close();
      canvas.select(table.id, { notify: true });
      showToast(`${editing ? "Updated" : "Created"} ${result.index.name} in design revision ${design.revision}.`);
    } catch (error) {
      replace(elements.designIndexStatus, conflictPanel(error));
    } finally {
      state.designSubmitting = false;
      elements.saveDesignIndexButton.disabled = false;
      updateHeader();
    }
  }

  function editDesignIndex(index) {
    const table = selectedDesignTable();
    if (!table || !index?.designId) return;
    startIndexAuthoring({ tableId: table.id, indexId: index.designId });
  }

  function confirmDeleteDesignIndex(index) {
    if (index?.designId) requestDesignObjectDeletion(index.designId, { statusTarget: elements.designIndexStatus });
  }

  function keyLabel(table, key) {
    const columns = new Map(table.columns.map(column => [column.id, column.name]));
    const kind = key.kind === "primary" ? "Primary key" : `Unique · ${key.name}`;
    return `${kind} (${key.columnIds.map(columnId => columns.get(columnId)).join(", ")})`;
  }

  function replaceSelectOptions(select, values, selectedValue = null) {
    replace(select);
    for (const value of values) {
      const option = element("option", { text: value.label, attrs: { value: value.value } });
      if (value.value === selectedValue) option.selected = true;
      select.append(option);
    }
  }

  function relationshipNameForTables(source, target) {
    if (!source || !target) return "";
    const stem = `${source.name}_${target.name}_fkey`;
    let value = "";
    for (const character of stem) {
      if (new TextEncoder().encode(value + character).length > 63) break;
      value += character;
    }
    return value;
  }

  function generatedRelationshipName() {
    return relationshipNameForTables(
      designTableById(elements.designRelationshipSource.value),
      designTableById(elements.designRelationshipTarget.value),
    );
  }

  function updateGeneratedRelationshipName() {
    const current = elements.designRelationshipName.value;
    const generated = generatedRelationshipName();
    if (!current || current === local.designRelationshipAutoName) elements.designRelationshipName.value = generated;
    local.designRelationshipAutoName = generated;
  }

  function targetKey() {
    const target = designTableById(elements.designRelationshipTarget.value);
    return target?.keys.find(key => key.id === elements.designRelationshipKey.value) || null;
  }

  function renderRelationshipMappings(preferredSourceColumnIds = null) {
    const source = designTableById(elements.designRelationshipSource.value);
    const target = designTableById(elements.designRelationshipTarget.value);
    const key = targetKey();
    const previous = preferredSourceColumnIds || [...elements.designRelationshipMappings.querySelectorAll("[data-relationship-source-column]")]
      .map(select => select.value);
    replace(elements.designRelationshipMappings);
    if (!source || !target || !key) return;
    const targetColumns = new Map(target.columns.map(column => [column.id, column]));
    const used = new Set();
    key.columnIds.forEach((targetColumnId, index) => {
      const targetColumn = targetColumns.get(targetColumnId);
      const preferred = previous[index]
        || source.columns.find(column => column.name === targetColumn.name && !used.has(column.id))?.id
        || source.columns.find(column => !used.has(column.id))?.id
        || source.columns[0]?.id;
      if (preferred) used.add(preferred);
      const select = element("select", {
        attrs: { required: "", "aria-label": `Source column for ${targetColumn.name}` },
        dataset: { relationshipSourceColumn: "" },
      });
      replaceSelectOptions(select, source.columns.map(column => ({ value: column.id, label: `${column.name} · ${column.dataType}` })), preferred);
      const anchored = local.designRelationshipAnchor?.targetColumnId === targetColumnId;
      select.disabled = anchored;
      const targetValue = element("span", { className: "relationship-mapping-target" }, [
        element("small", { text: anchored ? "Selected target" : "Target" }),
        element("code", { text: `${targetColumn.name} · ${targetColumn.dataType}`, title: `${targetColumn.name} · ${targetColumn.dataType}` }),
      ]);
      elements.designRelationshipMappings.append(element("div", { className: "relationship-mapping-row" }, [
        select,
        element("span", { text: "→", attrs: { "aria-hidden": "true" } }),
        targetValue,
      ]));
    });
    renderRelationshipTypeAlignment();
  }

  function currentRelationshipMapping() {
    const key = targetKey();
    if (!key) return null;
    return {
      sourceTableId: elements.designRelationshipSource.value,
      sourceColumnIds: [...elements.designRelationshipMappings.querySelectorAll("[data-relationship-source-column]")].map(select => select.value),
      targetTableId: elements.designRelationshipTarget.value,
      targetColumnIds: [...key.columnIds],
    };
  }

  function renderRelationshipTypeAlignment() {
    const mapping = currentRelationshipMapping();
    replace(elements.designRelationshipTypeAlignment);
    elements.designRelationshipTypeAlignment.hidden = true;
    if (!mapping) return;
    let changes;
    try {
      ({ changes } = alignRelationshipColumnTypes(state.design.content, mapping));
    } catch {
      return;
    }
    if (!changes.length) return;
    elements.designRelationshipTypeAlignment.hidden = false;
    elements.designRelationshipTypeAlignment.append(
      element("strong", { text: "Automatic type match" }),
      element("span", {
        text: `${changes.length} foreign-key column type${changes.length === 1 ? "" : "s"} will change to match the referenced key.`,
      }),
      element("ul", {}, changes.map(change => element("li", {}, [
        element("code", { text: `${change.sourceTableName}.${change.sourceColumnName}` }),
        `: ${change.from} → ${change.to}`,
      ]))),
    );
  }

  function updateRelationshipTargetKeys(draft) {
    const target = designTableById(elements.designRelationshipTarget.value);
    const eligibleKeyIds = new Set(draft.eligibleTargetKeyIds);
    const keys = target?.keys.filter(key => eligibleKeyIds.has(key.id)) || [];
    replaceSelectOptions(elements.designRelationshipKey, keys.map(key => ({ value: key.id, label: keyLabel(target, key) })), draft.targetKeyId);
    renderRelationshipMappings(draft.sourceColumnIds);
    updateGeneratedRelationshipName();
  }

  function openDesignRelationshipEditor(draft, { relationshipId = null, defaults = null } = {}) {
    if (!isDesignWorkspace() || !state.design || state.catalogLoading) return;
    const existing = relationshipId ? designRelationshipById(relationshipId) : null;
    if (relationshipId && !existing) {
      showToast("The selected relationship is no longer in this design.", { error: true });
      return;
    }
    const source = designTableById(draft.sourceTableId);
    const target = designTableById(draft.targetTableId);
    if (!source || !target) {
      showToast("The selected relationship references a table that is no longer in this design.", { error: true });
      return;
    }
    elements.designRelationshipForm.reset();
    replace(elements.designRelationshipStatus);
    local.designRelationshipEditorId = existing?.id || null;
    local.designRelationshipAnchor = draft;
    elements.designRelationshipTitle.textContent = existing ? `Edit ${existing.name}` : "Confirm relationship";
    elements.designRelationshipCopy.textContent = existing
      ? "Adjust the mapping and referential actions, or reselect both endpoints directly on the canvas."
      : "Review the columns selected on the canvas, then name the constraint and choose its referential actions.";
    elements.saveDesignRelationshipButton.textContent = existing ? "Save relationship" : "Create relationship";
    elements.reselectDesignRelationship.hidden = !existing;
    replaceSelectOptions(elements.designRelationshipSource, [{ value: source.id, label: source.name }], source.id);
    replaceSelectOptions(elements.designRelationshipTarget, [{ value: target.id, label: target.name }], target.id);
    elements.designRelationshipSource.disabled = true;
    elements.designRelationshipTarget.disabled = true;
    const initialName = defaults?.name ?? existing?.name ?? "";
    const existingGeneratedName = existing
      ? relationshipNameForTables(designTableById(existing.sourceTableId), designTableById(existing.targetTableId))
      : null;
    const tracksGeneratedName = defaults?.tracksGeneratedName
      ?? Boolean(existing && existing.name === existingGeneratedName);
    elements.designRelationshipName.value = initialName;
    local.designRelationshipAutoName = tracksGeneratedName ? initialName : null;
    updateRelationshipTargetKeys(draft);
    elements.designRelationshipOnUpdate.value = defaults?.onUpdate ?? existing?.onUpdate ?? "NO ACTION";
    elements.designRelationshipOnDelete.value = defaults?.onDelete ?? existing?.onDelete ?? "NO ACTION";
    elements.designRelationshipDeferrable.checked = defaults?.deferrable ?? existing?.deferrable ?? false;
    elements.designRelationshipDeferred.checked = defaults?.initiallyDeferred ?? existing?.initiallyDeferred ?? false;
    elements.designRelationshipDeferred.disabled = !elements.designRelationshipDeferrable.checked;
    openDialog(elements.designRelationshipDialog);
    elements.designRelationshipName.focus();
  }

  function editDesignRelationship(relationship) {
    if (!relationship?.designId || state.designSubmitting) return;
    let draft;
    try {
      draft = relationshipDraftFromExisting(state.design.content, relationship.designId);
    } catch (error) {
      showToast(error.message, { error: true });
      return;
    }
    openDesignRelationshipEditor(draft, { relationshipId: relationship.designId });
  }

  function setRelationshipAuthoring(enabled, { relationshipId = null, defaults = null } = {}) {
    const active = Boolean(enabled && isDesignWorkspace() && state.design && !state.catalogLoading && !state.designSubmitting);
    if (active && local.keyAuthoring) setKeyAuthoring(false);
    if (active && local.indexAuthoring) setIndexAuthoring(false);
    local.relationshipAuthoring = active;
    local.relationshipSource = null;
    local.relationshipAuthoringEditId = active ? relationshipId : null;
    local.relationshipAuthoringDefaults = active ? defaults : null;
    elements.relationshipAuthoringBanner.hidden = !active;
    elements.relationshipAuthoringStep.textContent = "1";
    elements.relationshipAuthoringInstruction.textContent = relationshipId
      ? "Select the new foreign key column"
      : "Select the foreign key column";
    elements.reviewKeyAuthoring.hidden = true;
    canvas.setRelationshipMode({ enabled: active });
    updateDesignControls();
  }

  function startRelationshipAuthoring({ relationshipId = null, defaults = null } = {}) {
    if (local.relationshipAuthoring) return false;
    if (relationshipId && !designRelationshipById(relationshipId)) {
      showToast("The selected relationship is no longer in this design.", { error: true });
      return false;
    }
    const hasTargetKey = state.design?.content.tables.some(table => table.keys.some(key => key.kind === "primary" || key.kind === "unique"));
    if (!hasTargetKey) {
      showToast("Add a primary or unique key to a target table first.");
      return false;
    }
    setRelationshipAuthoring(true, { relationshipId, defaults });
    return true;
  }

  function toggleRelationshipAuthoring() {
    if (local.relationshipAuthoring) setRelationshipAuthoring(false);
    else startRelationshipAuthoring();
  }

  function handleRelationshipColumnSelection(table, column) {
    if (!local.relationshipAuthoring || !table.designId || !column.designId) return;
    if (!local.relationshipSource) {
      local.relationshipSource = {
        tableId: table.designId,
        columnId: column.designId,
        tableName: table.name,
        columnName: column.name,
      };
      elements.relationshipAuthoringStep.textContent = "2";
      elements.relationshipAuthoringInstruction.textContent = `Now select the referenced key column for ${table.name}.${column.name}`;
      canvas.setRelationshipMode({ enabled: true, source: { tableName: table.name, columnName: column.name } });
      return;
    }
    let draft;
    try {
      draft = relationshipDraftFromColumns(state.design.content, {
        sourceTableId: local.relationshipSource.tableId,
        sourceColumnId: local.relationshipSource.columnId,
        targetTableId: table.designId,
        targetColumnId: column.designId,
      });
    } catch (error) {
      showToast(error.message, { error: true });
      return;
    }
    const relationshipId = local.relationshipAuthoringEditId;
    const defaults = local.relationshipAuthoringDefaults;
    setRelationshipAuthoring(false);
    openDesignRelationshipEditor(draft, { relationshipId, defaults });
  }

  function remapRelationshipForSelectedKey() {
    const anchor = local.designRelationshipAnchor;
    if (!anchor) return;
    try {
      let draft;
      if (anchor.targetColumnId) {
        draft = relationshipDraftFromColumns(state.design.content, {
          ...anchor,
          targetKeyId: elements.designRelationshipKey.value,
        });
      } else {
        const source = designTableById(anchor.sourceTableId);
        const target = designTableById(anchor.targetTableId);
        const key = target?.keys.find(item => item.id === elements.designRelationshipKey.value && ["primary", "unique"].includes(item.kind));
        if (!source || !target || !key) throw new Error("The selected target key is no longer in this design.");
        if (source.columns.length < key.columnIds.length) {
          throw new Error(`The source table needs at least ${key.columnIds.length} columns to reference this composite key.`);
        }
        draft = {
          ...anchor,
          targetKeyId: key.id,
          targetColumnIds: [...key.columnIds],
        };
      }
      local.designRelationshipAnchor = draft;
      renderRelationshipMappings(draft.sourceColumnIds);
      local.designRelationshipAnchor.sourceColumnIds = [...elements.designRelationshipMappings.querySelectorAll("[data-relationship-source-column]")]
        .map(select => select.value);
    } catch (error) {
      elements.designRelationshipKey.value = anchor.targetKeyId;
      replace(elements.designRelationshipStatus, errorPanel(error));
    }
  }

  function reselectDesignRelationship() {
    const relationshipId = local.designRelationshipEditorId;
    if (!relationshipId || !designRelationshipById(relationshipId)) {
      showToast("The selected relationship is no longer in this design.", { error: true });
      return;
    }
    const defaults = {
      name: elements.designRelationshipName.value,
      onUpdate: elements.designRelationshipOnUpdate.value,
      onDelete: elements.designRelationshipOnDelete.value,
      deferrable: elements.designRelationshipDeferrable.checked,
      initiallyDeferred: elements.designRelationshipDeferred.checked,
      tracksGeneratedName: Boolean(
        local.designRelationshipAutoName
        && elements.designRelationshipName.value === local.designRelationshipAutoName
      ),
    };
    elements.designRelationshipDialog.close();
    startRelationshipAuthoring({ relationshipId, defaults });
  }

  function designRelationshipValues() {
    return {
      name: elements.designRelationshipName.value,
      sourceTableId: elements.designRelationshipSource.value,
      sourceColumnIds: [...elements.designRelationshipMappings.querySelectorAll("[data-relationship-source-column]")].map(select => select.value),
      targetTableId: elements.designRelationshipTarget.value,
      targetKeyId: elements.designRelationshipKey.value,
      onUpdate: elements.designRelationshipOnUpdate.value,
      onDelete: elements.designRelationshipOnDelete.value,
      deferrable: elements.designRelationshipDeferrable.checked,
      initiallyDeferred: elements.designRelationshipDeferred.checked,
    };
  }

  async function submitDesignRelationship(event) {
    event.preventDefault();
    if (state.designSubmitting || !isDesignWorkspace() || !state.design) return;
    let relationship;
    let aligned;
    const relationshipId = local.designRelationshipEditorId;
    const editing = Boolean(relationshipId);
    try {
      relationship = editing
        ? updateDesignRelationship(state.design.content, relationshipId, designRelationshipValues())
        : createDesignRelationship(state.design.content, designRelationshipValues());
      aligned = alignRelationshipColumnTypes(state.design.content, relationship);
    } catch (error) {
      replace(elements.designRelationshipStatus, errorPanel(error));
      return;
    }
    if (!await flushLayoutBeforeTransition()) return;
    const content = aligned.content;
    if (editing) {
      content.relationships = content.relationships.map(item => item.id === relationshipId ? relationship : item);
    } else {
      content.relationships.push(relationship);
    }
    state.designSubmitting = true;
    elements.saveDesignRelationshipButton.disabled = true;
    updateDesignControls();
    replace(elements.designRelationshipStatus, element("span", { text: "Validating and saving the relationship…" }));
    try {
      const design = await replaceActiveDesign(content);
      if (!design) return;
      elements.designRelationshipDialog.close();
      const typeCopy = aligned.changes.length
        ? ` Matched ${aligned.changes.length} foreign-key column type${aligned.changes.length === 1 ? "" : "s"}.`
        : "";
      showToast(`${editing ? "Updated" : "Created"} ${relationship.name} in design revision ${design.revision}.${typeCopy}`);
    } catch (error) {
      replace(elements.designRelationshipStatus, conflictPanel(error));
    } finally {
      state.designSubmitting = false;
      elements.saveDesignRelationshipButton.disabled = false;
      updateHeader();
    }
  }

  function confirmDeleteDesignRelationship(relationship) {
    if (relationship?.designId) requestDesignObjectDeletion(relationship.designId, { statusTarget: elements.designRelationshipStatus });
  }

  const designKeyColumnSorter = installSortableList(elements.designKeyColumns, {
    itemSelector: ".design-key-column",
    itemLabel: item => item.querySelector("strong")?.textContent || "key column",
    onReorder: reorderDesignKeyColumns,
  });
  const designIndexColumnSorter = installSortableList(elements.designIndexColumns, {
    itemSelector: ".design-key-column",
    itemLabel: item => item.querySelector("strong")?.textContent || "index column",
    onReorder: reorderDesignIndexColumns,
  });

  listen(elements.createRelationshipButton, "click", toggleRelationshipAuthoring);
  listen(elements.createKeyButton, "click", toggleKeyAuthoring);
  listen(elements.createIndexButton, "click", toggleIndexAuthoring);
  listen(elements.cancelRelationshipAuthoring, "click", cancelColumnAuthoring);
  listen(elements.reviewKeyAuthoring, "click", reviewColumnAuthoring);
  listen(elements.designKeyForm, "submit", submitDesignKey);
  listen(elements.designKeyKind, "change", updateGeneratedKeyName);
  listen(elements.designKeyDialog, "close", () => {
    local.designKeyEditorId = null;
    local.designKeyTableId = null;
    local.designKeyColumnIds = [];
    local.designKeyAutoName = null;
  });
  listen(elements.designCheckForm, "submit", submitDesignCheck);
  listen(elements.designCheckExpression, "input", updateDesignCheckDraft);
  listen(elements.designCheckDialog, "close", () => {
    local.designCheckEditorId = null;
    local.designCheckTableId = null;
    local.designCheckAutoName = null;
  });
  listen(elements.designIndexForm, "submit", submitDesignIndex);
  listen(elements.designIndexExpression, "input", updateDesignIndexDraft);
  listen(elements.designIndexPredicate, "input", updateDesignIndexDraft);
  listen(elements.designIndexDialog, "close", () => {
    local.designIndexEditorId = null;
    local.designIndexTableId = null;
    local.designIndexColumnIds = [];
    local.designIndexAutoName = null;
  });
  listen(elements.designRelationshipForm, "submit", submitDesignRelationship);
  listen(elements.reselectDesignRelationship, "click", reselectDesignRelationship);
  listen(elements.designRelationshipKey, "change", remapRelationshipForSelectedKey);
  listen(elements.designRelationshipMappings, "change", renderRelationshipTypeAlignment);
  listen(elements.designRelationshipDialog, "close", () => {
    local.designRelationshipAnchor = null;
    local.designRelationshipAutoName = null;
    local.designRelationshipEditorId = null;
  });
  listen(elements.designRelationshipDeferrable, "change", () => {
    elements.designRelationshipDeferred.disabled = !elements.designRelationshipDeferrable.checked;
    if (elements.designRelationshipDeferred.disabled) elements.designRelationshipDeferred.checked = false;
  });

  function editConstraint(node) {
    if (node.kind === "key") {
      const key = designKeyById(node.tableId, node.objectId);
      if (key) openDesignKeyEditor({ tableId: node.tableId, keyId: node.objectId, columnIds: key.columnIds });
    }
    if (node.kind === "check") openDesignCheckEditor({ tableId: node.tableId, checkId: node.objectId });
    if (node.kind === "index") openDesignIndexEditor({ tableId: node.tableId, indexId: node.objectId });
    if (node.kind === "relationship") {
      const relationship = designRelationshipById(node.objectId);
      if (relationship) openDesignRelationshipEditor(relationshipDraftFromExisting(state.design.content, relationship), { relationshipId: relationship.id });
    }
  }

  return {
    get active() { return local.relationshipAuthoring || local.keyAuthoring || local.indexAuthoring; },
    get relationshipAuthoring() { return local.relationshipAuthoring; },
    get keyAuthoring() { return local.keyAuthoring; },
    get indexAuthoring() { return local.indexAuthoring; },
    cancelColumnAuthoring, editConstraint, openDesignCheckEditor,
    startKeyAuthoring, editDesignKey, confirmDeleteDesignKey,
    startIndexAuthoring, editDesignIndex, confirmDeleteDesignIndex,
    startRelationshipAuthoring, editDesignRelationship, confirmDeleteDesignRelationship,
    editDesignCheck, confirmDeleteDesignCheck,
    handleKeyColumnSelection, handleIndexColumnSelection, handleRelationshipColumnSelection,
    destroy() {
      bindings.abort();
      designKeyColumnSorter.destroy();
      designIndexColumnSorter.destroy();
      cancelColumnAuthoring();
    },
  };
}
