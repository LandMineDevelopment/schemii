import { array, text } from "./inspection-map.js";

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
      callsByTargetAndContext.set(groupKey, { ...call, lines: [...call.lines] });
    }
    for (const call of callsByTargetAndContext.values()) {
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
