import { supportsIdentity } from "./column-type-analysis.js";
import { quoteSqlIdentifier } from "./sql-identifier.js";

export function id(prefix, randomUUID) {
  return `${prefix}_${randomUUID().replaceAll("-", "").toLowerCase()}`;
}

function byteLength(value) {
  return new TextEncoder().encode(value).length;
}

function truncateBytes(value, maximum) {
  let output = "";
  for (const character of value) {
    if (byteLength(output + character) > maximum) break;
    output += character;
  }
  return output;
}

export function nameWithSuffix(value, suffix) {
  return `${truncateBytes(value, 63 - byteLength(suffix))}${suffix}`;
}

export function createDesignTable(name, columnValues, randomUUID = () => crypto.randomUUID()) {
  return designTableFromValues(null, name, columnValues, randomUUID);
}

function normalizedColumns(columnValues) {
  if (!columnValues.length) throw new Error("Add at least one column.");
  const columns = columnValues.map(value => ({
    id: value.id || null,
    name: value.name.trim(),
    dataType: value.dataType.trim(),
    nullable: value.primary ? false : Boolean(value.nullable),
    primary: Boolean(value.primary),
    defaultExpression: value.defaultExpression === undefined ? undefined : optionalExpression(value.defaultExpression),
    identity: value.identity === undefined ? undefined : value.identity || null,
    generatedExpression: value.generatedExpression === undefined ? undefined : optionalExpression(value.generatedExpression),
  }));
  if (columns.some(column => !column.name)) throw new Error("Every column needs a name.");
  if (columns.some(column => byteLength(column.name) > 63)) throw new Error("Column names must be at most 63 UTF-8 bytes.");
  if (columns.some(column => !column.dataType)) throw new Error("Every column needs a PostgreSQL data type.");
  for (const column of columns) {
    const behaviors = [column.defaultExpression, column.identity, column.generatedExpression].filter(value => value !== null && value !== undefined);
    if (behaviors.length > 1) throw new Error(`Choose one value behavior for “${column.name}”.`);
    if (column.identity && !["always", "by_default"].includes(column.identity)) throw new Error(`Choose a valid identity behavior for “${column.name}”.`);
    if (column.identity && !supportsIdentity(column.dataType)) {
      throw new Error(`Identity for “${column.name}” requires smallint, integer or bigint.`);
    }
    if (column.defaultExpression) validateExpression(column.defaultExpression, `default for “${column.name}”`);
    if (column.generatedExpression) validateExpression(column.generatedExpression, `generated expression for “${column.name}”`);
  }
  if (new Set(columns.map(column => column.name)).size !== columns.length) throw new Error("Column names must be unique within the table.");
  if (columns.filter(column => column.id).length !== new Set(columns.filter(column => column.id).map(column => column.id)).size) {
    throw new Error("A column cannot appear more than once.");
  }
  return columns;
}

export function optionalExpression(value) {
  const expression = String(value || "").trim();
  return expression || null;
}

export function validateExpression(expression, label) {
  if (["\0", ";", "--", "/*", "*/"].some(boundary => expression.includes(boundary))) {
    throw new Error(`The ${label} contains an unsupported SQL statement boundary.`);
  }
}

