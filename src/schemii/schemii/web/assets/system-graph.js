import { buildApiMapModel } from "./api-map.js";
import { buildDbMapModel } from "./db-map.js";
import { array, asRecord, inspectionRoutes, normalizeInspectionObjects, sourceLocation, text, unique } from "./inspection-map.js";

const JOURNEY_STAGE_IDS = ["api", "internals", "database", "response"];
const ROUTE_OWNER_GROUPS = [
  { id: "owner:common", label: "Common", description: "schemii.common", entries: [] },
  { id: "owner:schemii", label: "Schemii", description: "schemii.schemii", entries: [] },
  { id: "owner:schemoo", label: "Schemoo", description: "schemii.schemoo", entries: [] },
  { id: "owner:schemer", label: "Schemer", description: "schemii.schemer", entries: [] },
];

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

function normalizeJourney(rawJourney, objects) {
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
      journey: normalizeJourney(route.journey, objects),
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

function groupLabel(value) {
  return humanizeIdentifier(text(value).replace(/[-_]+/g, " "))
    .replace(/\bApi\b/g, "API")
    .replace(/\bAi\b/g, "AI")
    .replace(/\bOauth\b/g, "OAuth")
    .replace(/\bSql\b/g, "SQL")
    .replace(/\bPostgres\b/g, "PostgreSQL");
}

function sourceModuleArea(module, fallback) {
  const parts = text(module).split(".").filter(Boolean);
  const ownershipIndex = parts.findIndex((part, index) => (
    part === "common" || (part === "schemii" && index > 0)
  ));
  const area = ownershipIndex >= 0 ? parts[ownershipIndex + 1] : parts.at(-2);
  const source = text(area, fallback);
  return {
    id: source.toLocaleLowerCase().replace(/[^a-z0-9]+/g, "-").replace(/^-|-$/g, "") || "other",
    label: groupLabel(source),
    description: text(module),
  };
}

function routeOwnership(route) {
  const ownerIds = new Set(ROUTE_OWNER_GROUPS.map(group => group.id.replace("owner:", "")));
  const moduleParts = text(route.endpoint.module).split(".").filter(Boolean);
  let owner = ownerIds.has(moduleParts[1]) ? moduleParts[1] : "";
  if (!owner) {
    const pathOwner = route.path.match(/^\/api\/v1\/(schemii|schemoo|schemer)(?:\/|$)/)?.[1];
    owner = pathOwner || "common";
  }
  const group = ROUTE_OWNER_GROUPS.find(candidate => candidate.id === `owner:${owner}`)
    || ROUTE_OWNER_GROUPS[0];
  return {
    id: group.id,
    label: group.label,
    description: group.description,
  };
}

function routeFeature(route, owner) {
  const tag = array(route.contract?.tags)
    .map(value => text(value).toLocaleLowerCase())
    .find(value => value && !["ungrouped", owner].includes(value));
  if (tag) {
    const normalized = tag
      .replace(new RegExp(`^${owner}-`), "")
      .replace(/-planned$/, "");
    if (normalized) return groupLabel(normalized);
  }
  const area = sourceModuleArea(route.endpoint.module, "routes");
  return area.id === owner ? "Routes" : area.label;
}

function sourceEntryGroup(object, fallback) {
  const area = sourceModuleArea(object.module, fallback);
  return { ...area, id: `module:${area.id}` };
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

export function createMapController(readSnapshot, display) {
  let fingerprint;
  let model;
  const catalogs = new Map();
  return {
    get loaded() { return Boolean(model); },

    entries(lens) {
      // Journeys and API routes use the same catalog within this snapshot.
      const key = lens === "e2e" ? "api" : lens;
      if (!catalogs.has(key)) catalogs.set(key, entriesForLens(model, lens));
      return catalogs.get(key);
    },

    async refresh(signal) {
      const validator = fingerprint && `W/"${fingerprint}"`;
      let snapshot;
      try {
        snapshot = await readSnapshot(validator, signal);
      } catch (error) {
        // The shared JSON client reports non-2xx responses, including 304.
        if (validator && error.status === 304) return;
        throw error;
      }
      if (signal.aborted) return;
      if (snapshot?.schemaVersion !== 1 || snapshot.generation !== "application-startup" ||
          typeof snapshot.snapshotId !== "string" || !/^[a-f0-9]{64}$/.test(snapshot.snapshotId)) {
        throw new Error("The server returned an unsupported inspection snapshot.");
      }
      if (snapshot.snapshotId === fingerprint) return;
      const { system, routes, database, openapi } = snapshot.documents;
      model = buildSystemMapModel(system, routes, database, openapi);
      // Never reuse the old validator if rendering a new model fails.
      fingerprint = undefined;
      catalogs.clear();
      display(model);
      fingerprint = snapshot.snapshotId;
    },
  };
}

export function entriesForLens(model, lens) {
  if (lens === "database") {
    return model.database.operations.map(operation => {
      const group = sourceEntryGroup(operation.implementation, "database");
      const labels = [operation.title, group.label, operation.implementation.module].join(" ");
      return {
        id: operation.id,
        type: "database",
        title: operation.title,
        subtitle: operation.implementation.qualname,
        searchText: `${labels.toLocaleLowerCase()} ${operation.searchText}`,
        roots: [operation.implementation.id],
        operation,
        groupId: group.id,
        groupLabel: group.label,
        groupDescription: group.description,
      };
    });
  }
  if (lens === "internals") {
    return model.components.map(component => {
      const group = sourceEntryGroup(component.implementation, component.implementation.kind);
      const entry = {
        id: component.id,
        type: "component",
        title: component.implementation.name,
        subtitle: component.contracts.map(contract => contract.name).join(" · ") || component.implementation.kind,
        roots: component.methods.map(method => method.id),
        component,
        groupId: group.id,
        groupLabel: group.label,
        groupDescription: group.description,
      };
      entry.searchText = entrySearchText(entry);
      return entry;
    });
  }
  return model.routes.map(route => {
    const group = routeOwnership(route);
    const owner = group.id.replace("owner:", "");
    const entry = {
      id: route.id,
      type: "route",
      title: route.contract?.summary || humanizeIdentifier(route.endpoint.name),
      subtitle: `${route.method.toUpperCase()} ${route.path}`,
      path: route.path,
      method: route.method,
      lifecycle: route.contract?.lifecycle || "implemented",
      roots: route.rootObjectIds,
      route,
      groupId: group.id,
      groupLabel: group.label,
      groupDescription: group.description,
      featureLabel: routeFeature(route, owner),
    };
    entry.searchText = entrySearchText(entry);
    return entry;
  });
}

function entrySearchText(entry) {
  if (entry.type === "route") {
    return [
      entry.id,
      entry.title,
      entry.subtitle,
      entry.method,
      entry.path,
      entry.lifecycle,
      entry.groupLabel,
      entry.featureLabel,
      entry.route.operationId,
      entry.route.endpoint.name,
      entry.route.endpoint.qualname,
      entry.route.endpoint.module,
      entry.route.endpoint.docstring,
      ...array(entry.route.contract?.tags),
      ...array(entry.route.contract?.schemas),
    ].filter(Boolean).join(" ").toLocaleLowerCase();
  }
  if (entry.type === "component") {
    return [
      entry.id,
      entry.title,
      entry.subtitle,
      entry.groupLabel,
      entry.component.implementation.qualname,
      entry.component.implementation.module,
      ...entry.component.contracts.flatMap(contract => [contract.name, contract.qualname]),
      ...entry.component.methods.flatMap(method => [method.name, method.qualname, method.docstring]),
    ].filter(Boolean).join(" ").toLocaleLowerCase();
  }
  return entry.searchText;
}

export function buildEntryCatalog(entries, {
  query = "",
  groupId = "all",
  includeEmptyRouteOwners = false,
} = {}) {
  const allGroups = new Map();
  if (includeEmptyRouteOwners) {
    for (const group of ROUTE_OWNER_GROUPS) {
      allGroups.set(group.id, { ...group, entries: [] });
    }
  }
  for (const entry of entries) {
    if (!allGroups.has(entry.groupId)) {
      allGroups.set(entry.groupId, {
        id: entry.groupId,
        label: entry.groupLabel,
        description: entry.groupDescription,
        entries: [],
      });
    }
    allGroups.get(entry.groupId).entries.push(entry);
  }
  const ownerOrder = new Map(ROUTE_OWNER_GROUPS.map((group, index) => [group.id, index]));
  const availableGroups = [...allGroups.values()].sort((left, right) => {
    const leftOrder = ownerOrder.get(left.id);
    const rightOrder = ownerOrder.get(right.id);
    if (leftOrder !== undefined || rightOrder !== undefined) {
      return (leftOrder ?? ROUTE_OWNER_GROUPS.length) - (rightOrder ?? ROUTE_OWNER_GROUPS.length);
    }
    return left.label.localeCompare(right.label);
  });
  const normalizedQuery = text(query).toLocaleLowerCase();
  const groups = availableGroups.map(group => ({
    ...group,
    entries: group.entries.filter(entry => (
      (groupId === "all" || group.id === groupId)
      && (!normalizedQuery || entry.searchText.includes(normalizedQuery))
    )),
  })).filter(group => group.entries.length);
  return {
    groups,
    availableGroups,
    totalCount: entries.length,
    visibleCount: groups.reduce((count, group) => count + group.entries.length, 0),
  };
}

export function routeFeatureGroups(entries) {
  const groups = new Map();
  for (const entry of entries) {
    const label = text(entry.featureLabel, "Other");
    if (!groups.has(label)) groups.set(label, []);
    groups.get(label).push(entry);
  }
  return [...groups.entries()].map(([label, featureEntries]) => ({
    id: label.toLocaleLowerCase().replace(/[^a-z0-9]+/g, "-").replace(/^-|-$/g, "") || "other",
    label,
    entries: featureEntries,
  }));
}

function sqlNodes(model, objectId, parentNode, depth, order) {
  const attachment = model.databaseAttachments.get(objectId);
  if (!attachment) return [];
  const queries = attachment.queries.map(query => ({
    key: `query:${parentNode.key}:${query.id}`,
    kind: "query",
    query,
    object: null,
    callerObject: parentNode.object,
    parentKey: parentNode.key,
    depth,
    order: order + query.name,
    call: {
      expression: query.name,
      line: query.location.definitionLine,
      contexts: [],
      resolution: "static-query-constant",
    },
    journey: {
      stage: "database",
      role: "sql-statement",
      provenance: "derived",
      evidence: { kind: "referenced-static-query", resolution: "source", line: query.location.definitionLine },
    },
  }));
  const statements = attachment.statements.map(statement => ({
    key: `statement:${parentNode.key}:${objectId}:${statement.id}`,
    kind: "query",
    query: {
      id: statement.id,
      name: statement.statement,
      marker: "transaction",
      statement: statement.statement,
      placeholderCount: 0,
      catalogObjects: [],
      location: { path: parentNode.object.location.path, definitionLine: statement.line },
      sql: statement.expression,
      truncated: statement.truncated,
    },
    object: null,
    callerObject: parentNode.object,
    parentKey: parentNode.key,
    depth,
    order: order + statement.id,
    call: {
      expression: statement.expression,
      line: statement.line,
      contexts: [{ kind: "transaction", label: statement.statement, line: statement.line }],
      resolution: "inline-sql",
    },
    journey: {
      stage: "database",
      role: "sql-statement",
      provenance: "derived",
      evidence: { kind: "inline-sql-literal", resolution: "source", line: statement.line },
    },
  }));
  return [...queries, ...statements];
}

function nodeSearchText(node) {
  const values = node.query
    ? [node.query.name, node.query.marker, node.query.statement, node.query.sql, ...node.query.catalogObjects]
    : [node.object?.name, node.object?.qualname, node.object?.kind, node.object?.module, node.object?.docstring, node.object?.location?.path];
  values.push(node.call?.expression, node.call?.resolution);
  values.push(...array(node.call?.contexts).flatMap(context => [context.kind, context.label]));
  return values.filter(Boolean).join(" ");
}

export function buildVisibleFlow(model, {
  entry,
  lens = "e2e",
  depth = 3,
  showOutcomes = false,
  query = "",
  rootObjectId = null,
} = {}) {
  if (!entry) return { nodes: [], edgeCount: 0, sqlCount: 0, truncated: false };
  const maximumDepth = lens === "api" ? 1 : depth === "all" ? 10 : Number(depth);
  const roots = rootObjectId ? [rootObjectId] : entry.roots;
  const nodes = [];
  const queued = roots.map((objectId, index) => ({ objectId, depth: 0, parentKey: null, callerObject: null, call: null, order: `${index}` }));
  const expanded = new Set();
  // Enqueue children on the same array to visit each level in source order.
  for (const item of queued) {
    const object = model.objects.get(item.objectId);
    if (!object) continue;
    const key = item.parentKey ? `${item.parentKey}>${item.order}:${object.id}` : `root:${item.order}:${object.id}`;
    const node = {
      key,
      kind: object.kind,
      object,
      query: null,
      parentKey: item.parentKey,
      depth: item.depth,
      order: item.order,
      call: item.call,
      callerObject: item.callerObject,
      journey: entry.type === "route" ? entry.route.journey.nodeByKey.get(key) || null : null,
    };
    nodes.push(node);
    const alreadyExpanded = expanded.has(object.id);
    if (!alreadyExpanded && lens !== "api") {
      const attached = sqlNodes(model, object.id, node, item.depth + 1, `${item.order}.sql.`);
      nodes.push(...attached);
    }
    if (item.depth >= maximumDepth || alreadyExpanded) continue;
    expanded.add(object.id);
    const callable = model.system.callables.get(object.id);
    if (!callable) continue;
    const groupedCalls = [];
    const callsByTargetAndContext = new Map();
    for (const call of callable.calls) {
      const outcomePath = call.outcome || call.contexts.some(
        context => context.kind === "except" || context.kind === "raise",
      );
      if (!showOutcomes && outcomePath) continue;
      const contextKey = call.contexts.map(context => `${context.kind}:${context.label}`).join("|");
      const groupKey = `${call.object.id}|${contextKey}`;
      const previous = callsByTargetAndContext.get(groupKey);
      if (previous) {
        previous.repeatCount += 1;
        if (Number.isInteger(call.line)) previous.lines.push(call.line);
        continue;
      }
      const grouped = { ...call, lines: [...call.lines] };
      groupedCalls.push(grouped);
      callsByTargetAndContext.set(groupKey, grouped);
    }
    for (const call of groupedCalls) {
      queued.push({
        objectId: call.object.id,
        depth: item.depth + 1,
        parentKey: key,
        callerObject: object,
        call,
        order: `${item.order}.${String(call.sequence).padStart(3, "0")}`,
      });
    }
  }
  nodes.sort((left, right) => left.order.localeCompare(right.order));
  const truncated = nodes.some(node => node.object && model.system.callables.get(node.object.id)?.truncated);
  return scopedFlow(nodes, query, truncated);
}

// Keep the path to each hit, stopping at the current boundary.
function withAncestors(items, byKey, matches) {
  const kept = new Set();
  for (const item of items) {
    if (!matches(item)) continue;
    let current = item;
    while (current && !kept.has(current)) {
      kept.add(current);
      current = byKey.get(current.parentKey);
    }
  }
  return items.filter(item => kept.has(item));
}

function scopedFlow(all, query, truncated) {
  const term = text(query).toLocaleLowerCase();
  const visible = term ? withAncestors(all, new Map(all.map(node => [node.key, node])),
    node => nodeSearchText(node).toLocaleLowerCase().includes(term)) : all;
  const depths = new Map();
  const nodes = visible.map(node => {
    const parentKey = depths.has(node.parentKey) ? node.parentKey : null;
    const depth = parentKey ? depths.get(parentKey) + 1 : 0;
    depths.set(node.key, depth);
    return { ...node, parentKey, depth };
  });
  return {
    nodes,
    edgeCount: nodes.filter(node => node.parentKey).length,
    sqlCount: nodes.filter(node => node.query).length,
    truncated,
  };
}

function humanizeIdentifier(value) {
  return text(value, "Source step")
    .replace(/^_+/, "")
    .replaceAll("_", " ")
    .replace(/([a-z0-9])([A-Z])/g, "$1 $2")
    .replace(/([A-Z]+)([A-Z][a-z])/g, "$1 $2")
    .replace(/\s+/g, " ")
    .trim()
    .replace(/^./, character => character.toUpperCase());
}

function responseLabel(response) {
  const schemas = array(response.schemas);
  return `${response.status}${schemas.length ? ` · ${schemas.join(" · ")}` : ""}`;
}

function sourceOutcome(node) {
  return {
    id: node.object?.id || node.key,
    name: node.object?.name || "Error outcome",
    status: node.call?.statusCode || null,
    code: text(node.call?.code),
    label: [node.call?.statusCode, text(node.call?.code) || humanizeIdentifier(node.object?.name)].filter(Boolean).join(" · "),
    node,
  };
}

function journeyStageCopy(id, nodes, entry, responses) {
  if (id === "api") {
    const requestSchemas = unique([
      ...entry.route.request.bodyObjects.map(object => object.name),
      ...array(entry.route.contract?.request?.schemas),
    ]);
    const dependencyCopy = entry.route.dependencies.map(dependency => {
      const results = dependency.resultObjects.map(object => object.name);
      return `${dependency.object.qualname} → ${results.join(" · ") || "Any"}`;
    }).join(" · ");
    return {
      label: "API",
      eyebrow: "Request boundary",
      title: `${entry.method.toUpperCase()} ${entry.path}`,
      summary: [
        dependencyCopy,
        requestSchemas.length ? `application/json → ${requestSchemas.join(" · ")}` : "",
        entry.route.endpoint.qualname,
      ].filter(Boolean).join(" → ") || `${entry.method.toUpperCase()} ${entry.path}`,
    };
  }
  if (id === "internals") {
    const owned = nodes.filter(node => node.journey?.role === "application-call");
    const main = owned[0];
    const named = unique(nodes
      .filter(node => node.journey?.role === "application-call")
      .map(node => node.object.qualname))
      .slice(0, 3);
    return {
      label: "Internals",
      eyebrow: "Application logic",
      title: main ? main.object.qualname : "No internal source calls",
      summary: named.join(" → ") || `${nodes.length} source-derived internal step${nodes.length === 1 ? "" : "s"}`,
    };
  }
  if (id === "database") {
    const gateway = nodes.find(node => node.journey?.role === "database-call");
    const sqlCount = nodes.filter(node => node.query).length;
    return {
      label: "DB interface",
      eyebrow: "Data boundary",
      title: gateway ? gateway.object.qualname : "No target database call found",
      summary: gateway
        ? `${gateway.object.qualname}${sqlCount ? ` · ${sqlCount} SQL statement${sqlCount === 1 ? "" : "s"}` : " · database interface"}`
        : "No provider call appears in the inspected source for this request.",
    };
  }
  const success = responses.success.map(responseLabel);
  const errors = responses.sourceErrors.map(outcome => outcome.label);
  return {
    label: "Response",
    eyebrow: "Return boundary",
    title: [...success, ...errors].join(" · ") || `${entry.route.response.statusCode || "HTTP"}`,
    summary: `${entry.route.endpoint.qualname} → ${[...success, ...errors].join(" · ") || "response"}`,
  };
}

export function signatureFlow(signature) {
  const inputs = array(signature?.parameters)
    .map(parameter => `${parameter.name}: ${parameter.annotation}`)
    .join(", ") || "∅";
  return `${inputs} → ${text(signature?.returnAnnotation, "Any")}`;
}

function callableEvidenceDescription(object, signature) {
  const location = sourceLocation(object);
  return `${object.qualname} at ${location}: ${signatureFlow(signature)}.`;
}

function contractEvidenceDescription(entry, requestObjects, parameters, requestContract) {
  const mediaType = array(entry.route.contract?.request?.content)[0]?.mediaType || "application/json";
  const models = unique(requestObjects.map(object => object.name));
  const requiredFields = unique(requestObjects.flatMap(object => (
    array(object.dataShape?.fields).filter(field => field.required).map(field => `${object.name}.${field.name}`)
  )));
  const transport = parameters.length ? parameters.join(" · ") : "no path, query, header, or cookie parameters";
  const contractType = models.join(" · ") || text(requestContract?.type, "HTTP inputs");
  return `${entry.method.toUpperCase()} ${entry.path}: ${mediaType} → ${contractType}; ${transport}${requiredFields.length ? `; required fields ${requiredFields.join(" · ")}` : ""}.`;
}

export function buildJourneyOverview(model, entry) {
  if (!entry || entry.type !== "route") return null;
  const flow = buildVisibleFlow(model, {
    entry,
    lens: "e2e",
    depth: "all",
    showOutcomes: true,
  });
  const phases = new Map();
  const grouped = new Map(JOURNEY_STAGE_IDS.map(id => [id, []]));
  const issues = [...entry.route.journey.issues];
  for (const node of flow.nodes) {
    let phase = node.journey?.stage;
    if (!JOURNEY_STAGE_IDS.includes(phase)) {
      phase = node.parentKey ? phases.get(node.parentKey) : "api";
      issues.push({ kind: "missing-journey-classification", nodeKey: node.key });
    }
    phases.set(node.key, phase);
    grouped.get(phase).push(node);
  }
  const contractResponses = array(entry.route.contract?.responses);
  const responseNodes = grouped.get("response");
  const mappedResponseNodes = responseNodes.filter(node => node.call?.statusCode || node.call?.code);
  const responseCandidates = mappedResponseNodes.length ? mappedResponseNodes : responseNodes;
  const sourceErrors = responseCandidates.map(sourceOutcome);
  const responses = {
    success: contractResponses.filter(response => /^[23]/.test(response.status)),
    sourceErrors,
    documentedErrors: contractResponses.filter(response => !/^[23]/.test(response.status)),
  };
  const stages = JOURNEY_STAGE_IDS.map(id => ({
    id,
    nodes: grouped.get(id),
    ...journeyStageCopy(id, grouped.get(id), entry, responses),
  }));
  const flowKeys = new Set(flow.nodes.map(node => node.key));
  const transitions = entry.route.journey.transitions.filter(
    transition => flowKeys.has(transition.fromKey) && flowKeys.has(transition.toKey),
  );
  return {
    scope: "request",
    flow,
    stages,
    responses,
    transitions,
    issues,
  };
}

function focusedStageCopy(entry, lens, flow) {
  if (lens === "internals") {
    const methods = entry.component.methods.map(method => method.name);
    return {
      id: "internals",
      label: "Internals",
      eyebrow: "Installed component",
      title: entry.component.implementation.qualname,
      summary: methods.length
        ? `${methods.length} public method${methods.length === 1 ? "" : "s"} · ${methods.join(" · ")}`
        : entry.component.implementation.kind,
      nodes: flow.nodes,
    };
  }
  const operation = entry.operation;
  const parameters = operation.parameters
    .map(parameter => `${parameter.name}: ${parameter.annotation}`)
    .join(", ") || "∅";
  return {
    id: "database",
    label: "DB interface",
    eyebrow: "Gateway operation",
    title: entry.title,
    summary: `${operation.contract.qualname} → ${operation.implementation.qualname}; ${parameters} → ${operation.returnAnnotation}`,
    nodes: flow.nodes,
  };
}

export function buildFocusedJourneyOverview(model, entry, lens) {
  if (!entry || !["api", "internals", "database"].includes(lens)) return null;
  if (lens === "api") {
    if (entry.type !== "route") return null;
    const requestOverview = buildJourneyOverview(model, entry);
    const stage = requestOverview?.stages.find(candidate => candidate.id === "api");
    if (!requestOverview || !stage) return null;
    return {
      ...requestOverview,
      scope: "focused",
      stages: [stage],
    };
  }
  if ((lens === "internals" && entry.type !== "component") || (lens === "database" && entry.type !== "database")) {
    return null;
  }
  const flow = buildVisibleFlow(model, {
    entry,
    lens,
    depth: "all",
    showOutcomes: true,
  });
  const stage = focusedStageCopy(entry, lens, flow);
  return {
    scope: "focused",
    flow,
    stages: [stage],
    responses: { success: [], sourceErrors: [], documentedErrors: [] },
    transitions: [],
    issues: [],
  };
}

export function buildSelectedJourneyOverview(model, entry, lens) {
  return lens === "e2e"
    ? buildJourneyOverview(model, entry)
    : buildFocusedJourneyOverview(model, entry, lens);
}

export function buildApiJourneySteps(model, entry, overview) {
  if (!entry || entry.type !== "route" || !overview) return [];
  const apiNodes = overview.stages.find(stage => stage.id === "api")?.nodes || [];
  const handoff = overview.transitions.find(
    transition => transition.fromStage === "api" && ["internals", "database"].includes(transition.toStage),
  );
  const handoffFrom = handoff ? overview.flow.nodes.find(node => node.key === handoff.fromKey) : null;
  const handoffTo = handoff ? overview.flow.nodes.find(node => node.key === handoff.toKey) : null;
  const steps = [];
  for (const dependency of entry.route.dependencies) {
    const node = apiNodes.find(candidate => candidate.object?.id === dependency.object.id);
    const resultIds = new Set(dependency.resultObjects.map(object => object.id));
    const transformationNode = node ? apiNodes.find(candidate => (
      candidate.parentKey === node.key && resultIds.has(candidate.object?.id)
    )) : null;
    const signature = model.system.callables.get(dependency.object.id)?.signature || null;
    const returnedNames = dependency.resultObjects.map(object => object.name);
    const resultLabel = returnedNames.join(" · ") || "request dependency";
    const title = `Resolve ${resultLabel}`;
    steps.push({
      id: `dependency:${dependency.object.id}`,
      kind: "dependency",
      eyebrow: "Before the handler",
      title,
      summary: returnedNames.length
        ? `${dependency.object.qualname} → ${returnedNames.join(" · ")}`
        : signatureFlow(signature),
      explanation: callableEvidenceDescription(dependency.object, signature),
      evidence: [node, ...dependency.resultObjects.map(object => ({
        key: `dependency-result:${object.id}`,
        kind: object.kind,
        object,
        query: null,
        call: null,
      }))].filter(Boolean),
      dataFlow: {
        signature,
        outputObjects: dependency.resultObjects,
        transformationNode,
        transformationText: signatureFlow(signature),
        transformationLabel: sourceLocation(dependency.object),
      },
    });
  }
  const contract = entry.route.contract;
  const requestObjects = unique([
    ...entry.route.request.bodyObjects,
    ...array(contract?.story?.requestObjects),
  ].map(object => object.id)).map(id => model.objects.get(id)).filter(Boolean);
  const requestSchemas = unique([
    ...entry.route.request.bodyObjects.map(object => object.name),
    ...array(contract?.request?.schemas),
  ]);
  const parameters = entry.route.request.parameters.map(parameter => `${parameter.location}:${parameter.name}`);
  if (requestSchemas.length || requestObjects.length || parameters.length) {
    const bodyLabel = unique([...requestSchemas, ...requestObjects.map(object => object.name)]).join(" · ");
    const requestContract = array(contract?.request?.content)[0]?.contract || null;
    steps.push({
      id: `contract:${entry.id}`,
      kind: "contract",
      eyebrow: "Request contract",
      title: requestSchemas.length || requestObjects.length ? "Validate the request body" : "Validate request inputs",
      summary: bodyLabel
        ? `${array(contract?.request?.content)[0]?.mediaType || "application/json"} → ${bodyLabel}`
        : parameters.join(" · "),
      explanation: contractEvidenceDescription(entry, requestObjects, parameters, requestContract),
      evidence: requestObjects.map(object => ({
        key: `contract:${object.id}`,
        kind: object.kind,
        object,
        query: null,
        call: null,
      })),
      dataFlow: {
        signature: {
          available: true,
          parameters: [{
            name: "requestBody",
            annotation: bodyLabel || "HTTP parameters",
            required: contract?.request?.required === true,
            objects: requestObjects,
          }],
          returnAnnotation: bodyLabel || "validated request values",
          returnObjects: requestObjects,
        },
        inputContract: requestContract,
        outputObjects: requestObjects,
        transformationNode: null,
        transformationText: `${entry.method.toUpperCase()} ${entry.path}\n${array(contract?.request?.content)[0]?.mediaType || "application/json"} → ${bodyLabel || parameters.join(" · ")}`,
        transformationLabel: "Registered request contract",
      },
    });
  }
  const handlerNode = apiNodes.find(node => node.object?.id === entry.route.endpoint.id);
  const handlerSignature = model.system.callables.get(entry.route.endpoint.id)?.signature || null;
  const dependencyByParameter = new Map(entry.route.dependencies.map(dependency => [dependency.parameterName, dependency]));
  const transportByParameter = new Map(entry.route.request.parameters.map(parameter => [parameter.name, parameter]));
  const requestObjectIds = new Set(requestObjects.map(object => object.id));
  const handlerArguments = array(handlerSignature?.parameters).map(parameter => {
    const dependency = dependencyByParameter.get(parameter.name);
    const transport = transportByParameter.get(parameter.name);
    const bodyObjects = parameter.objects.filter(object => requestObjectIds.has(object.id));
    return {
      parameter: parameter.name,
      annotation: parameter.annotation,
      expression: dependency
        ? `resolved ${dependency.resultObjects.map(object => object.name).join(" · ") || dependency.object.name}`
          : bodyObjects.length ? `validated ${bodyObjects.map(object => object.name).join(" · ")}`
            : transport ? `${transport.location} parameter ${transport.name}`
            : `${parameter.kind || "registered"} ${parameter.annotation}`,
      kind: "framework",
    };
  });
  const successContract = array(contract?.responses)
    .find(response => /^[23]/.test(response.status))?.content?.[0]?.contract || null;
  steps.push({
    id: `handler:${entry.route.endpoint.id}`,
    kind: "handler",
    eyebrow: "Registered route",
    title: "Run the route handler",
    summary: `${entry.method.toUpperCase()} ${entry.path} → ${entry.route.endpoint.qualname}`,
    explanation: `${entry.method.toUpperCase()} ${entry.path} → ${callableEvidenceDescription(entry.route.endpoint, handlerSignature)}`,
    evidence: [handlerNode].filter(Boolean),
    dataFlow: {
      signature: handlerSignature,
      argumentsPassed: handlerArguments,
      inputObjects: uniqueObjects([
        ...requestObjects,
        ...entry.route.dependencies.flatMap(dependency => dependency.resultObjects),
      ]),
      outputContract: successContract,
      transformationNode: handoffTo,
    },
  });
  if (handoffTo) {
    const nextLabel = handoff.toStage === "database" ? "database interface" : "application logic";
    steps.push({
      id: `handoff:${handoffTo.object.id}`,
      kind: "handoff",
      eyebrow: "Ownership handoff",
      title: `Hand off to ${nextLabel}`,
      summary: `${handoffFrom?.object?.qualname || entry.route.endpoint.qualname} → ${handoffTo.object.qualname}`,
      explanation: sourceEvidenceDescription(handoffTo, nodeSignature(model, handoffTo)),
      evidence: [handoffTo],
      nextStage: handoff.toStage,
      dataFlow: {
        signature: nodeSignature(model, handoffTo),
        argumentsPassed: handoffTo.call?.arguments || [],
        transformationNode: handoffTo,
      },
    });
  }
  return steps;
}

function sourceStepKind(node, stageId) {
  if (node.query) return "query";
  if (node.call?.outcome || node.object?.kind === "outcome") return "outcome";
  if (["model", "class"].includes(node.object?.kind)) return "value";
  if (node.object?.kind?.includes("repository")) return "repository";
  if (stageId === "database" || node.object?.kind?.includes("gateway")) return "database";
  return "application";
}

function sourceStepEyebrow(node, stageId) {
  const kind = sourceStepKind(node, stageId);
  if (kind === "query") return `${text(node.query?.statement, "SQL")} statement`;
  if (kind === "outcome") return "Mapped error path";
  if (kind === "value") return "Typed value";
  if (kind === "repository") return "Repository operation";
  if (kind === "database") return node.journey?.role === "database-call" ? "Database boundary" : "Database implementation";
  return node.journey?.role === "application-call" ? "Application boundary" : "Internal implementation";
}

function sourceStepTitle(node, stageId) {
  if (node.query) {
    const staticName = node.query.name.replace(/_QUERY$/i, "");
    if (staticName.toLocaleUpperCase() !== text(node.query.statement).toLocaleUpperCase()) {
      return `Run ${humanizeIdentifier(staticName.toLocaleLowerCase())} query`;
    }
    const setting = node.query.sql.match(/\bSET\s+LOCAL\s+([a-z_][a-z0-9_]*)/i)?.[1];
    if (setting) return `Set ${humanizeIdentifier(setting)}`;
    if (/\bBEGIN\s+TRANSACTION\b/i.test(node.query.sql)) return "Begin transaction";
    return `Run ${text(node.query.statement, "SQL")} statement`;
  }
  if (node.call?.outcome || node.object?.kind === "outcome") {
    return [
      node.call?.statusCode ? `Return ${node.call.statusCode}` : "Raise",
      text(node.call?.code) ? humanizeIdentifier(node.call.code) : humanizeIdentifier(node.object?.name),
    ].filter(Boolean).join(" · ");
  }
  if (["model", "class"].includes(node.object?.kind)) return `Build ${humanizeIdentifier(node.object.name)}`;
  const action = humanizeIdentifier(node.object?.name || "source step");
  const parts = text(node.object?.qualname).split(".");
  const owner = parts.length > 1 ? humanizeIdentifier(parts.at(-2)) : "";
  if (!owner) return action;
  const connector = stageId === "database" || node.object?.kind?.includes("gateway") ? "through" : "in";
  return `${action} ${connector} ${owner}`;
}

function sourceStepSummary(model, node) {
  if (node.query) {
    const inputs = node.query.placeholderCount
      ? `${node.query.placeholderCount} bound parameter${node.query.placeholderCount === 1 ? "" : "s"}`
      : "No bound parameters";
    const outputs = array(node.query.resultColumns);
    const result = outputs.length
      ? outputs.join(" · ")
      : ["SELECT", "SHOW", "WITH"].includes(node.query.statement) ? "SQL result" : "No returned rows";
    return `${inputs} → ${result}`;
  }
  const mappings = array(node.call?.arguments).slice(0, 3)
    .map(argument => `${argument.parameter} ← ${argument.expression}`);
  if (mappings.length) {
    const hidden = node.call.arguments.length - mappings.length;
    return `${mappings.join(" · ")}${hidden > 0 ? ` · +${hidden} more` : ""}`;
  }
  const signature = nodeSignature(model, node);
  const inputs = array(signature?.parameters).map(parameter => parameter.name);
  return `${inputs.length ? inputs.join(" · ") : "No parameters"} → ${text(signature?.returnAnnotation, node.object?.name || "result")}`;
}

function dataFlowForNode(model, node, overrides = {}) {
  const queryOutputObjects = node.query ? queryResultObjects(node.query) : [];
  const signature = node.query ? {
    available: true,
    parameters: node.query.placeholderCount ? [{
      name: "parameters",
      annotation: `tuple[${node.query.placeholderCount}]`,
      required: true,
      objects: [],
    }] : [],
    returnAnnotation: queryOutputObjects.length ? "list[SQL row]" : "SQL result",
    returnObjects: [],
  } : nodeSignature(model, node);
  const argumentsPassed = node.query?.placeholderCount ? [{
    parameter: "parameters",
    annotation: `tuple[${node.query.placeholderCount}]`,
    expression: `${node.query.placeholderCount} bound placeholder${node.query.placeholderCount === 1 ? "" : "s"}`,
  }] : node.call?.arguments || [];
  return {
    signature,
    argumentsPassed,
    outputObjects: queryOutputObjects,
    transformationNode: node,
    ...overrides,
  };
}

export function sourceNarrativeStep(model, node, stageId) {
  const signature = nodeSignature(model, node);
  return {
    id: `${stageId}:${node.key}`,
    key: node.key,
    parentKey: node.parentKey,
    depth: node.depth,
    kind: sourceStepKind(node, stageId),
    eyebrow: sourceStepEyebrow(node, stageId),
    title: sourceStepTitle(node, stageId),
    summary: sourceStepSummary(model, node),
    explanation: sourceEvidenceDescription(node, signature),
    evidence: [node],
    dataFlow: dataFlowForNode(model, node),
  };
}

function matchingContractResponse(entry, status) {
  return array(entry.route.contract?.responses)
    .find(response => response.status === String(status)) || null;
}

function returnedHandlerCall(entry, overview) {
  const handler = overview.flow.nodes.find(node => node.object?.id === entry.route.endpoint.id);
  if (!handler) return null;
  const boundary = overview.transitions.find(transition => (
    transition.fromKey === handler.key
    && transition.fromStage === "api"
    && ["internals", "database"].includes(transition.toStage)
  ));
  if (boundary) {
    const target = overview.flow.nodes.find(node => node.key === boundary.toKey);
    if (target) return target;
  }
  return overview.flow.nodes.find(node => (
    node.parentKey === handler.key
    && array(node.call?.contexts).some(context => context.kind === "return")
  )) || null;
}

function buildResponseJourneySteps(model, entry, overview) {
  const steps = [];
  const handlerSignature = model.system.callables.get(entry.route.endpoint.id)?.signature || null;
  const responseObjects = uniqueObjects([
    ...entry.route.response.objects,
    ...array(entry.route.contract?.story?.responseObjects),
  ]);
  const transformationNode = returnedHandlerCall(entry, overview);
  for (const response of overview.responses.success) {
    const content = array(response.content)[0] || null;
    const resultType = text(handlerSignature?.returnAnnotation, responseObjects[0]?.name || "handler result");
    steps.push({
      id: `response:success:${response.status}`,
      kind: "success",
      eyebrow: "Successful response",
      title: `Return HTTP ${response.status}`,
      summary: `${resultType} → ${array(response.schemas).join(" · ") || content?.mediaType || "response body"}`,
      explanation: `${entry.route.endpoint.qualname} returns ${resultType}; ${entry.method.toUpperCase()} ${entry.path} declares HTTP ${response.status}${content?.mediaType ? ` ${content.mediaType}` : ""}${array(response.schemas).length ? ` as ${array(response.schemas).join(" · ")}` : ""}.`,
      evidence: [transformationNode].filter(Boolean),
      dataFlow: {
        signature: {
          available: true,
          parameters: [{
            name: "handlerResult",
            annotation: resultType,
            required: true,
            objects: responseObjects,
          }],
          returnAnnotation: `HTTP ${response.status}`,
          returnObjects: responseObjects,
        },
        argumentsPassed: [{
          parameter: "handlerResult",
          annotation: resultType,
          expression: `returned by ${entry.route.endpoint.name}`,
          kind: "framework",
        }],
        inputObjects: responseObjects,
        outputContract: content?.contract || null,
        outputObjects: responseObjects,
        transformationNode,
      },
    });
  }
  for (const outcome of overview.responses.sourceErrors) {
    const response = matchingContractResponse(entry, outcome.status);
    const content = array(response?.content)[0] || null;
    const originalSignature = nodeSignature(model, outcome.node);
    steps.push({
      id: `response:error:${outcome.node.key}`,
      kind: "outcome",
      eyebrow: "Mapped error path",
      title: [outcome.status ? `Return HTTP ${outcome.status}` : "Raise error", text(outcome.code) ? humanizeIdentifier(outcome.code) : humanizeIdentifier(outcome.name)].join(" · "),
      summary: sourceStepSummary(model, outcome.node),
      explanation: sourceEvidenceDescription(outcome.node, originalSignature),
      evidence: [outcome.node],
      dataFlow: dataFlowForNode(model, outcome.node, {
        signature: {
          ...originalSignature,
          returnAnnotation: outcome.status ? `HTTP ${outcome.status}` : text(originalSignature?.returnAnnotation, "Error response"),
          returnObjects: [],
        },
        outputContract: content?.contract || null,
        outputObjects: [],
      }),
    });
  }
  return steps;
}

export function buildJourneyStageSteps(model, entry, overview, stageId) {
  if (!entry || !overview || !JOURNEY_STAGE_IDS.includes(stageId)) return [];
  if (stageId === "api") {
    const steps = entry.type === "route" ? buildApiJourneySteps(model, entry, overview) : [];
    return overview.scope === "focused" ? steps.map(step => ({ ...step, nextStage: null })) : steps;
  }
  if (stageId === "response") return entry.type === "route" ? buildResponseJourneySteps(model, entry, overview) : [];
  const stageNodes = journeyStageFlow(overview, stageId).nodes;
  const steps = stageNodes.map(node => sourceNarrativeStep(model, node, stageId));
  if (!steps.length) return steps;
  if (overview.scope === "focused") return steps;
  const nextStage = stageId === "internals"
    ? (overview.stages.find(stage => stage.id === "database")?.nodes.length ? "database" : "response")
    : stageId === "database" ? "response" : null;
  if (nextStage) steps[steps.length - 1] = { ...steps.at(-1), nextStage };
  return steps;
}

export function journeyStageFlow(overview, stageId, query = "") {
  const stage = overview?.stages.find(candidate => candidate.id === stageId);
  return scopedFlow(stage?.nodes || [], query, overview?.flow.truncated || false);
}

export function filterSteps(steps, value) {
  const term = text(value).toLocaleLowerCase();
  if (!term) return { visible: steps, matches: null };
  const byKey = new Map(steps.filter(step => step.key).map(step => [step.key, step]));
  const matches = new Set(steps.filter(step => [
    step.title, step.eyebrow, step.summary, step.explanation, ...step.evidence.map(nodeSearchText),
  ].join(" ").toLocaleLowerCase().includes(term)));
  return { visible: withAncestors(steps, byKey, step => matches.has(step)), matches };
}

function sourceEvidenceDescription(node, signature = null) {
  if (node.query) {
    const targets = array(node.query.catalogObjects);
    const columns = array(node.query.resultColumns);
    const location = `${node.query.location.path}:${node.query.location.definitionLine || "?"}`;
    const bindings = `${node.query.placeholderCount || 0} bound parameter${node.query.placeholderCount === 1 ? "" : "s"}`;
    const result = columns.length ? columns.join(" · ") : "no declared result columns";
    return `${node.query.name} at ${location}: ${text(node.query.statement, "SQL")}${targets.length ? ` ${targets.join(" · ")}` : ""}; ${bindings} → ${result}.`;
  }
  if (node.call) {
    const caller = text(node.callerObject?.qualname, node.callerObject?.name || "source");
    const target = text(node.object?.qualname, node.object?.name || node.call.expression);
    const location = `${text(node.callerObject?.location?.path, "source")}:${node.call.line || "?"}`;
    const mappings = array(node.call.arguments).map(argument => `${argument.parameter} ← ${argument.expression}`);
    const contexts = unique(array(node.call.contexts).map(context => `${context.kind}: ${context.label}`));
    const verb = node.call.outcome || node.object?.kind === "outcome"
      ? "raises"
      : ["model", "class"].includes(node.object?.kind) ? "constructs" : "calls";
    const response = [node.call.statusCode ? `HTTP ${node.call.statusCode}` : "", text(node.call.code)].filter(Boolean).join(" · ");
    return [
      `${caller} ${verb} ${target} at ${location}`,
      mappings.length ? `arguments ${mappings.join(" · ")}` : "no explicit arguments",
      response || `returns ${text(signature?.returnAnnotation, node.call.targetSignature?.returnAnnotation || "Any")}`,
      contexts.length ? `control ${contexts.join(" · ")}` : "",
    ].filter(Boolean).join("; ") + ".";
  }
  return callableEvidenceDescription(node.object, signature);
}

export function uniqueObjects(objects) {
  return [...new Map(array(objects).filter(Boolean).map(object => [object.id, object])).values()];
}

function queryResultObjects(query) {
  const fields = array(query?.resultColumns).filter(name => name && name !== "*");
  if (!fields.length) return [];
  return [{
    id: `query-result:${query.id}`,
    name: "SQL row",
    dataShape: {
      kind: "object",
      name: "SQL row",
      fields: fields.map(name => ({ name, attribute: name, annotation: "database value", required: true })),
      truncated: query.truncated === true,
    },
  }];
}

function nodeSignature(model, node) {
  if (node?.call?.targetSignature?.available) return node.call.targetSignature;
  return node?.object ? model.system.callables.get(node.object.id)?.signature || null : null;
}

export function mapLocation({ pathname, search }, compact = false) {
  const params = new URLSearchParams(search);
  const initial = pathname === "/api-map" ? "api" : pathname === "/db-map" ? "database" : "e2e";
  const lens = ["e2e", "api", "internals", "database"].includes(params.get("lens")) ? params.get("lens") : initial;
  const depth = params.get("depth");
  return {
    lens,
    entryId: params.get("entry") || params.get("operation"),
    stage: lens === "e2e" && JOURNEY_STAGE_IDS.includes(params.get("stage")) ? params.get("stage") : null,
    rootObjectId: params.get("root"),
    depth: depth === "all" ? "all" : ["1", "3"].includes(depth) ? Number(depth) : compact ? 1 : 3,
    showOutcomes: params.get("outcomes") === "1",
  };
}
