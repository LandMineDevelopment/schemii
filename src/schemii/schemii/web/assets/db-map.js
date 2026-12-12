import { array, asRecord, inspectionRoutes, normalizeInspectionObjects, text, unique } from "./inspection-map.js";

function humanize(value) {
  const normalized = text(value).replace(/^schemii_/, "").replace(/_query$/, "");
  return normalized.replaceAll("_", " ").replace(/^./, character => character.toUpperCase());
}

function normalizeQuery(value) {
  const source = asRecord(value);
  const location = asRecord(source.location);
  return {
    id: text(source.id),
    name: text(source.name, "SQL query"),
    marker: text(source.marker),
    statement: text(source.statement, "SQL").toUpperCase(),
    placeholderCount: Number.isInteger(source.placeholderCount) ? source.placeholderCount : 0,
    resultColumns: unique(array(source.resultColumns).map(item => text(item))),
    catalogObjects: unique(array(source.catalogObjects).map(item => text(item))),
    location: {
      path: text(location.path),
      definitionLine: Number.isInteger(location.definitionLine) ? location.definitionLine : null,
      endLine: Number.isInteger(location.endLine) ? location.endLine : null,
    },
    sha256: text(source.sha256),
    sql: typeof source.sql === "string" ? source.sql : "",
    truncated: source.truncated === true,
  };
}

function reachableFor(rootId, callables) {
  const objectIds = new Set();
  const queryIds = new Set();
  const queued = [rootId];
  while (queued.length) {
    const objectId = queued.shift();
    if (objectIds.has(objectId)) continue;
    objectIds.add(objectId);
    const callable = callables.get(objectId);
    if (!callable) continue;
    callable.queryIds.forEach(queryId => queryIds.add(queryId));
    for (const call of callable.calls) {
      call.queries.forEach(query => queryIds.add(query.id));
      queued.push(call.object.id);
    }
  }
  return { objectIds, queryIds };
}

export function buildDbMapModel(databaseDocument, inspection = inspectionRoutes(null)) {
  const source = asRecord(databaseDocument);
  if (source.schemaVersion !== 1) throw new Error("The database inspection document has an unsupported schema version");
  const objects = normalizeInspectionObjects(source.objects);
  const queryList = array(source.queries).map(normalizeQuery).filter(query => query.id);
  const queries = new Map(queryList.map(query => [query.id, query]));
  const callables = new Map();
  for (const rawCallable of array(source.callables)) {
    const callable = asRecord(rawCallable);
    const object = objects.get(text(callable.objectId));
    if (!object) continue;
    const calls = array(callable.calls).map(rawCall => {
      const call = asRecord(rawCall);
      const calledObject = objects.get(text(call.objectId));
      if (!calledObject) return null;
      return {
        sequence: Number.isInteger(call.sequence) ? call.sequence : 0,
        expression: text(call.expression),
        line: Number.isInteger(call.line) ? call.line : null,
        resolution: text(call.resolution),
        object: calledObject,
        queries: array(call.queryIds).map(queryId => queries.get(text(queryId))).filter(Boolean),
      };
    }).filter(Boolean);
    callables.set(object.id, {
      object,
      depth: Number.isInteger(callable.depth) ? callable.depth : 0,
      calls,
      queryIds: unique(array(callable.queryIds).map(queryId => text(queryId))),
      inlineStatements: array(callable.inlineStatements).map(rawStatement => {
        const statement = asRecord(rawStatement);
        return {
          id: text(statement.id),
          statement: text(statement.statement, "SQL"),
          expression: text(statement.expression),
          line: Number.isInteger(statement.line) ? statement.line : null,
          readOnly: statement.readOnly === true,
          truncated: statement.truncated === true,
        };
      }),
      truncated: callable.truncated?.calls === true,
    });
  }

  const routes = [...inspection.routes.values()];
  const operations = array(source.operations).map(rawOperation => {
    const operation = asRecord(rawOperation);
    const contract = objects.get(text(operation.contractObjectId));
    const implementation = objects.get(text(operation.implementationObjectId));
    if (!contract || !implementation) return null;
    const reachable = reachableFor(implementation.id, callables);
    const operationQueries = [...reachable.queryIds].map(queryId => queries.get(queryId)).filter(Boolean);
    const callers = routes.filter(route => route.calls.some(call => call.objectId === implementation.id));
    const reachableObjects = [...reachable.objectIds].map(objectId => objects.get(objectId)).filter(Boolean);
    const inlineStatements = reachableObjects.flatMap(object => callables.get(object.id)?.inlineStatements ?? []);
    const parameters = array(operation.parameters).map(rawParameter => {
      const parameter = asRecord(rawParameter);
      return {
        name: text(parameter.name),
        kind: text(parameter.kind),
        annotation: text(parameter.annotation, "Any"),
        required: parameter.required === true,
      };
    });
    const id = text(operation.id, implementation.name);
    const returnAnnotation = text(operation.returnAnnotation, "Any");
    const searchText = [
      id,
      implementation.qualname,
      contract.qualname,
      returnAnnotation,
      ...parameters.flatMap(parameter => [parameter.name, parameter.annotation]),
      ...operationQueries.flatMap(query => [query.name, query.marker, query.statement, query.sql, ...query.catalogObjects]),
      ...inlineStatements.map(statement => statement.expression),
      ...reachableObjects.flatMap(object => [object.name, object.qualname, object.kind]),
      ...callers.flatMap(route => [route.method, route.path, route.operationId, route.endpoint.name, route.endpoint.docstring]),
    ].join(" ").toLocaleLowerCase();
    return {
      id,
      name: text(operation.name, implementation.name),
      title: humanize(text(operation.name, implementation.name)),
      contract,
      implementation,
      parameters,
      returnAnnotation,
      implementationDigest: text(operation.implementationDigest),
      callable: callables.get(implementation.id) || null,
      callers,
      queries: operationQueries,
      reachable,
      searchText,
    };
  }).filter(Boolean);
  if (!operations.length) throw new Error("The installed PostgreSQL gateway exposes no inspectable operations");

  const gateway = asRecord(source.gateway);
  return {
    serviceName: text(gateway.serviceName, "postgres"),
    contract: objects.get(text(gateway.contractObjectId)) || null,
    implementation: objects.get(text(gateway.implementationObjectId)) || null,
    operations,
    callables,
    queries,
    objects,
    callerCount: unique(operations.flatMap(operation => operation.callers.map(route => route.id))).length,
    analysis: asRecord(source.analysis),
  };
}