function sqlIdentifierTokens(expression) {
  const tokens = [];
  let index = 0;
  while (index < expression.length) {
    const character = expression[index];
    if (character === "'") {
      index += 1;
      while (index < expression.length) {
        if (expression[index] !== "'") { index += 1; continue; }
        if (expression[index + 1] === "'") { index += 2; continue; }
        index += 1;
        break;
      }
      continue;
    }
    if (character === "$") {
      const delimiter = expression.slice(index).match(/^\$[A-Za-z_0-9]*\$/)?.[0];
      if (delimiter) {
        const closing = expression.indexOf(delimiter, index + delimiter.length);
        index = closing < 0 ? expression.length : closing + delimiter.length;
        continue;
      }
    }
    if (character === '"') {
      const start = index;
      let name = "";
      index += 1;
      while (index < expression.length) {
        if (expression[index] !== '"') { name += expression[index]; index += 1; continue; }
        if (expression[index + 1] === '"') { name += '"'; index += 2; continue; }
        index += 1;
        break;
      }
      tokens.push({ start, end: index, name, quoted: true, call: false });
      continue;
    }
    if (/[A-Za-z_]/.test(character)) {
      const start = index;
      index += 1;
      while (index < expression.length && /[A-Za-z0-9_$]/.test(expression[index])) index += 1;
      let lookahead = index;
      while (/\s/.test(expression[lookahead] || "")) lookahead += 1;
      tokens.push({
        start,
        end: index,
        name: expression.slice(start, index),
        quoted: false,
        call: expression[lookahead] === "(",
      });
      continue;
    }
    index += 1;
  }
  return tokens;
}

function tokenReferencesColumn(token, columnName) {
  if (token.call) return false;
  return token.quoted ? token.name === columnName : token.name.toLowerCase() === columnName;
}

export function expressionColumnIds(expression, columns) {
  const identifiers = sqlIdentifierTokens(expression);
  return columns
    .filter(column => identifiers.some(token => tokenReferencesColumn(token, column.name)))
    .map(column => column.id);
}

function rewriteColumnReferences(expression, oldColumns, newColumns, referencedColumnIds) {
  if (!expression) return expression;
  const oldById = new Map(oldColumns.map(column => [column.id, column]));
  const newById = new Map(newColumns.map(column => [column.id, column]));
  const renames = [...newById.entries()].flatMap(([columnId, column]) => {
    const old = oldById.get(columnId);
    return old && old.name !== column.name && referencedColumnIds.has(columnId)
      ? [{ columnId, oldName: old.name, newName: column.name }]
      : [];
  });
  if (!renames.length) return expression;
  const replacements = [];
  for (const token of sqlIdentifierTokens(expression)) {
    const rename = renames.find(item => tokenReferencesColumn(token, item.oldName));
    if (!rename) continue;
    const replacement = token.quoted || !/^[a-z_][a-z0-9_$]*$/.test(rename.newName)
      ? quoteSqlIdentifier(rename.newName)
      : rename.newName;
    replacements.push({ start: token.start, end: token.end, replacement });
  }
  let rewritten = expression;
  for (const item of replacements.reverse()) {
    rewritten = `${rewritten.slice(0, item.start)}${item.replacement}${rewritten.slice(item.end)}`;
  }
  return rewritten;
}

export function validatedName(value, label) {
  const name = value.trim();
  if (!name) throw new Error(`Enter a ${label}.`);
  if (byteLength(name) > 63) throw new Error(`The ${label} must be at most 63 UTF-8 bytes.`);
  return name;
}

