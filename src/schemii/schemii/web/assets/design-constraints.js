import {
  expressionColumnIds, id, nameWithSuffix, optionalExpression,
  relationshipWithoutTargetKey, validatedName, validateExpression,
} from "./design.js";

function constraintName(existing, value, kind) {
  return existing && existing.name === value ? existing.name : validatedName(value, `${kind} name`);
}

export function suggestDesignKeyName(content, { tableId, kind, columnIds, keyId = null }) {
  const table = content.tables.find(item => item.id === tableId);
  if (!table) return "";
  const columns = new Map(table.columns.map(column => [column.id, column.name]));
  const base = kind === "primary"
    ? nameWithSuffix(table.name, "_pkey")
    : nameWithSuffix(`${table.name}_${columnIds.map(columnId => columns.get(columnId)).filter(Boolean).join("_")}`, "_key");
  const used = new Set([
    ...table.keys.filter(key => key.id !== keyId).map(key => key.name),
    ...table.checks.map(check => check.name),
  ]);
  if (!used.has(base)) return base;
  for (let index = 2; index < 10_000; index += 1) {
    const candidate = nameWithSuffix(base, `_${index}`);
    if (!used.has(candidate)) return candidate;
  }
  return base;
}

export function saveDesignKey(content, values, randomUUID = () => crypto.randomUUID()) {
  const table = content.tables.find(item => item.id === values.tableId);
  if (!table) throw new Error("The selected table is no longer in this design.");
  const existing = values.keyId ? table.keys.find(key => key.id === values.keyId) : null;
  if (values.keyId && !existing) throw new Error("The selected key is no longer in this design.");
  if (!["primary", "unique"].includes(values.kind)) throw new Error("Choose a primary or unique key.");
  const name = constraintName(existing, values.name, "key");
  const columnIds = Array.isArray(values.columnIds) ? [...values.columnIds] : [];
  const ownedColumnIds = new Set(table.columns.map(column => column.id));
  if (!columnIds.length || columnIds.some(columnId => !ownedColumnIds.has(columnId))) {
    throw new Error("Select at least one column from this table.");
  }
  if (new Set(columnIds).size !== columnIds.length) throw new Error("Each column can appear only once in a key.");
  const duplicateName = [...table.keys, ...table.checks].some(item => item.id !== values.keyId && item.name === name);
  if (duplicateName) throw new Error("A constraint with this name already exists on the table.");
  if (values.kind === "primary" && table.keys.some(key => key.id !== values.keyId && key.kind === "primary")) {
    throw new Error("This table already has a primary key.");
  }
  const duplicateShape = table.keys.some(key => (
    key.id !== values.keyId
    && key.kind === values.kind
    && key.columnIds.join("\u0000") === columnIds.join("\u0000")
  ));
  if (duplicateShape) throw new Error(`This table already has the same ${values.kind} key.`);

  const key = {
    id: existing?.id || id("key", randomUUID),
    name,
    kind: values.kind,
    columnIds,
  };
  const revised = structuredClone(content);
  const revisedTable = revised.tables.find(item => item.id === table.id);
  if (existing) revisedTable.keys = revisedTable.keys.map(item => item.id === existing.id ? key : item);
  else revisedTable.keys.push(key);
  if (key.kind === "primary") {
    const primaryIds = new Set(key.columnIds);
    for (const column of revisedTable.columns) {
      if (primaryIds.has(column.id)) column.nullable = false;
    }
  }
  const invalidRelationship = relationshipWithoutTargetKey(revised, table.id, revisedTable.keys);
  if (invalidRelationship) {
    throw new Error(`Relationship “${invalidRelationship.name}” targets this key. Delete the relationship before changing the key columns.`);
  }
  return { content: revised, key };
}

export function deleteDesignKey(content, tableId, keyId) {
  const table = content.tables.find(item => item.id === tableId);
  const key = table?.keys.find(item => item.id === keyId);
  if (!table || !key) throw new Error("The selected key is no longer in this design.");
  const revised = structuredClone(content);
  const revisedTable = revised.tables.find(item => item.id === table.id);
  revisedTable.keys = revisedTable.keys.filter(item => item.id !== key.id);
  const invalidRelationship = relationshipWithoutTargetKey(revised, table.id, revisedTable.keys);
  if (invalidRelationship) {
    throw new Error(`Relationship “${invalidRelationship.name}” targets this key. Delete the relationship before deleting it.`);
  }
  return { content: revised, key };
}

