import { isNumericColumn } from "./model-columns.js";
import { sameDocument } from "./model-state.js";

export const fieldKey = field => JSON.stringify([field.table, field.column]);
export const numericOutput = (input, aggregate) => isNumericColumn(input) || ["count", "count_distinct"].includes(aggregate);
export const measureIndex = definition => new Map(
  [...(definition.measures || []), ...(definition.calculations || [])].map(item => [item.id, item]),
);

export function measureLabel(item, choices) {
  return choices.some(other => other.id !== item.id && other.label === item.label)
    ? `${item.label} · ${item.id}` : item.label;
}

// Match calculation_queries._stages. Between two steps a reused value can
// occupy one column for its group and another for the complete filtered total.
function calculationWidth(result, steps, inputs) {
  const needed = new Set(["group:" + result.id]);
  let width = inputs;
  for (const step of [...steps.values()].reverse()) {
    width = Math.max(width, needed.size);
    for (const grain of ["group:", "total:"]) {
      if (!needed.delete(grain + step.id)) continue;
      needed.add(grain + step.numeratorId);
      needed.add((step.denominatorGrain === "total" ? "total:" : grain) + step.denominatorId);
    }
  }
  return width;
}

// Bind editor choices and Explore grouping to the same set of visible inputs.
// The server owns the source proofs, filter participation and calculation itself.
export function bindMeasure(index, item) {
  if (item.aggregate) return { measure: item };
  const components = new Set(), visiting = new Set(), complete = new Map();
  function visit(entry) {
    if (!entry || (entry !== item && entry.visibility !== "visible")) return "Choose a visible measure.";
    if (entry.aggregate) {
      if (!numericOutput(entry.input, entry.aggregate)) return "Choose a numeric measure or count.";
      components.add(entry);
      return;
    }
    if (visiting.has(entry.id)) return "This choice creates a calculation cycle.";
    if (complete.has(entry.id)) return;
    if (visiting.size + complete.size >= 8) return "Use at most 8 calculations including dependencies.";
    const share = entry.operation === "percent_of_total";
    if (entry.filterScope !== "filtered" || (share
      ? entry.denominatorGrain !== "total" || entry.denominatorId !== entry.numeratorId
      : entry.operation !== "ratio" || entry.denominatorGrain !== "group")) {
      return "Review the operation and denominator.";
    }
    visiting.add(entry.id);
    const issue = visit(index.get(entry.numeratorId)) || visit(index.get(entry.denominatorId));
    visiting.delete(entry.id);
    complete.set(entry.id, entry);
    return issue;
  }
  const issue = visit(item);
  if (issue) return { issue };
  const [fact, ...rest] = components;
  let dimensions = fact.dimensions;
  for (const other of rest) {
    if (other.input.table !== fact.input.table || !sameDocument(other.factKey, fact.factKey)) {
      return { issue: "Use the same fact table alias and ordered key." };
    }
    if (other.requiredScopeIds.length !== fact.requiredScopeIds.length
      || !other.requiredScopeIds.every(id => fact.requiredScopeIds.includes(id))) {
      return { issue: "Use measures with the same required filters." };
    }
    const allowed = new Set(other.dimensions.map(fieldKey));
    dimensions = dimensions.filter(field => allowed.has(fieldKey(field)));
  }
  // A calculation has a fact alias but no single input column to highlight.
  return {
    measure: { ...item, input: { table: fact.input.table }, factKey: fact.factKey,
      requiredScopeIds: fact.requiredScopeIds, dimensions },
    components: [...components], width: calculationWidth(item, complete, components.size),
  };
}

export function calculationDetails(item, index) {
  const visible = [...index.values()].filter(entry => entry.visibility === "visible");
  const label = id => measureLabel(index.get(id), visible);
  const numerator = index.get(item.numeratorId), denominator = index.get(item.denominatorId);
  const share = item.denominatorGrain === "total";
  const sums = numerator.aggregate === "sum" && denominator.aggregate === "sum";
  const operation = sums ? "Ratio of sums" : "Ratio";
  return [
    share ? `Percent of total · ${label(numerator.id)}` : `${operation} · ${label(numerator.id)} ÷ ${label(denominator.id)}`,
    share ? "Each group’s value is divided by the same measure across all filtered rows, before the preview limit."
      : "Both measures use the same group of filtered rows, before the preview limit.",
    "A missing value or zero denominator returns NULL.",
  ];
}
