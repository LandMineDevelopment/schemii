export function asRecord(value) {
  return value && typeof value === "object" && !Array.isArray(value) ? value : {};
}

export function array(value) {
  return Array.isArray(value) ? value : [];
}

export function text(value, fallback = "") {
  return typeof value === "string" && value.trim() ? value.trim() : fallback;
}

export function unique(values) {
  return [...new Set(values.filter(Boolean))];
}

const tokenKinds = new Set([
  "plain", "comment", "string", "number", "operator", "keyword",
  "definition", "decorator", "builtin",
]);

function sourceTokens(tokens, source) {
  // Check that the tokens cover exactly the original source without copying
  // every pair and joining a second copy of every excerpt in the snapshot.
  let offset = 0;
  for (const token of tokens) {
    if (!Array.isArray(token) || token.length !== 2 || !tokenKinds.has(token[0]) ||
        typeof token[1] !== "string" || !source.startsWith(token[1], offset)) return null;
    offset += token[1].length;
  }
  return offset === source.length ? tokens : null;
}

export function normalizeInspectedObject(value) {
  const source = asRecord(value?.source);
  const location = asRecord(value?.location);
  const rawShape = asRecord(value?.dataShape);
  const sourceText = typeof source.text === "string" ? source.text : "";
  return {
    id: text(value?.id),
    name: text(value?.name, "Python object"),
    qualname: text(value?.qualname),
    module: text(value?.module),
    kind: text(value?.kind, "object"),
    dataShape: rawShape.kind === "object" ? {
      kind: "object",
      name: text(rawShape.name, text(value?.name, "Value")),
      fields: (Array.isArray(rawShape.fields) ? rawShape.fields : []).map(rawField => {
        const field = asRecord(rawField);
        return {
          name: text(field.name),
          attribute: text(field.attribute, text(field.name)),
          annotation: text(field.annotation, "Any"),
          required: field.required === true,
        };
      }).filter(field => field.name),
      truncated: rawShape.truncated === true,
    } : null,
    docstring: text(value?.docstring),
    docstringTruncated: value?.docstringTruncated === true,
    location: {
      path: text(location.path),
      sourceStartLine: Number.isInteger(location.sourceStartLine) ? location.sourceStartLine : null,
      definitionLine: Number.isInteger(location.definitionLine) ? location.definitionLine : null,
      endLine: Number.isInteger(location.endLine) ? location.endLine : null,
    },
    source: {
      available: source.available === true,
      sha256: text(source.sha256),
      text: sourceText,
      tokens: sourceTokens(array(source.tokens), sourceText) ?? (sourceText ? [["plain", sourceText]] : []),
      truncated: source.truncated === true,
    },
  };
}

export function normalizeInspectionObjects(values) {
  return new Map(
    (Array.isArray(values) ? values : [])
      .map(normalizeInspectedObject)
      .filter(item => item.id)
      .map(item => [item.id, item]),
  );
}

export function sourceLocation(object) {
  return `${object.location.path}:${object.location.definitionLine || object.location.sourceStartLine || "?"}`;
}

export function inspectionRoutes(document) {
  const source = asRecord(document);
  if (source.schemaVersion !== 1 || !Array.isArray(source.routes) || !Array.isArray(source.objects)) {
    return { available: false, routes: new Map(), objects: new Map() };
  }
  const objects = normalizeInspectionObjects(source.objects);
  const routes = new Map();
  for (const rawRoute of source.routes) {
    const route = asRecord(rawRoute);
    const id = text(route.id);
    const endpoint = objects.get(route.endpointId);
    if (!id || !endpoint) continue;
    const dependencies = (Array.isArray(route.dependencies) ? route.dependencies : [])
      .map(item => ({ ...asRecord(item), object: objects.get(item?.objectId) }))
      .filter(item => item.object);
    const calls = (Array.isArray(route.calls) ? route.calls : [])
      .map(item => ({ ...asRecord(item), object: objects.get(item?.objectId) }))
      .filter(item => item.object);
    const resolveObjects = ids => (Array.isArray(ids) ? ids : []).map(objectId => objects.get(objectId)).filter(Boolean);
    routes.set(id, {
      id,
      method: text(route.method).toUpperCase(),
      path: text(route.path),
      operationId: text(route.operationId),
      endpoint,
      dependencies,
      calls,
      requestObjects: resolveObjects(route.requestObjectIds),
      responseObjects: resolveObjects(route.responseObjectIds),
      implementationDigest: text(route.implementationDigest),
      truncated: {
        dependencies: route.truncated?.dependencies === true,
        calls: route.truncated?.calls === true,
        requestObjects: route.truncated?.requestObjects === true,
        responseObjects: route.truncated?.responseObjects === true,
      },
    });
  }
  return { available: true, routes, objects };
}

export const JOURNEY_STAGE_IDS = Object.freeze(["api", "internals", "database", "response"]);

export function humanizeIdentifier(value) {
  return text(value, "Source step")
    .replace(/^_+/, "")
    .replaceAll("_", " ")
    .replace(/([a-z0-9])([A-Z])/g, "$1 $2")
    .replace(/([A-Z]+)([A-Z][a-z])/g, "$1 $2")
    .replace(/\s+/g, " ")
    .trim()
    .replace(/^./, character => character.toUpperCase());
}