function designTableFromValues(existingTable, name, columnValues, randomUUID) {
  const tableName = validatedName(name, "table name");
  const columns = normalizedColumns(columnValues);
  const existingColumns = new Map((existingTable?.columns || []).map(column => [column.id, column]));
  for (const column of columns) {
    if (column.id && !existingColumns.has(column.id)) throw new Error("The table changed while this editor was open. Reload the design and try again.");
  }

  const designColumns = columns.map(column => {
    const existing = existingColumns.get(column.id);
    const identity = column.identity === undefined ? existing?.identity ?? null : column.identity;
    const nullable = identity ? false : column.nullable;
    return {
      id: existing?.id || id("column", randomUUID),
      name: column.name,
      dataType: column.dataType,
      nullable,
      ...(!nullable && existing?.notNullConstraintName
        ? { notNullConstraintName: existing.notNullConstraintName } : {}),
      defaultExpression: column.defaultExpression === undefined ? existing?.defaultExpression ?? null : column.defaultExpression,
      identity,
      generatedExpression: column.generatedExpression === undefined ? existing?.generatedExpression ?? null : column.generatedExpression,
      generatedSourceColumnIds: [],
    };
  });
  for (const column of designColumns) {
    if (!column.generatedExpression) continue;
    const existing = existingColumns.get(column.id);
    const previousReferences = new Set(
      existing?.generatedSourceColumnIds?.length
        ? existing.generatedSourceColumnIds
        : expressionColumnIds(existing?.generatedExpression || column.generatedExpression, existingTable?.columns || designColumns),
    );
    column.generatedExpression = rewriteColumnReferences(
      column.generatedExpression,
      existingTable?.columns || designColumns,
      designColumns,
      previousReferences,
    );
    column.generatedSourceColumnIds = expressionColumnIds(column.generatedExpression, designColumns);
    if (column.generatedSourceColumnIds.includes(column.id)) {
      throw new Error(`Generated column “${column.name}” cannot reference itself.`);
    }
  }
  const generatedColumnIds = new Set(
    designColumns.filter(column => column.generatedExpression).map(column => column.id),
  );
  for (const column of designColumns) {
    if (!column.generatedExpression) continue;
    if (column.generatedSourceColumnIds.some(columnId => generatedColumnIds.has(columnId))) {
      throw new Error(`Generated column “${column.name}” cannot reference another generated column.`);
    }
  }
  const existingPrimary = existingTable?.keys.find(key => key.kind === "primary") || null;
  const selectedPrimaryColumnIds = designColumns.filter((_, index) => columns[index].primary).map(column => column.id);
  const selectedPrimarySet = new Set(selectedPrimaryColumnIds);
  const primaryColumnIds = existingPrimary
    ? [
        ...existingPrimary.columnIds.filter(columnId => selectedPrimarySet.has(columnId)),
        ...selectedPrimaryColumnIds.filter(columnId => !existingPrimary.columnIds.includes(columnId)),
      ]
    : selectedPrimaryColumnIds;
  const otherKeys = (existingTable?.keys || []).filter(key => key.kind !== "primary");
  const keys = [...otherKeys];
  if (primaryColumnIds.length) {
    keys.unshift({
      id: existingPrimary?.id || id("key", randomUUID),
      name: existingPrimary?.name || `${truncateBytes(tableName, 58)}_pkey`,
      kind: "primary",
      columnIds: primaryColumnIds,
    });
  }
  const checks = (existingTable?.checks || []).map(check => {
    const previousReferences = new Set(
      check.columnIds?.length
        ? check.columnIds
        : expressionColumnIds(check.expression, existingTable.columns),
    );
    const expression = rewriteColumnReferences(
      check.expression,
      existingTable.columns,
      designColumns,
      previousReferences,
    );
    return {
      ...check,
      expression,
      columnIds: expressionColumnIds(expression, designColumns),
    };
  });
  const indexes = (existingTable?.indexes || []).map(index => {
    const expressionReferences = new Set(
      index.expressionSourceColumnIds?.length
        ? index.expressionSourceColumnIds
        : expressionColumnIds(index.expression || "", existingTable.columns),
    );
    const predicateReferences = new Set(
      index.predicateColumnIds?.length
        ? index.predicateColumnIds
        : expressionColumnIds(index.predicate || "", existingTable.columns),
    );
    const expression = rewriteColumnReferences(
      index.expression,
      existingTable.columns,
      designColumns,
      expressionReferences,
    );
    const predicate = rewriteColumnReferences(
      index.predicate,
      existingTable.columns,
      designColumns,
      predicateReferences,
    );
    return {
      ...index,
      expression,
      expressionSourceColumnIds: expressionColumnIds(expression || "", designColumns),
      predicate,
      predicateColumnIds: expressionColumnIds(predicate || "", designColumns),
    };
  });
  return {
    id: existingTable?.id || id("table", randomUUID),
    name: tableName,
    columns: designColumns,
    keys,
    checks,
    indexes,
  };
}

