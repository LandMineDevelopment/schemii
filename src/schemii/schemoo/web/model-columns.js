export const isNumericColumn = column => ["integer", "numeric", "float"].includes(column?.family);
export const isCalendarColumn = column => ["date", "timestamp"].includes(column?.family);

// The live catalog supplies compatible groups. A broad family alone cannot prove equality.
export function comparableColumns(left, right) {
  return Boolean(left?.comparisonGroup) && left.comparisonGroup === right?.comparisonGroup;
}

// Comparability alone doesn't prove a unique key stays unique under the join's collation.
export function sameEquality(left, right) {
  return comparableColumns(left, right) && left.equalityGroup > 0 && left.equalityGroup === right.equalityGroup;
}

/** Resolve authored outputs separately from physical catalog columns. */
export function nodeColumns(draft, catalog, node) {
  if (!node) return [];
  if (!node.derivation) return catalog.tables.find(t => t.name === node.table)?.columns || [];
  const { source, kind, groupBy = [], outputs } = node.derivation;
  const physical = id => catalog.tables.find(t => t.name === draft.nodes.find(n => n.id === id)?.table)?.columns || [];
  const keys = kind === "aggregate" ? groupBy.map(name => physical(source).find(c => c.name === name)).filter(Boolean) : [];
  return [...keys, ...outputs.map(output => {
    const field = { name: output.id, label: output.label };
    if (output.operation === "list") return { ...field, family: "text", dataType: "text" };
    if (["count", "count_distinct"].includes(output.operation)) return { ...field, family: "integer", dataType: "bigint" };
    if (["add", "subtract", "multiply", "divide", "sum", "avg"].includes(output.operation)) {
      return { ...field, family: "numeric", dataType: "numeric" };
    }
    // Minimum and maximum retain the contributor's type, including its calendar semantics.
    const column = physical(output.nodeId || source).find(c => c.name === output.column);
    return { ...field, family: column?.family, dataType: column?.dataType || "" };
  })];
}

export function resolveField(draft, catalog, field) {
  const node = draft.nodes.find(n => n.id === field?.table);
  const column = nodeColumns(draft, catalog, node).find(c => c.name === field?.column);
  return { node, column };
}

export function aggregateChoices(draft, catalog, field) {
  const { node, column } = resolveField(draft, catalog, field);
  if (node?.derivation?.kind === "aggregate") return [["none", "Summary value"]];
  const numeric = isNumericColumn(column);
  const ordered = numeric || isCalendarColumn(column) || ["text", "time"].includes(column?.family);
  return [["none", "Plain field"], ["count", "Count"], ["count_distinct", "Count distinct"],
    ...(numeric ? [["sum", "Sum"], ["avg", "Average"]] : []), ...(ordered ? [["min", "Minimum"], ["max", "Maximum"]] : [])];
}

export function fieldLabel(draft, catalog, field) {
  const { node, column } = resolveField(draft, catalog, field);
  return `${node?.label || field.table} · ${column?.label || field.column}`;
}
