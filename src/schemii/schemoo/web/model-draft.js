import { splitDraft } from "./model-state.js";
import { columnPairs, needsRole } from "./relationships.js";

// The picker and the import/reset action enforce the same bounds before
// allocating nodes, layout or an exposure list. The server derives key evidence.
export function inspectSelection(catalog, selection) {
  const tables = [];
  let fields = 0;
  for (const table of catalog.tables) {
    const selected = selection?.get(table.name);
    if (selection && !selected) continue;
    const columns = selected ? table.columns.filter(c => selected.has(c.name)) : table.columns;
    if (selected && (!columns.length || columns.length !== selected.size)) {
      throw new Error("A selected field is unavailable. Inspect the source again.");
    }
    if (!columns.length) continue;
    fields += columns.length;
    tables.push({ ...table, columns });
  }
  if (selection && selection.size !== tables.length) throw new Error("A selected table is unavailable. Inspect the source again.");
  const chosen = new Set(tables.map(t => t.name));
  const relationships = catalog.relationships.filter(r => chosen.has(r.sourceTable) && chosen.has(r.targetTable));
  const problem = !tables.length ? "Choose a table or at least one field."
    : tables.length > 100 ? "Choose at most 100 tables or views."
    : fields > 1000 ? "Choose at most 1,000 fields. Open a table to narrow its fields."
    : relationships.length > 200 ? "Choose fewer tables to stay within 200 connections." : "";
  return { tables, relationships, fields, problem };
}

export function modelFromCatalog(name, connectionId, namespace, catalog, selection) {
  if (connectionId !== catalog.connectionId || namespace !== catalog.namespace || !catalog.sourceToken || !catalog.fingerprint) {
    throw new Error("The source changed. Choose the connection and schema again.");
  }
  return { name, connectionId, namespace,
    catalogFingerprint: catalog.fingerprint, sourceToken: catalog.sourceToken,
    ...splitDraft(importedDraft(catalog, selection)) };
}

// Prototype examples describe model metadata only; every edge still references a live FK.
export function importedDraft(catalog, selection) {
  const { tables, relationships, problem } = inspectSelection(catalog, selection);
  if (problem) throw new Error(problem);
  const positions = new Map((catalog.positions || []).map(position => [position.name, position]));
  const nodes = tables.map(t => {
    const position = positions.get(t.name);
    return { id: t.name, table: t.name, label: Array.from(t.name).slice(0, 100).join(""),
      ...(Number.isFinite(position?.x) && Number.isFinite(position?.y) ? { x: position.x, y: position.y } : {}) };
  });
  const root = nodes[0].id;
  const columns = tables[0].columns;
  const edges = relationships.map(r => ({ id: r.id, relationshipId: r.id, source: r.sourceTable, target: r.targetTable }));
  for (const edge of edges) edge.enabled = !needsRole(edge, edges);
  return { root, nodes, edges,
    exposedFields: tables.flatMap(table => table.columns.map(column => ({ table: table.name, column: column.name, aggregate: "none" }))),
    fields: columns.length ? [{ table: root, column: (columns.find(c => c.name === "name") || columns[0]).name, aggregate: "none" }] : [],
    scopes: [], selections: {}, reportFilters: [], limit: 100 };
}

export function staffingDraft(catalog) {
  const draft = importedDraft(catalog);
  if (!draft.nodes.some(n => n.id === "org_hier")) throw new Error("The staffing example requires the organization warehouse.");
  draft.root="personnel_dim";
  draft.fields=[{table:"personnel_dim",column:"name",aggregate:"none"}];
  const aliases = [
    { id: "ancestor_org", table: "org_dim", label: "Ancestor organization" },
    { id: "job_requirement_1", table: "certification_dim", label: "Job certification requirement 1" },
    { id: "job_requirement_2", table: "certification_dim", label: "Job certification requirement 2" },
  ];
  draft.nodes.push(...aliases);
  for (const alias of aliases) draft.exposedFields.push(...draft.exposedFields.filter(field => field.table === alias.table)
    .map(field => ({ ...field, table: alias.id })));
  const keep = new Set([
    "slate_fact.personnel_id", "slate_fact.job_slot_id", "job_slot_fact.job_slot_id",
    "job_slot_fact.org_id", "org_hier.child_id", "org_hier.parent_id", "slate_status.slate_id",
    "personnel_certification_fact.personnel_id", "personnel_certification_fact.certification_id",
    "job_slot_fact.required_certification_1_id", "job_slot_fact.required_certification_2_id",
    "job_slot_fact.job_field_id", "job_slot_fact.pay_band_class_id", "personnel_pay_band_class_fact.personnel_id",
  ]);
  for (const edge of draft.edges) {
    const r = catalog.relationships.find(r => r.id === edge.relationshipId);
    const pairs = columnPairs(r);
    const key = pairs.length === 1 ? `${r.sourceTable}.${pairs[0].sourceColumn}` : null;
    edge.enabled = keep.has(key);
    if (key === "org_hier.parent_id") edge.target = "ancestor_org";
    if (key === "job_slot_fact.required_certification_1_id") edge.target = "job_requirement_1";
    if (key === "job_slot_fact.required_certification_2_id") edge.target = "job_requirement_2";
  }
  const input = (id, label, type, defaultValue = "") => ({ id, label, type, defaultValue });
  const binding = (table, column, operator, parameterId, allowNull = false) => ({ table, column, operator, parameterId, allowNull });
  const periods = [["slate_fact", "start_date", "end_date"], ["job_slot_fact", "slice_start_date", "slice_end_date"],
    ["org_dim", "slice_start_date", "slice_end_date"], ["ancestor_org", "slice_start_date", "slice_end_date"],
    ["slate_status", "status_start_date", "status_end_date"], ["personnel_certification_fact", "effective_date", "expiration_date"]];
  draft.scopes = [
    { id: "org_scope", label: "Organization tree", kind: "required", alternatives: [
      { id: "parent", label: "Within an ancestor organization", inputs: [{ ...input("parent_id", "Parent organization", "text"), domain: { nodeId: "ancestor_org", table: "org_dim", column: "id", labelColumn: "name" } }], conditions: [binding("ancestor_org", "id", "eq", "parent_id")] },
    ] },
    { id: "time_scope", label: "Time scope", kind: "conditional", alternatives: [
      { id: "as_of", label: "As of a date", inputs: [input("as_of", "As of date", "date", "today")], conditions: periods.flatMap(([table,start,end]) => [binding(table,start,"lte","as_of"),binding(table,end,"gte","as_of",true)]) },
      { id: "period", label: "Active at any point during a period", inputs: [input("from", "Period start", "date"),input("until", "Period end", "date")], conditions: periods.flatMap(([table,start,end]) => [binding(table,start,"lte","until"),binding(table,end,"gte","from",true)]) },
      { id: "history", label: "All history (no date restriction)", inputs: [], conditions: [] },
    ] },
  ];
  return draft;
}
