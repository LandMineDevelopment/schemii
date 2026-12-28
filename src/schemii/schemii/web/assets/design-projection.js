function columnMap(design) {
  return new Map(design.content.tables.flatMap(table => (
    table.columns.map(column => [column.id, column])
  )));
}

function tableMap(design) {
  return new Map(design.content.tables.map(table => [table.id, table]));
}

function keyDefinition(key, columns) {
  const kind = key.kind === "primary" ? "PRIMARY KEY" : "UNIQUE";
  return `${kind} (${key.columnIds.map(id => columns.get(id)?.name || id).join(", ")})`;
}

function tableCatalogEntry(table, columns, triggers = []) {
  const keys = table.keys.map(key => ({
    designId: key.id,
    name: key.name,
    columns: key.columnIds.map(id => columns.get(id)?.name || id),
    definition: keyDefinition(key, columns),
    deferrable: false,
    initiallyDeferred: false,
  }));
  return {
    designId: table.id,
    namespace: "desired",
    name: table.name,
    kind: "table",
    isPartition: false,
    partitionKey: null,
    columns: table.columns.map((column, index) => ({
      designId: column.id,
      name: column.name,
      ordinal: index + 1,
      dataType: column.dataType,
      nullable: column.nullable,
      defaultExpression: column.defaultExpression,
      identity: column.identity,
      generated: column.generatedExpression,
      collationSchema: null,
      collationName: null,
    })),
    primaryKey: keys.find((_, index) => table.keys[index].kind === "primary") || null,
    uniqueConstraints: keys.filter((_, index) => table.keys[index].kind === "unique"),
    checks: table.checks.map(check => ({
      designId: check.id,
      name: check.name,
      columns: (check.columnIds || []).map(id => columns.get(id)?.name || id),
      definition: check.expression,
      deferrable: false,
      initiallyDeferred: false,
    })),
    notNullConstraints: table.columns
      .filter(column => !column.nullable && column.notNullConstraintName)
      .map(column => ({
        name: column.notNullConstraintName,
        columns: [column.name],
        definition: "NOT NULL",
        deferrable: false,
        initiallyDeferred: false,
      })),
    exclusionConstraints: [],
    indexes: table.indexes.map(index => ({
      designId: index.id,
      name: index.name,
      method: index.method,
      columns: index.columnIds.map(id => columns.get(id)?.name || id),
      unique: index.unique,
      predicate: index.predicate,
      expression: index.expression,
      definition: [
        ...index.columnIds.map(id => columns.get(id)?.name || id),
        ...(index.expression ? [index.expression] : []),
      ].join(", "),
    })),
    triggers,
  };
}

export function designToCatalog(workspace, design) {
  const columns = columnMap(design);
  const tables = tableMap(design);
  const triggers = (design.content.triggers || []).map(trigger => ({
    designId: trigger.id,
    namespace: "desired",
    name: trigger.name,
    table: trigger.relationName,
    relationName: trigger.relationName,
    timing: trigger.timing,
    events: trigger.events,
    orientation: trigger.orientation,
    functionName: trigger.functionName,
    functionArguments: trigger.functionArguments,
    updateColumns: trigger.updateColumns,
    referencedColumns: trigger.referencedColumns,
    whenExpression: trigger.whenExpression,
    transitionRelations: trigger.transitionRelations,
    constraint: trigger.constraint,
    deferrable: trigger.deferrable,
    initiallyDeferred: trigger.initiallyDeferred,
    enabled: "origin",
    definition: trigger.definition,
  }));
  const views = design.content.views.map(view => ({
    designId: view.id,
    namespace: "desired",
    name: view.name,
    columns: [],
    queryDefinition: view.definition,
    populateOnCreate: view.populateOnCreate,
  }));
  return {
    source: "design",
    database: workspace.name,
    namespace: "desired",
    serverVersion: null,
    serverVersionNum: null,
    serverTimezone: null,
    capturedAt: null,
    fingerprint: design.fingerprint,
    designRevision: design.revision,
    types: (design.content.types || []).map(designType => ({
      designId: designType.id,
      namespace: "desired",
      name: designType.name,
      kind: designType.kind,
      enumValues: designType.enumValues || [],
      baseType: designType.baseType,
      defaultExpression: designType.defaultExpression,
      notNull: designType.notNull,
      checks: designType.checks || [],
      collation: designType.collation,
      definition: designType.definition,
    })),
    tables: design.content.tables.map(table => tableCatalogEntry(
      table,
      columns,
      triggers.filter(trigger => trigger.relationName === table.name),
    )),
    relationships: design.content.relationships.map(relationship => {
      const source = tables.get(relationship.sourceTableId);
      const target = tables.get(relationship.targetTableId);
      return {
        designId: relationship.id,
        name: relationship.name,
        sourceNamespace: "desired",
        sourceTable: source.name,
        sourceColumns: relationship.sourceColumnIds.map(id => columns.get(id).name),
        targetNamespace: "desired",
        targetTable: target.name,
        targetColumns: relationship.targetColumnIds.map(id => columns.get(id).name),
        onUpdate: relationship.onUpdate,
        onDelete: relationship.onDelete,
        matchType: "SIMPLE",
        deferrable: relationship.deferrable,
        initiallyDeferred: relationship.initiallyDeferred,
        definition: `${source.name} → ${target.name}`,
      };
    }),
    functions: design.content.functions.map(routine => ({
      designId: routine.id,
      namespace: "desired",
      name: routine.name,
      kind: routine.kind,
      identityArguments: routine.identityArguments,
      arguments: routine.arguments,
      returnType: routine.returnType,
      language: routine.language,
      definition: routine.definition,
    })),
    views: views.filter((_, index) => design.content.views[index].kind === "view"),
    materializedViews: views.filter((_, index) => design.content.views[index].kind === "materialized_view"),
    triggers,
  };
}

export function designPositions(design, layout) {
  const tableNames = new Map(design.content.tables.map(table => [table.id, table.name]));
  return layout.content.objects.flatMap(position => {
    if (position.layer !== "tables" || !tableNames.has(position.objectId)) return [];
    return [{ name: tableNames.get(position.objectId), x: position.x, y: position.y }];
  });
}

// Restore by table ID across renames. Server positions still apply to new tables.
export function restoreDesignPositions(design, layout, pending) {
  const saved = designPositions(design, layout);
  const local = pending ? designPositions(design, pending) : [];
  if (!local.length) return { positions: saved, needsReview: false };
  const moved = new Set(local.map(table => table.name));
  return {
    positions: [...local, ...saved.filter(table => !moved.has(table.name))],
    needsReview: true,
  };
}

export function designLayoutContent(design, positions, existingObjects = []) {
  const tableIds = new Map(design.content.tables.map(table => [table.name, table.id]));
  const objects = existingObjects.filter(position => position.layer !== "tables");
  for (const position of positions) {
    const objectId = tableIds.get(position.name);
    if (objectId) objects.push({ objectId, layer: "tables", x: position.x, y: position.y });
  }
  return { objects };
}