export function suggestDesignCheckName(content, { tableId, expression = "", checkId = null }) {
  const table = content.tables.find(item => item.id === tableId);
  if (!table) return "";
  const columnIds = expressionColumnIds(expression, table.columns);
  const columnNames = new Map(table.columns.map(column => [column.id, column.name]));
  const stem = columnIds.length
    ? `${table.name}_${columnIds.map(columnId => columnNames.get(columnId)).join("_")}`
    : table.name;
  const base = nameWithSuffix(stem, "_check");
  const used = new Set([
    ...table.keys.map(key => key.name),
    ...table.checks.filter(check => check.id !== checkId).map(check => check.name),
  ]);
  if (!used.has(base)) return base;
  for (let index = 2; index < 10_000; index += 1) {
    const candidate = nameWithSuffix(stem, `_check_${index}`);
    if (!used.has(candidate)) return candidate;
  }
  return base;
}

export function saveDesignCheck(content, values, randomUUID = () => crypto.randomUUID()) {
  const table = content.tables.find(item => item.id === values.tableId);
  if (!table) throw new Error("The selected table is no longer in this design.");
  const existing = values.checkId ? table.checks.find(check => check.id === values.checkId) : null;
  if (values.checkId && !existing) throw new Error("The selected check is no longer in this design.");
  const name = constraintName(existing, values.name, "check");
  const expression = String(values.expression || "").trim();
  if (!expression) throw new Error("Enter the condition this check must enforce.");
  if (/^CHECK\s*\(/i.test(expression)) throw new Error("Enter only the condition; Schemii adds CHECK (…) during export.");
  validateExpression(expression, `check “${name}”`);
  const duplicateName = [...table.keys, ...table.checks].some(item => item.id !== values.checkId && item.name === name);
  if (duplicateName) throw new Error("A constraint with this name already exists on the table.");
  const check = {
    id: existing?.id || id("check", randomUUID),
    name,
    expression,
    columnIds: expressionColumnIds(expression, table.columns),
  };
  const revised = structuredClone(content);
  const revisedTable = revised.tables.find(item => item.id === table.id);
  if (existing) revisedTable.checks = revisedTable.checks.map(item => item.id === existing.id ? check : item);
  else revisedTable.checks.push(check);
  return { content: revised, check };
}

export function deleteDesignCheck(content, tableId, checkId) {
  const table = content.tables.find(item => item.id === tableId);
  const check = table?.checks.find(item => item.id === checkId);
  if (!table || !check) throw new Error("The selected check is no longer in this design.");
  const revised = structuredClone(content);
  const revisedTable = revised.tables.find(item => item.id === table.id);
  revisedTable.checks = revisedTable.checks.filter(item => item.id !== check.id);
  return { content: revised, check };
}

export function suggestDesignIndexName(content, {
  tableId,
  columnIds = [],
  expression = "",
  indexId = null,
}) {
  const table = content.tables.find(item => item.id === tableId);
  if (!table) return "";
  const names = new Map(table.columns.map(column => [column.id, column.name]));
  const expressionIds = expressionColumnIds(expression, table.columns);
  const parts = [...columnIds, ...expressionIds]
    .filter((columnId, index, values) => values.indexOf(columnId) === index)
    .map(columnId => names.get(columnId))
    .filter(Boolean);
  const stem = parts.length ? `${table.name}_${parts.join("_")}` : table.name;
  const base = nameWithSuffix(stem, "_idx");
  const used = new Set(table.indexes.filter(index => index.id !== indexId).map(index => index.name));
  if (!used.has(base)) return base;
  for (let index = 2; index < 10_000; index += 1) {
    const candidate = nameWithSuffix(stem, `_idx_${index}`);
    if (!used.has(candidate)) return candidate;
  }
  return base;
}

// Textareas normalize line endings. Keep the original SQL and the server's
// ordered dependencies until the user actually changes that field.
export function indexExpressionDraft(value, columns, original, dependencies) {
  if (original != null && (value === original || value === original.replace(/\r\n?/g, "\n"))) {
    return { text: original, columnIds: [...(dependencies ?? expressionColumnIds(original, columns))] };
  }
  const text = optionalExpression(value);
  return { text, columnIds: expressionColumnIds(text || "", columns) };
}

export function saveDesignIndex(content, values, randomUUID = () => crypto.randomUUID()) {
  const table = content.tables.find(item => item.id === values.tableId);
  if (!table) throw new Error("The selected table is no longer in this design.");
  const existing = values.indexId ? table.indexes.find(index => index.id === values.indexId) : null;
  if (values.indexId && !existing) throw new Error("The selected index is no longer in this design.");
  const name = constraintName(existing, values.name, "index");
  const method = existing && existing.method === values.method
    ? existing.method : validatedName(values.method || "btree", "index method");
  const columnIds = [...(values.columnIds ?? existing?.columnIds ?? [])];
  const includeColumnIds = Array.isArray(values.includeColumnIds)
    ? [...values.includeColumnIds]
    : [...(existing?.includeColumnIds || [])];
  const ownedColumnIds = new Set(table.columns.map(column => column.id));
  if (columnIds.some(columnId => !ownedColumnIds.has(columnId))) {
    throw new Error("Index columns must come from their own table.");
  }
  if (new Set(columnIds).size !== columnIds.length) throw new Error("Each column can appear only once in an index.");
  if (includeColumnIds.some(columnId => !ownedColumnIds.has(columnId))
    || new Set(includeColumnIds).size !== includeColumnIds.length
    || includeColumnIds.some(columnId => columnIds.includes(columnId))) {
    throw new Error("Included index columns must be unique columns from this table and cannot be key columns.");
  }
  const { text: expression, columnIds: expressionSourceColumnIds } = indexExpressionDraft(
    values.expression, table.columns, existing?.expression, existing?.expressionSourceColumnIds,
  );
  const { text: predicate, columnIds: predicateColumnIds } = indexExpressionDraft(
    values.predicate, table.columns, existing?.predicate, existing?.predicateColumnIds,
  );
  if (!columnIds.length && !expression) throw new Error("Select a column or enter an index expression.");
  if (expression && expression !== existing?.expression) validateExpression(expression, `expression for index “${name}”`);
  if (predicate && predicate !== existing?.predicate) validateExpression(predicate, `predicate for index “${name}”`);
  if (table.indexes.some(index => index.id !== values.indexId && index.name === name)) {
    throw new Error("An index with this name already exists on the table.");
  }
  const sameDefinition = index => (
    index.method === method
    && index.unique === Boolean(values.unique)
    && index.columnIds.join("\u0000") === columnIds.join("\u0000")
    && (index.includeColumnIds || []).join("\u0000") === includeColumnIds.join("\u0000")
    && (index.expression || "") === (expression || "")
    && (index.predicate || "") === (predicate || "")
  );
  if ((!existing || !sameDefinition(existing)) && table.indexes.some(sameDefinition)) {
    throw new Error("This table already has the same index definition.");
  }
  const index = {
    id: existing?.id || id("index", randomUUID),
    name,
    method,
    columnIds,
    includeColumnIds,
    expression,
    expressionSourceColumnIds,
    predicate,
    predicateColumnIds,
    unique: Boolean(values.unique),
  };
  const revised = structuredClone(content);
  const revisedTable = revised.tables.find(item => item.id === table.id);
  if (existing) revisedTable.indexes = revisedTable.indexes.map(item => item.id === existing.id ? index : item);
  else revisedTable.indexes.push(index);
  return { content: revised, index };
}

export function toggleDesignIndexColumn(selection, tableId, columnId) {
  if (!tableId || !columnId) throw new TypeError("An index table and column are required.");
  const current = selection || { tableId: null, indexId: null, columnIds: [] };
  const columnIds = [...(current.columnIds || [])];
  const tableLocked = Boolean(current.indexId || columnIds.length);
  if (tableLocked && current.tableId !== tableId) return null;

  const existingIndex = columnIds.indexOf(columnId);
  if (existingIndex >= 0) columnIds.splice(existingIndex, 1);
  else columnIds.push(columnId);
  return {
    ...current,
    tableId: columnIds.length || current.indexId ? (current.tableId || tableId) : null,
    columnIds,
  };
}

export function deleteDesignIndex(content, tableId, indexId) {
  const table = content.tables.find(item => item.id === tableId);
  const index = table?.indexes.find(item => item.id === indexId);
  if (!table || !index) throw new Error("The selected index is no longer in this design.");
  const revised = structuredClone(content);
  const revisedTable = revised.tables.find(item => item.id === table.id);
  revisedTable.indexes = revisedTable.indexes.filter(item => item.id !== index.id);
  return { content: revised, index };
}

function designRelationshipFromValues(content, values, existing, randomUUID) {
  const relationshipId = existing?.id;
  const relationshipName = constraintName(existing, values.name, "relationship");
  const source = content.tables.find(table => table.id === values.sourceTableId);
  const target = content.tables.find(table => table.id === values.targetTableId);
  if (!source || !target) throw new Error("Choose source and target tables from this design.");
  if (content.relationships.some(item => item.id !== relationshipId
    && item.sourceTableId === source.id
    && item.name === relationshipName)) {
    throw new Error("A relationship with this name already exists on the source table.");
  }
  const targetKey = target.keys.find(key => key.id === values.targetKeyId && ["primary", "unique"].includes(key.kind));
  if (!targetKey) throw new Error("Choose a primary or unique key on the target table.");
  const sourceColumnIds = [...values.sourceColumnIds];
  const sourceIds = new Set(source.columns.map(column => column.id));
  if (sourceColumnIds.length !== targetKey.columnIds.length || sourceColumnIds.some(columnId => !sourceIds.has(columnId))) {
    throw new Error("Map one source column to every target key column.");
  }
  if (new Set(sourceColumnIds).size !== sourceColumnIds.length) throw new Error("Each source column can appear only once in a relationship.");
  if (values.initiallyDeferred && !values.deferrable) throw new Error("Initially deferred relationships must be deferrable.");
  return {
    id: relationshipId || id("relationship", randomUUID),
    name: relationshipName,
    sourceTableId: source.id,
    sourceColumnIds,
    targetTableId: target.id,
    targetColumnIds: [...targetKey.columnIds],
    onUpdate: values.onUpdate,
    onDelete: values.onDelete,
    deferrable: Boolean(values.deferrable),
    initiallyDeferred: Boolean(values.initiallyDeferred),
  };
}

export function createDesignRelationship(content, values, randomUUID = () => crypto.randomUUID()) {
  return designRelationshipFromValues(content, values, null, randomUUID);
}

export function updateDesignRelationship(content, relationshipId, values, randomUUID = () => crypto.randomUUID()) {
  const existing = content.relationships.find(item => item.id === relationshipId);
  if (!existing) throw new Error("The selected relationship is no longer in this design.");
  return designRelationshipFromValues(content, values, existing, randomUUID);
}

export function relationshipDraftFromExisting(content, relationshipId) {
  const relationship = content.relationships.find(item => item.id === relationshipId);
  if (!relationship) throw new Error("The selected relationship is no longer in this design.");
  const source = content.tables.find(table => table.id === relationship.sourceTableId);
  const target = content.tables.find(table => table.id === relationship.targetTableId);
  if (!source || !target) throw new Error("The relationship references a table that is no longer in this design.");
  const targetKeys = target.keys.filter(key => key.kind === "primary" || key.kind === "unique");
  const targetKey = targetKeys.find(key => (
    key.columnIds.join("\u0000") === relationship.targetColumnIds.join("\u0000")
  ));
  if (!targetKey) throw new Error("The relationship target no longer matches a primary or unique key.");
  const sourceIds = new Set(source.columns.map(column => column.id));
  const targetIds = new Set(target.columns.map(column => column.id));
  if (relationship.sourceColumnIds.length !== targetKey.columnIds.length
      || relationship.sourceColumnIds.some(id => !sourceIds.has(id))
      || targetKey.columnIds.some(id => !targetIds.has(id))) {
    throw new Error("A mapped relationship column is no longer in this design.");
  }
  return {
    sourceTableId: source.id,
    sourceColumnId: null,
    sourceColumnIds: [...relationship.sourceColumnIds],
    targetTableId: target.id,
    targetColumnId: null,
    targetColumnIds: [...targetKey.columnIds],
    targetKeyId: targetKey.id,
    eligibleTargetKeyIds: targetKeys.map(key => key.id),
  };
}

export function relationshipDraftFromColumns(content, selection) {
  const source = content.tables.find(table => table.id === selection.sourceTableId);
  const target = content.tables.find(table => table.id === selection.targetTableId);
  if (!source || !target) throw new Error("Choose columns from tables in this design.");
  const sourceColumn = source.columns.find(column => column.id === selection.sourceColumnId);
  const targetColumn = target.columns.find(column => column.id === selection.targetColumnId);
  if (!sourceColumn || !targetColumn) throw new Error("The selected column is no longer in this design.");
  if (source.id === target.id && sourceColumn.id === targetColumn.id) throw new Error("Choose a different referenced column.");
  const eligibleKeys = target.keys.filter(key => (
    (key.kind === "primary" || key.kind === "unique")
    && key.columnIds.includes(targetColumn.id)
  ));
  const targetKey = selection.targetKeyId
    ? eligibleKeys.find(key => key.id === selection.targetKeyId)
    : [...eligibleKeys].sort((left, right) => (
      left.columnIds.length - right.columnIds.length
      || Number(right.kind === "primary") - Number(left.kind === "primary")
    ))[0];
  if (!targetKey) throw new Error("Select a target column that belongs to a primary or unique key.");
  if (source.columns.length < targetKey.columnIds.length) {
    throw new Error(`The source table needs at least ${targetKey.columnIds.length} columns to reference this composite key.`);
  }

  const targetColumns = new Map(target.columns.map(column => [column.id, column]));
  const used = new Set([sourceColumn.id]);
  const selectedIndex = targetKey.columnIds.indexOf(targetColumn.id);
  const sourceColumnIds = targetKey.columnIds.map((targetColumnId, index) => {
    if (index === selectedIndex) return sourceColumn.id;
    const targetName = targetColumns.get(targetColumnId)?.name;
    const match = source.columns.find(column => column.name === targetName && !used.has(column.id))
      || source.columns.find(column => !used.has(column.id));
    used.add(match.id);
    return match.id;
  });
  return {
    sourceTableId: source.id,
    sourceColumnId: sourceColumn.id,
    sourceColumnIds,
    targetTableId: target.id,
    targetColumnId: targetColumn.id,
    targetColumnIds: [...targetKey.columnIds],
    targetKeyId: targetKey.id,
    eligibleTargetKeyIds: eligibleKeys.map(key => key.id),
  };
}

export function alignRelationshipColumnTypes(content, relationship) {
  const source = content.tables.find(table => table.id === relationship.sourceTableId);
  const target = content.tables.find(table => table.id === relationship.targetTableId);
  if (!source || !target) throw new Error("Choose source and target tables from this design.");
  const sourceColumnIds = [...relationship.sourceColumnIds];
  const targetColumnIds = [...relationship.targetColumnIds];
  if (!sourceColumnIds.length || sourceColumnIds.length !== targetColumnIds.length) {
    throw new Error("Map one source column to every target key column.");
  }
  const sourceColumns = new Map(source.columns.map(column => [column.id, column]));
  const targetColumns = new Map(target.columns.map(column => [column.id, column]));
  const changes = sourceColumnIds.map((sourceColumnId, index) => {
    const sourceColumn = sourceColumns.get(sourceColumnId);
    const targetColumn = targetColumns.get(targetColumnIds[index]);
    if (!sourceColumn || !targetColumn) throw new Error("A mapped relationship column is no longer in this design.");
    return {
      sourceTableId: source.id,
      sourceTableName: source.name,
      sourceColumnId: sourceColumn.id,
      sourceColumnName: sourceColumn.name,
      targetTableId: target.id,
      targetTableName: target.name,
      targetColumnId: targetColumn.id,
      targetColumnName: targetColumn.name,
      from: sourceColumn.dataType,
      to: targetColumn.dataType,
    };
  }).filter(change => change.from !== change.to);

  const revised = structuredClone(content);
  const revisedSource = revised.tables.find(table => table.id === source.id);
  const revisedColumns = new Map(revisedSource.columns.map(column => [column.id, column]));
  for (const change of changes) revisedColumns.get(change.sourceColumnId).dataType = change.to;
  return { content: revised, changes };
}
