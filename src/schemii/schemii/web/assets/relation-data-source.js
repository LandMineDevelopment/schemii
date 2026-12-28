import { quoteSqlIdentifier } from "./sql-identifier.js";

export function relationSelectStatement(namespace, relationName, limit = 100) {
  return `SELECT *\nFROM ${quoteSqlIdentifier(namespace)}.${quoteSqlIdentifier(relationName)}\nLIMIT ${limit};`;
}

export function createRelationDataSource({ api, getWorkspace }) {
  function workspace() {
    const current = getWorkspace();
    return current?.connectionId && current?.namespace ? current : null;
  }

  async function resolve(name, kind, signal) {
    const current = workspace();
    if (!current) return null;
    const response = await api.listRelations(current.id, { search: name, pageSize: 250, signal });
    return response.relations.find(item => item.name === name && (!kind || item.kind === kind)) || null;
  }

  async function page(relation, { cursor = null, pageSize = 100, signal } = {}) {
    const current = workspace();
    if (!current) throw new Error("A PostgreSQL-backed workspace is required to browse rows.");
    return api.getRelationRows(current.id, relation.ref, { cursor, pageSize, signal });
  }

  function statement(relationName, limit = 100) {
    const current = workspace();
    if (!current) return "";
    return relationSelectStatement(current.namespace, relationName, limit);
  }

  return Object.freeze({ resolve, page, statement });
}
