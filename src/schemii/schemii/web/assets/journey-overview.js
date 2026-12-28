import { array, humanizeIdentifier, JOURNEY_STAGE_IDS, text, unique } from "./inspection-map.js";
import { signatureFlow } from "./journey-evidence.js";
import { buildVisibleFlow } from "./journey-flow.js";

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
    const named = unique(owned.map(node => node.object.qualname)).slice(0, 3);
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
  const errors = responses.mappedLabels;
  return {
    label: "Response",
    eyebrow: "Return boundary",
    title: [...success, ...errors].join(" · ") || `${entry.route.response.statusCode || "HTTP"}`,
    summary: `${entry.route.endpoint.qualname} → ${[...success, ...errors].join(" · ") || "response"}`,
  };
}

function buildJourneyOverview(model, entry) {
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
  const frequencies = new Map();
  for (const { label } of sourceErrors) frequencies.set(label, (frequencies.get(label) || 0) + 1);
  const responses = {
    mappedLabels: [...frequencies].map(([label, count]) => `${label} × ${count}`),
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
  return {
    id: "database",
    label: "DB interface",
    eyebrow: "Gateway operation",
    title: entry.title,
    summary: `${operation.contract.qualname} → ${operation.implementation.qualname}; ${signatureFlow(operation)}`,
    nodes: flow.nodes,
  };
}

function buildFocusedJourneyOverview(model, entry, lens) {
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
