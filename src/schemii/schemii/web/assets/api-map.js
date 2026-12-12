import { asRecord, inspectionRoutes, text, unique } from "./inspection-map.js";

const HTTP_METHODS = ["get", "post", "put", "patch", "delete", "options", "head", "trace"];
const METHOD_ORDER = new Map(HTTP_METHODS.map((method, index) => [method, index]));
const CONTRACT_MAX_DEPTH = 4;
const CONTRACT_MAX_PROPERTIES = 40;
const CONTRACT_MAX_NODES = 400;

function localPointer(reference) {
  if (typeof reference !== "string" || !reference.startsWith("#")) return null;
  if (reference.startsWith("#/")) return reference;
  try {
    const decoded = `#${decodeURIComponent(reference.slice(1))}`;
    return decoded.startsWith("#/") ? decoded : null;
  } catch {
    return null;
  }
}

export function schemaReferenceName(reference) {
  if (typeof reference !== "string") return null;
  const prefix = "#/components/schemas/";
  if (!reference.startsWith(prefix)) return reference;
  const pointerName = reference.slice(prefix.length).replaceAll("~1", "/").replaceAll("~0", "~");
  try {
    return decodeURIComponent(pointerName);
  } catch {
    return pointerName;
  }
}

function schemaLabel(schema) {
  const value = asRecord(schema);
  const reference = schemaReferenceName(value.$ref);
  if (reference) return reference;
  if (value.type === "array") return `Array<${schemaLabel(value.items) || "value"}>`;
  if (Array.isArray(value.type)) return value.type.join(" | ");
  if (typeof value.type === "string") return value.type;
  if (value.oneOf) return "oneOf";
  if (value.anyOf) return "anyOf";
  if (value.allOf) return "allOf";
  if (value.properties) return "object";
  return null;
}

function schemaLabels(schema) {
  const value = asRecord(schema);
  const reference = schemaReferenceName(value.$ref);
  if (reference) return [reference];
  if (value.type === "array") {
    const items = schemaLabels(value.items);
    return items.length ? items.map(item => `Array<${item}>`) : ["Array<value>"];
  }
  for (const [keyword, separator] of [["oneOf", " | "], ["anyOf", " | "], ["allOf", " & "]]) {
    if (!Array.isArray(value[keyword])) continue;
    const branches = unique(value[keyword].flatMap(schemaLabels));
    return branches.length ? [`${keyword}<${branches.join(separator)}>`] : [keyword];
  }
  const label = schemaLabel(value);
  return label ? [label] : [];
}

export function collectSchemaNames(value) {
  const names = [];
  const visit = candidate => {
    if (!candidate || typeof candidate !== "object") return;
    if (Array.isArray(candidate)) {
      candidate.forEach(visit);
      return;
    }
    if (candidate.$ref) {
      const name = schemaReferenceName(candidate.$ref);
      if (name) names.push(name);
      return;
    }
    for (const [key, child] of Object.entries(candidate)) {
      if (["example", "examples", "default", "enum"].includes(key)) continue;
      visit(child);
    }
  };
  visit(value);
  return unique(names);
}

function localReferenceValue(specification, pointer) {
  if (!pointer) return undefined;
  let current = specification;
  for (const token of pointer.slice(2).split("/")) {
    let decoded = token;
    try {
      decoded = decodeURIComponent(token);
    } catch {
      // Leave malformed URI escapes untouched so the reference fails closed.
    }
    const key = decoded.replaceAll("~1", "/").replaceAll("~0", "~");
    if (!current || typeof current !== "object" || !Object.hasOwn(current, key)) return undefined;
    current = current[key];
  }
  return current;
}

function resolveLocalReference(specification, value) {
  let source = asRecord(value);
  const visited = new Set();
  let pointer = localPointer(source.$ref);
  while (pointer && !visited.has(pointer)) {
    visited.add(pointer);
    const target = localReferenceValue(specification, pointer);
    if (!target || typeof target !== "object") break;
    const siblings = Object.fromEntries(Object.entries(source).filter(([key]) => key !== "$ref"));
    source = { ...asRecord(target), ...siblings };
    pointer = localPointer(source.$ref);
  }
  return source;
}

function resolvedBooleanSchema(specification, value) {
  let source = value;
  const visited = new Set();
  while (source && typeof source === "object" && !Array.isArray(source)) {
    const pointer = localPointer(source.$ref);
    if (!pointer || visited.has(pointer)) return null;
    visited.add(pointer);
    source = localReferenceValue(specification, pointer);
  }
  return typeof source === "boolean" ? source : null;
}

