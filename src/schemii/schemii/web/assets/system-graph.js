import { buildApiMapModel } from "./api-map.js";
import { buildDbMapModel } from "./db-map.js";
import { array, asRecord, inspectionRoutes, normalizeInspectionObjects, JOURNEY_STAGE_IDS, text, unique } from "./inspection-map.js";

function normalizeContexts(values) {
  return array(values).map(rawContext => {
    const context = asRecord(rawContext);
    return {
      kind: text(context.kind, "source"),
      label: text(context.label, "source region"),
      line: Number.isInteger(context.line) ? context.line : null,
    };
  });
}

function normalizeSignature(rawSignature, objects) {
  const signature = asRecord(rawSignature);
  return {
    available: signature.available === true,
    parameters: array(signature.parameters).map(rawParameter => {
      const parameter = asRecord(rawParameter);
      return {
        name: text(parameter.name),
        kind: text(parameter.kind),
        annotation: text(parameter.annotation, "Any"),
        required: parameter.required === true,
        objects: array(parameter.objectIds).map(value => objects.get(text(value))).filter(Boolean),
      };
    }).filter(parameter => parameter.name),
    returnAnnotation: text(signature.returnAnnotation, "Any"),
    returnObjects: array(signature.returnObjectIds).map(value => objects.get(text(value))).filter(Boolean),
  };
}

export function normalizeJourney(rawJourney, objects) {
  const journey = asRecord(rawJourney);
  const nodes = array(journey.nodes).map(rawNode => {
    const node = asRecord(rawNode);
    const object = objects.get(text(node.objectId));
    const stage = text(node.stage);
    if (!object || !JOURNEY_STAGE_IDS.includes(stage)) return null;
    const evidence = asRecord(node.evidence);
    return {
      key: text(node.key),
      object,
      parentKey: text(node.parentKey) || null,
      depth: Number.isInteger(node.depth) ? node.depth : 0,
      stage,
      role: text(node.role, "source-call"),
      provenance: text(node.provenance, "derived"),
      evidence: {
        kind: text(evidence.kind, "source-call"),
        resolution: text(evidence.resolution, "source"),
        line: Number.isInteger(evidence.line) ? evidence.line : null,
      },
    };
  }).filter(node => node?.key);
  const nodeByKey = new Map(nodes.map(node => [node.key, node]));
  const transitions = array(journey.transitions).map(rawTransition => {
    const transition = asRecord(rawTransition);
    const fromKey = text(transition.fromKey);
    const toKey = text(transition.toKey);
    return fromKey && toKey && nodeByKey.has(fromKey) && nodeByKey.has(toKey) ? {
      fromKey,
      toKey,
      fromStage: text(transition.fromStage),
      toStage: text(transition.toStage),
      provenance: text(transition.provenance, "derived"),
      evidence: asRecord(transition.evidence),
    } : null;
  }).filter(Boolean);
  return {
    status: text(journey.status, "unresolved"),
    nodes,
    nodeByKey,
    transitions,
    issues: array(journey.issues).map(issue => asRecord(issue)),
  };
}

