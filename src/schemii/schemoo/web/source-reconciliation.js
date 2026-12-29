import { ensureAliasConnections } from "./alias-model.js";
import { relationshipContract } from "./relationships.js";

const edgeKey = (relationshipId, source, target) => JSON.stringify([relationshipId,source,target]);

/** Reopening never imports additional objects, role paths or exposures.
 *  Only remove obsolete output choices from the editable draft. Keep the saved
 *  baseline, missing nodes and predicates for review before a deliberate save.
 */
export function reconcileSourceCatalog(draft, catalog, occurrence) {
  const tables = new Map(catalog.tables.map(table => [table.name, table]));
  const nodes = new Map(draft.nodes.map(node => [node.id, node]));
  const live = new Map();
  const missing = new Set();
  function available(field) {
    if (occurrence && field.table !== occurrence) return true;
    const node = nodes.get(field.table);
    if (!node || node.derivation || !tables.has(node.table)) return true;
    if (!live.has(node.table)) live.set(node.table, new Set(tables.get(node.table).columns.map(c => c.name)));
    if (live.get(node.table).has(field.column)) return true;
    missing.add(`${node.label}.${field.column}`);
    return false;
  }
  if (draft.exposedFields) draft.exposedFields = draft.exposedFields.filter(available);
  draft.fields = draft.fields.filter(available);
  if (!missing.size) return "";
  return `Review before saving. This draft omits unavailable fields including ${[...missing].slice(0, 3).join(", ")}${missing.size > 3 ? "…" : "."}`;
}

export function ensureSourceConnections(draft, catalog, canonical, added) {
  const tuples = new Set(draft.edges.map(edge => edgeKey(edge.relationshipId, edge.source, edge.target)));
  const ids = new Set(draft.edges.map(edge => edge.id));
  for (const relationship of catalog.relationships || []) {
    const source = canonical.get(relationship.sourceTable), target = canonical.get(relationship.targetTable);
    const tuple = edgeKey(relationship.id, source, target);
    if (!source || !target || (source !== added && target !== added) || tuples.has(tuple)) continue;
    let id = `source_fk_${relationship.id}`, suffix = 2;
    while (ids.has(id)) id = `source_fk_${relationship.id}_${suffix++}`;
    draft.edges.push({ id, relationshipId: relationship.id, source, target, enabled: false });
    ids.add(id); tuples.add(tuple);
  }
  ensureAliasConnections(draft, catalog, added);
}

export function acceptSourceIssue(draft,catalog,issue) {
  if(!draft.sourceContract || !issue?.acknowledge)return false;
  if(["changed_primary_key","changed_unique_key","changed_column","removed_column"].includes(issue.kind)) {
    const current=catalog.tables.find(table=>table.name===issue.table);
    const index=draft.sourceContract.tables.findIndex(table=>table.name===issue.table);
    if(!current||index<0)return false;
    const saved=draft.sourceContract.tables[index];
    if(issue.kind==="changed_primary_key")saved.primaryKey=[...current.primaryKey];
    if (issue.kind === "changed_unique_key") {
      const selected = new Set(saved.columns.map(column => column.name));
      saved.uniqueKeys = (current.uniqueKeys || []).filter(key => key.every(column => selected.has(column)));
    }
    if(issue.kind==="changed_column") {
      const replacement=current.columns.find(column=>column.name===issue.column),columnIndex=saved.columns.findIndex(column=>column.name===issue.column);
      if(!replacement||columnIndex<0)return false;
      saved.columns[columnIndex]={name:replacement.name,dataType:replacement.dataType || "",nullable:replacement.nullable ?? true};
    }
    if(issue.kind==="removed_column")saved.columns=saved.columns.filter(column=>column.name!==issue.column);
    return true;
  }
  if(issue.kind==="removed_relationship") {
    const before=draft.sourceContract.relationships.length;
    draft.sourceContract.relationships=draft.sourceContract.relationships.filter(relationship=>relationship.id!==issue.relationshipId);
    return draft.sourceContract.relationships.length<before;
  }
  if(issue.kind==="changed_relationship") {
    const current=catalog.relationships.find(relationship=>relationship.id===issue.relationshipId);
    const index=draft.sourceContract.relationships.findIndex(relationship=>relationship.id===issue.relationshipId);
    if(!current||index<0)return false;
    draft.sourceContract.relationships[index]=relationshipContract(current, catalog.namespace);
    for(const edge of draft.edges || []) if(edge.relationshipId===issue.relationshipId)edge.enabled=false;
    return true;
  }
  return false;
}