function contentSchemaLabels(content) {
  const labels = [];
  for (const mediaType of Object.values(asRecord(content))) {
    const schema = asRecord(mediaType).schema;
    labels.push(...schemaLabels(schema));
  }
  return unique(labels);
}

function scalarDefault(value) {
  if (value === null) return "null";
  if (["string", "number", "boolean"].includes(typeof value)) return JSON.stringify(value);
  return "";
}

function contractType(source) {
  if (Array.isArray(source.type)) return source.type.join(" | ");
  if (typeof source.type === "string") return source.type;
  if (source.properties) return "object";
  if (source.oneOf) return "oneOf";
  if (source.anyOf) return "anyOf";
  if (source.allOf) return "allOf";
  return "value";
}

function contractConstraints(source) {
  const labels = {
    minLength: "min length",
    maxLength: "max length",
    minimum: "minimum",
    maximum: "maximum",
    exclusiveMinimum: "greater than",
    exclusiveMaximum: "less than",
    minItems: "min items",
    maxItems: "max items",
    pattern: "pattern",
  };
  return Object.entries(labels)
    .filter(([key]) => source[key] !== undefined)
    .map(([key, label]) => `${label}: ${source[key]}`);
}

export function buildSchemaContract(specification, schema, {
  depth = 0,
  pointers = new Set(),
  budget = { remaining: CONTRACT_MAX_NODES },
} = {}) {
  const raw = asRecord(schema);
  const pointer = localPointer(raw.$ref);
  const reference = schemaReferenceName(raw.$ref);
  const booleanSchema = resolvedBooleanSchema(specification, schema);
  if (budget.remaining <= 0) {
    return {
      label: reference || "additional shape",
      type: "value",
      format: "",
      description: "",
      reference: reference || "",
      nullable: false,
      default: "",
      constraints: [],
      enum: [],
      enumTruncated: false,
      properties: [],
      items: null,
      additionalProperties: null,
      branches: [],
      recursive: false,
      truncated: true,
    };
  }
  budget.remaining -= 1;
  if (booleanSchema !== null) {
    return {
      label: booleanSchema ? "any value" : "no values allowed",
      type: booleanSchema ? "any" : "never",
      format: "",
      description: "",
      reference: reference || "",
      nullable: booleanSchema,
      default: "",
      constraints: [],
      enum: [],
      enumTruncated: false,
      properties: [],
      items: null,
      additionalProperties: null,
      branches: [],
      recursive: false,
      truncated: false,
    };
  }
  const source = resolveLocalReference(specification, raw);
  const enumValues = Array.isArray(source.enum) ? source.enum : [];
  const contract = {
    label: reference || schemaLabel(source) || "value",
    type: contractType(source),
    format: text(source.format),
    description: text(source.description),
    reference: reference || "",
    nullable: source.nullable === true || (Array.isArray(source.type) && source.type.includes("null")),
    default: source.default === undefined ? "" : scalarDefault(source.default),
    constraints: contractConstraints(source),
    enum: enumValues.slice(0, 12).map(String),
    enumTruncated: enumValues.length > 12,
    properties: [],
    items: null,
    additionalProperties: null,
    branches: [],
    recursive: Boolean(pointer && pointers.has(pointer)),
    truncated: false,
  };
  if (contract.recursive) return contract;
  const hasChildren = source.properties || source.items || source.additionalProperties === true
    || (source.additionalProperties && typeof source.additionalProperties === "object")
    || source.oneOf || source.anyOf || source.allOf;
  if (depth >= CONTRACT_MAX_DEPTH) {
    contract.truncated = Boolean(hasChildren);
    return contract;
  }
  const nextPointers = new Set(pointers);
  if (pointer) nextPointers.add(pointer);
  const required = new Set(Array.isArray(source.required) ? source.required : []);
  const propertyEntries = Object.entries(asRecord(source.properties));
  for (const [name, property] of propertyEntries.slice(0, CONTRACT_MAX_PROPERTIES)) {
    if (budget.remaining <= 0) {
      contract.truncated = true;
      break;
    }
    contract.properties.push({
      name,
      required: required.has(name),
      contract: buildSchemaContract(specification, property, { depth: depth + 1, pointers: nextPointers, budget }),
    });
  }
  if (propertyEntries.length > CONTRACT_MAX_PROPERTIES) contract.truncated = true;
  if (source.items) {
    if (budget.remaining > 0) {
      contract.items = buildSchemaContract(specification, source.items, { depth: depth + 1, pointers: nextPointers, budget });
    } else {
      contract.truncated = true;
    }
  }
  if (source.additionalProperties === false) {
    contract.constraints.push("additional properties: not allowed");
  } else if (source.additionalProperties === true || (source.additionalProperties && typeof source.additionalProperties === "object")) {
    if (budget.remaining > 0) {
      contract.additionalProperties = buildSchemaContract(specification, source.additionalProperties, {
        depth: depth + 1,
        pointers: nextPointers,
        budget,
      });
    } else {
      contract.truncated = true;
    }
  }
  for (const keyword of ["oneOf", "anyOf", "allOf"]) {
    if (!Array.isArray(source[keyword])) continue;
    for (const [index, branch] of source[keyword].slice(0, 8).entries()) {
      if (budget.remaining <= 0) {
        contract.truncated = true;
        break;
      }
      contract.branches.push({
        label: `${keyword} ${index + 1}`,
        contract: buildSchemaContract(specification, branch, { depth: depth + 1, pointers: nextPointers, budget }),
      });
    }
    if (source[keyword].length > 8) contract.truncated = true;
  }
  return contract;
}