function normalizeSystemDocument(document) {
  const source = asRecord(document);
  if (source.schemaVersion !== 1) throw new Error("The system inspection document has an unsupported schema version");
  const objects = normalizeInspectionObjects(source.objects);
  const callables = new Map();
  for (const rawCallable of array(source.callables)) {
    const callable = asRecord(rawCallable);
    const objectId = text(callable.objectId);
    const object = objects.get(objectId);
    if (!object) continue;
    callables.set(objectId, {
      object,
      signature: normalizeSignature(callable.signature, objects),
      calls: array(callable.calls).map(rawCall => {
        const call = asRecord(rawCall);
        const target = objects.get(text(call.objectId));
        if (!target) return null;
        return {
          sequence: Number.isInteger(call.sequence) ? call.sequence : 0,
          expression: text(call.expression, target.name),
          object: target,
          resolution: text(call.resolution, "source"),
          line: Number.isInteger(call.line) ? call.line : null,
          endLine: Number.isInteger(call.endLine) ? call.endLine : null,
          contexts: normalizeContexts(call.contexts),
          outcome: call.outcome === true || target.kind === "outcome",
          statusCode: Number.isInteger(call.statusCode) ? call.statusCode : null,
          code: text(call.code),
          arguments: array(call.arguments).map(rawArgument => {
            const argument = asRecord(rawArgument);
            return {
              parameter: text(argument.parameter, "argument"),
              annotation: text(argument.annotation, "Any"),
              expression: text(argument.expression, "value"),
              kind: text(argument.kind, "positional"),
            };
          }),
          targetSignature: normalizeSignature(call.targetSignature, objects),
          repeatCount: 1,
          lines: Number.isInteger(call.line) ? [call.line] : [],
        };
      }).filter(Boolean),
      truncated: callable.truncated?.calls === true,
    });
  }
  const routes = array(source.routes).map(rawRoute => {
    const route = asRecord(rawRoute);
    const endpoint = objects.get(text(route.endpointObjectId));
    if (!endpoint) return null;
    return {
      id: text(route.id),
      method: text(route.method, "get"),
      path: text(route.path),
      operationId: text(route.operationId),
      endpoint,
      dependencies: array(route.dependencies).map(rawDependency => {
        const dependency = asRecord(rawDependency);
        const object = objects.get(text(dependency.objectId));
        return object ? {
          parameterName: text(dependency.parameterName),
          object,
          useCache: dependency.useCache !== false,
          resultObjects: array(dependency.resultObjectIds).map(value => objects.get(text(value))).filter(Boolean),
        } : null;
      }).filter(Boolean),
      rootObjectIds: unique(array(route.rootObjectIds).map(value => text(value))),
      request: {
        bodyObjects: array(route.request?.bodyObjectIds).map(value => objects.get(text(value))).filter(Boolean),
        parameters: array(route.request?.parameters).map(rawParameter => {
          const parameter = asRecord(rawParameter);
          return {
            name: text(parameter.name),
            location: text(parameter.location),
            required: parameter.required === true,
          };
        }).filter(parameter => parameter.name),
      },
      response: {
        statusCode: Number.isInteger(route.response?.statusCode) ? route.response.statusCode : null,
        objects: array(route.response?.objectIds).map(value => objects.get(text(value))).filter(Boolean),
      },
      journey: route.journey ? normalizeJourney(route.journey, objects) : null,
      implementationDigest: text(route.implementationDigest),
    };
  }).filter(route => route?.id);
  const services = array(source.services).map(rawService => {
    const service = asRecord(rawService);
    const implementation = objects.get(text(service.implementationObjectId));
    if (!implementation) return null;
    return {
      id: implementation.id,
      name: text(service.name, implementation.name),
      implementation,
      contracts: array(service.contractObjectIds).map(value => objects.get(text(value))).filter(Boolean),
      methods: array(service.methodObjectIds).map(value => objects.get(text(value))).filter(Boolean),
    };
  }).filter(Boolean);
  const bindings = array(source.bindings).map(rawBinding => {
    const binding = asRecord(rawBinding);
    const owner = objects.get(text(binding.ownerObjectId));
    if (!owner) return null;
    return {
      owner,
      attribute: text(binding.attribute),
      path: text(binding.path),
      contracts: array(binding.contractObjectIds).map(value => objects.get(text(value))).filter(Boolean),
      implementations: array(binding.implementationObjectIds).map(value => objects.get(text(value))).filter(Boolean),
    };
  }).filter(Boolean);
  return { objects, callables, routes, services, bindings, analysis: asRecord(source.analysis) };
}

function mergeObjects(...maps) {
  const merged = new Map();
  for (const map of maps) {
    for (const [id, object] of map) merged.set(id, object);
  }
  return merged;
}

function componentEntries(system) {
  const candidates = new Map();
  for (const service of system.services) candidates.set(service.implementation.id, service);
  for (const binding of system.bindings) {
    for (const implementation of binding.implementations) {
      if (!candidates.has(implementation.id)) {
        candidates.set(implementation.id, {
          id: implementation.id,
          name: implementation.name,
          implementation,
          contracts: binding.contracts,
          methods: [],
        });
      }
    }
  }
  for (const component of candidates.values()) {
    if (component.methods.length) continue;
    const prefix = `${component.implementation.qualname}.`;
    component.methods = [...system.callables.values()]
      .map(callable => callable.object)
      .filter(object => object.qualname.startsWith(prefix) && !object.name.startsWith("_"));
  }
  return [...candidates.values()]
    .filter(component => component.methods.length)
    .sort((left, right) => left.implementation.name.localeCompare(right.implementation.name));
}

function databaseAttachments(database) {
  const byObjectId = new Map();
  for (const callable of database.callables.values()) {
    const queries = unique([
      ...callable.queryIds,
      ...callable.calls.flatMap(call => call.queries.map(query => query.id)),
    ]).map(queryId => database.queries.get(queryId)).filter(Boolean);
    byObjectId.set(callable.object.id, {
      queries,
      statements: callable.inlineStatements,
    });
  }
  return byObjectId;
}

export function buildSystemMapModel(
  systemDocument,
  routeDocument,
  databaseDocument,
  openapiDocument,
) {
  const system = normalizeSystemDocument(systemDocument);
  const inspection = inspectionRoutes(routeDocument);
  const api = buildApiMapModel(openapiDocument, inspection);
  const database = buildDbMapModel(databaseDocument, inspection);
  const objects = mergeObjects(system.objects, inspection.objects, database.objects);
  const apiById = new Map(api.operations.map(operation => [operation.id, operation]));
  const routes = system.routes.map(route => ({
    ...route,
    contract: apiById.get(route.id) || null,
  }));
  return {
    system,
    api,
    database,
    objects,
    routes,
    components: componentEntries(system),
    databaseAttachments: databaseAttachments(database),
  };
}