function referencedRemovedColumn(content, table, retainedColumnIds) {
  const removed = new Set(table.columns.filter(column => !retainedColumnIds.has(column.id)).map(column => column.id));
  if (!removed.size) return null;
  const key = table.keys.find(item => item.kind !== "primary" && item.columnIds.some(columnId => removed.has(columnId)));
  if (key) return `unique key “${key.name}”`;
  const index = table.indexes.find(item => (
    item.columnIds.some(columnId => removed.has(columnId))
    || (item.expressionSourceColumnIds?.length
      ? item.expressionSourceColumnIds
      : expressionColumnIds(item.expression || "", table.columns)
    ).some(columnId => removed.has(columnId))
    || (item.predicateColumnIds?.length
      ? item.predicateColumnIds
      : expressionColumnIds(item.predicate || "", table.columns)
    ).some(columnId => removed.has(columnId))
  ));
  if (index) return `index “${index.name}”`;
  const generated = table.columns.find(item => (
    (item.generatedSourceColumnIds?.length
      ? item.generatedSourceColumnIds
      : expressionColumnIds(item.generatedExpression || "", table.columns)
    ).some(columnId => removed.has(columnId))
  ));
  if (generated) return `generated column “${generated.name}”`;
  const check = table.checks.find(item => (
    (item.columnIds?.length ? item.columnIds : expressionColumnIds(item.expression, table.columns))
      .some(columnId => removed.has(columnId))
  ));
  if (check) return `check constraint “${check.name}”`;
  const relationship = content.relationships.find(item => (
    (item.sourceTableId === table.id && item.sourceColumnIds.some(columnId => removed.has(columnId)))
    || (item.targetTableId === table.id && item.targetColumnIds.some(columnId => removed.has(columnId)))
  ));
  if (relationship) return `relationship “${relationship.name}”`;
  return null;
}

export function updateDesignTable(content, tableId, name, columnValues, randomUUID = () => crypto.randomUUID()) {
  const table = content.tables.find(item => item.id === tableId);
  if (!table) throw new Error("The selected table is no longer in this design.");
  if (table.name !== name.trim() && (content.triggers || []).some(trigger => trigger.relationName === table.name)) {
    throw new Error(`Delete or retarget the triggers on “${table.name}” before renaming it.`);
  }
  const duplicateName = content.tables.some(item => item.id !== tableId && item.name === name.trim());
  if (duplicateName) throw new Error("A table with this name already exists in the design.");
  const retainedColumnIds = new Set(columnValues.map(column => column.id).filter(Boolean));
  const reference = referencedRemovedColumn(content, table, retainedColumnIds);
  if (reference) throw new Error(`Remove or update ${reference} before removing its column.`);
  const updated = designTableFromValues(table, name, columnValues, randomUUID);
  const updatedColumns = new Map(updated.columns.map(column => [column.id, column]));
  const referencedRename = (content.triggers || []).find(trigger => (
    trigger.relationName === table.name
    && table.columns.some(column => (
      trigger.referencedColumns?.includes(column.name)
      && updatedColumns.get(column.id)?.name !== column.name
    ))
  ));
  if (referencedRename) {
    throw new Error(`Update or delete trigger “${referencedRename.name}” before renaming one of its referenced columns.`);
  }
  const invalidRelationship = relationshipWithoutTargetKey(content, tableId, updated.keys);
  if (invalidRelationship) {
    throw new Error(`Relationship “${invalidRelationship.name}” targets this key. Delete the relationship before changing the key.`);
  }
  return updated;
}

export function relationshipWithoutTargetKey(content, tableId, keys) {
  const targetKeys = new Set(keys
    .filter(key => key.kind === "primary" || key.kind === "unique")
    .map(key => key.columnIds.join("\u0000")));
  return content.relationships.find(relationship => (
    relationship.targetTableId === tableId
    && !targetKeys.has(relationship.targetColumnIds.join("\u0000"))
  ));
}