function contentModels(specification, content) {
  return Object.entries(asRecord(content)).map(([mediaType, value]) => ({
    mediaType,
    contract: buildSchemaContract(specification, asRecord(value).schema),
  }));
}

function parameterModel(specification, parameter) {
  const source = resolveLocalReference(specification, parameter);
  const content = contentModels(specification, source.content);
  const schemas = source.schema
    ? schemaLabels(source.schema)
    : contentSchemaLabels(source.content);
  return {
    name: text(source.name, "unnamed"),
    location: text(source.in, "unknown"),
    required: Boolean(source.required),
    description: text(source.description),
    schema: schemas.join(" | ") || "value",
    contract: source.schema ? buildSchemaContract(specification, source.schema) : content[0]?.contract || null,
  };
}

function responseModel(specification, status, response) {
  const source = resolveLocalReference(specification, response);
  return {
    status,
    description: text(source.description, "Documented response"),
    schemas: contentSchemaLabels(source.content),
    content: contentModels(specification, source.content),
  };
}

function mergedParameterSources(specification, pathItem, operation) {
  const parameters = new Map();
  const add = parameter => {
    const source = resolveLocalReference(specification, parameter);
    const key = `${text(source.in, "unknown")}:${text(source.name, "unnamed")}`;
    parameters.set(key, source);
  };
  if (Array.isArray(pathItem.parameters)) pathItem.parameters.forEach(add);
  if (Array.isArray(operation.parameters)) operation.parameters.forEach(add);
  return [...parameters.values()];
}

function statusRank(status) {
  if (status === "default") return [Number.POSITIVE_INFINITY, status];
  if (/^[1-5]\d\d$/.test(status)) return [Number(status), status];
  const range = /^([1-5])XX$/i.exec(status);
  if (range) return [Number(range[1]) * 100 + 99, status];
  return [900, status];
}

function statusSort([left], [right]) {
  const [leftRank, leftLabel] = statusRank(left);
  const [rightRank, rightLabel] = statusRank(right);
  return leftRank - rightRank || leftLabel.localeCompare(rightLabel);
}

function operationModel(specification, path, method, pathItem, operation, inspection) {
  const source = asRecord(operation);
  const requestBody = resolveLocalReference(specification, source.requestBody);
  const parameterSources = mergedParameterSources(specification, pathItem, source);
  const parameters = parameterSources.map(parameter => parameterModel(specification, parameter));
  const responses = Object.entries(asRecord(source.responses))
    .sort(statusSort)
    .map(([status, response]) => responseModel(specification, status, response));
  const requestSchemas = contentSchemaLabels(requestBody.content);
  const responseSchemas = unique(responses.flatMap(response => response.schemas));
  const parameterSchemaReferences = unique(parameterSources.flatMap(parameter => collectSchemaNames(parameter)));
  const tags = Array.isArray(source.tags) && source.tags.length
    ? source.tags.map(tag => text(tag, "ungrouped"))
    : ["ungrouped"];
  return {
    id: `${method}:${path}`,
    method,
    path,
    tags,
    primaryTag: tags[0],
    summary: text(source.summary, text(source.operationId, `${method.toUpperCase()} ${path}`)),
    description: text(source.description),
    operationId: text(source.operationId),
    lifecycle: text(source["x-schemii-status"], "implemented"),
    deprecated: Boolean(source.deprecated),
    parameters,
    request: {
      required: Boolean(requestBody.required),
      schemas: requestSchemas,
      content: contentModels(specification, requestBody.content),
    },
    responses,
    schemas: unique([...parameterSchemaReferences, ...requestSchemas, ...responseSchemas]),
    story: inspection.routes.get(`${method}:${path}`) || null,
    inspectionAvailable: inspection.available,
  };
}

