import { array, sourceLocation, text, unique } from "./inspection-map.js";

export function signatureFlow(signature) {
  const inputs = array(signature?.parameters)
    .map(parameter => `${parameter.name}: ${parameter.annotation}`)
    .join(", ") || "∅";
  return `${inputs} → ${text(signature?.returnAnnotation, "Any")}`;
}

export function callableEvidenceDescription(object, signature) {
  const location = sourceLocation(object);
  return `${object.qualname} at ${location}: ${signatureFlow(signature)}.`;
}

export function sourceEvidenceDescription(node, signature = null) {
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

export function nodeSignature(model, node) {
  if (node?.call?.targetSignature?.available) return node.call.targetSignature;
  if (!node?.object) return null;
  const signature = model.system.callables.get(node.object.id)?.signature;
  if (signature?.available) return signature;
  // Some provider methods appear only in the diagnostics document.
  return model.database.operations.find(operation => operation.implementation.id === node.object.id) || signature || null;
}

function sourceStepSummary(node, signature) {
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
  const inputs = array(signature?.parameters).map(parameter => parameter.name);
  return `${inputs.length ? inputs.join(" · ") : "No parameters"} → ${text(signature?.returnAnnotation, node.object?.name || "result")}`;
}

function dataFlowForNode(node, sourceSignature) {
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
  } : sourceSignature;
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
  };
}

export function sourceEvidence(model, node) {
  const signature = nodeSignature(model, node);
  return {
    summary: sourceStepSummary(node, signature),
    explanation: sourceEvidenceDescription(node, signature),
    evidence: [node],
    dataFlow: dataFlowForNode(node, signature),
  };
}
