import { array, humanizeIdentifier, JOURNEY_STAGE_IDS, sourceLocation, text, unique } from "./inspection-map.js";
import {
  callableEvidenceDescription, nodeSignature, signatureFlow, sourceEvidence, sourceEvidenceDescription, uniqueObjects,
} from "./journey-evidence.js";
import { journeyStageFlow } from "./journey-flow.js";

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

function buildApiJourneySteps(model, entry, overview) {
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
    const signature = nodeSignature(model, handoffTo);
    const nextLabel = handoff.toStage === "database" ? "database interface" : "application logic";
    steps.push({
      id: `handoff:${handoffTo.object.id}`,
      kind: "handoff",
      eyebrow: "Ownership handoff",
      title: `Hand off to ${nextLabel}`,
      summary: `${handoffFrom?.object?.qualname || entry.route.endpoint.qualname} → ${handoffTo.object.qualname}`,
      explanation: sourceEvidenceDescription(handoffTo, signature),
      evidence: [handoffTo],
      nextStage: handoff.toStage,
      dataFlow: {
        signature,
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

function sourceStepEyebrow(node, kind) {
  if (kind === "query") return `${text(node.query?.statement, "SQL")} statement`;
  if (kind === "outcome") return "Mapped error path";
  if (kind === "value") return "Typed value";
  if (kind === "repository") return "Repository operation";
  if (kind === "database") return node.journey?.role === "database-call" ? "Database boundary" : "Database implementation";
  return node.journey?.role === "application-call" ? "Application boundary" : "Internal implementation";
}

function sourceStepTitle(node, stageId, kind) {
  if (kind === "query") {
    const staticName = node.query.name.replace(/_QUERY$/i, "");
    if (staticName.toLocaleUpperCase() !== text(node.query.statement).toLocaleUpperCase()) {
      return `Run ${humanizeIdentifier(staticName.toLocaleLowerCase())} query`;
    }
    const setting = node.query.sql.match(/\bSET\s+LOCAL\s+([a-z_][a-z0-9_]*)/i)?.[1];
    if (setting) return `Set ${humanizeIdentifier(setting)}`;
    if (/\bBEGIN\s+TRANSACTION\b/i.test(node.query.sql)) return "Begin transaction";
    return `Run ${text(node.query.statement, "SQL")} statement`;
  }
  if (kind === "outcome") {
    return [
      node.call?.statusCode ? `Return ${node.call.statusCode}` : "Raise",
      text(node.call?.code) ? humanizeIdentifier(node.call.code) : humanizeIdentifier(node.object?.name),
    ].filter(Boolean).join(" · ");
  }
  if (kind === "value") return `Build ${humanizeIdentifier(node.object.name)}`;
  const action = humanizeIdentifier(node.object?.name || "source step");
  const parts = text(node.object?.qualname).split(".");
  const owner = parts.length > 1 ? humanizeIdentifier(parts.at(-2)) : "";
  if (!owner) return action;
  const connector = stageId === "database" || node.object?.kind?.includes("gateway") ? "through" : "in";
  return `${action} ${connector} ${owner}`;
}

export function sourceNarrativeStep(model, node, stageId) {
  const kind = sourceStepKind(node, stageId);
  return {
    id: `${stageId}:${node.key}`,
    key: node.key,
    parentKey: node.parentKey,
    depth: node.depth,
    kind,
    eyebrow: sourceStepEyebrow(node, kind),
    title: sourceStepTitle(node, stageId, kind),
    ...sourceEvidence(model, node),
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
    const evidence = sourceEvidence(model, outcome.node);
    const originalSignature = evidence.dataFlow.signature;
    steps.push({
      id: `response:error:${outcome.node.key}`,
      kind: "outcome",
      eyebrow: "Mapped error path",
      title: [outcome.status ? `Return HTTP ${outcome.status}` : "Raise error", text(outcome.code) ? humanizeIdentifier(outcome.code) : humanizeIdentifier(outcome.name)].join(" · "),
      ...evidence,
      dataFlow: {
        ...evidence.dataFlow,
        signature: {
          ...originalSignature,
          returnAnnotation: outcome.status ? `HTTP ${outcome.status}` : text(originalSignature?.returnAnnotation, "Error response"),
          returnObjects: [],
        },
        outputContract: content?.contract || null,
        outputObjects: [],
      },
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
  if (!steps.length || overview.scope === "focused") return steps;
  const nextStage = stageId === "internals"
    ? (overview.stages.find(stage => stage.id === "database")?.nodes.length ? "database" : "response")
    : stageId === "database" ? "response" : null;
  if (nextStage) steps[steps.length - 1] = { ...steps.at(-1), nextStage };
  return steps;
}