export function buildApiMapModel(document, inspection = inspectionRoutes(null)) {
  const specification = asRecord(document);
  const paths = asRecord(specification.paths);
  const componentSchemas = asRecord(specification.components?.schemas);
  const tagMetadata = new Map(
    (Array.isArray(specification.tags) ? specification.tags : [])
      .map(tag => [text(tag?.name), text(tag?.description)])
      .filter(([name]) => name),
  );
  const operations = [];
  for (const [path, rawPathItem] of Object.entries(paths)) {
    const pathItem = resolveLocalReference(specification, rawPathItem);
    for (const [method, rawOperation] of Object.entries(pathItem)) {
      if (!METHOD_ORDER.has(method.toLowerCase())) continue;
      operations.push(operationModel(specification, path, method.toLowerCase(), pathItem, rawOperation, inspection));
    }
  }
  operations.sort((left, right) => {
    const pathComparison = left.path.localeCompare(right.path);
    return pathComparison || METHOD_ORDER.get(left.method) - METHOD_ORDER.get(right.method);
  });

  const groupsByTag = new Map();
  for (const operation of operations) {
    if (!groupsByTag.has(operation.primaryTag)) {
      groupsByTag.set(operation.primaryTag, {
        name: operation.primaryTag,
        description: tagMetadata.get(operation.primaryTag) || "",
        operations: [],
      });
    }
    groupsByTag.get(operation.primaryTag).operations.push(operation);
  }

  return {
    title: text(specification.info?.title, "API"),
    version: text(specification.info?.version, "Unversioned"),
    description: text(specification.info?.description, "OpenAPI contract from the active server."),
    pathCount: Object.keys(paths).length,
    schemaCount: Object.keys(componentSchemas).length,
    operations,
    groups: [...groupsByTag.values()],
    implementationInspectionAvailable: inspection.available,
  };
}

function contractMarker(contract, { required = null } = {}) {
  const parts = [];
  if (contract.enum.length) parts.push(contract.enum.join(" | ") + (contract.enumTruncated ? " | …" : ""));
  else parts.push(contract.reference || contract.type || "value");
  if (contract.format) parts.push(contract.format);
  parts.push(...contract.constraints);
  if (contract.default) parts.push(`default ${contract.default}`);
  if (contract.nullable) parts.push("nullable");
  if (required === false) parts.push("optional");
  if (contract.recursive) parts.push("recursive");
  if (contract.truncated) parts.push("partial");
  return `<${parts.join("; ")}>`;
}

function contractShapeValue(contract, { required = null, depth = 0 } = {}) {
  if (contract.recursive || depth >= 5) return contractMarker(contract, { required });
  if (contract.branches.length) {
    const branchValues = contract.branches.map(branch => contractShapeValue(branch.contract, { depth: depth + 1 }));
    if (contract.type === "allOf" && branchValues.every(value => value && typeof value === "object" && !Array.isArray(value))) {
      return Object.assign({}, ...branchValues);
    }
    const alternatives = contract.branches.map(branch => branch.contract.reference || branch.contract.label || branch.contract.type);
    return `<${contract.type}: ${alternatives.join(" | ")}${required === false ? "; optional" : ""}>`;
  }
  if (contract.items || contract.type === "array") {
    return [contract.items
      ? contractShapeValue(contract.items, { depth: depth + 1 })
      : "<value>"];
  }
  if (contract.type === "object" || contract.properties.length || contract.additionalProperties) {
    const value = {};
    for (const property of contract.properties.slice(0, 24)) {
      value[property.name] = contractShapeValue(property.contract, {
        required: property.required,
        depth: depth + 1,
      });
    }
    if (contract.additionalProperties) {
      value["<key>"] = contractShapeValue(contract.additionalProperties, { depth: depth + 1 });
    }
    if (contract.truncated || contract.properties.length > 24) value["…"] = "<additional fields omitted>";
    return value;
  }
  return contractMarker(contract, { required });
}

export function contractJsonShape(contract) {
  return JSON.stringify(contractShapeValue(contract), null, 2);
}
