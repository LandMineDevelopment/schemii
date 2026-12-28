import { createIconButton } from "./ui.js";

const TRANSFORMATION_LABELS = Object.freeze({
  stages: "Named query stages",
  joins: "Join relations",
  filters: "Filter source rows",
  groups: "Define result grain",
  aggregates: "Calculate aggregates",
  windows: "Calculate windows",
  having: "Filter grouped rows",
  distinct: "Remove duplicates",
  sets: "Combine result sets",
  sorts: "Order results",
  limits: "Limit results",
});

const WARNING_COPY = Object.freeze({
  unresolved_relation: "At least one input relation is not present in the available relation context.",
  unresolved_column_source: "At least one column could not be tied to one input relation.",
  unresolved_wildcard: "A wildcard output could not be expanded without a known source shape.",
  unnamed_output: "At least one expression has no stable output name.",
  set_operation_output_contract: "Output names are inferred from the first set-operation branch.",
  too_many_outputs: "The output list exceeds the analysis display limit.",
});

const USE_LABELS = Object.freeze({
  output: "select",
  join: "join",
  filter: "filter",
  aggregate_filter: "aggregate filter",
  group: "grain",
  having: "having",
  sort: "sort",
});

function plural(value, singular, pluralForm = `${singular}s`) {
  return `${value} ${value === 1 ? singular : pluralForm}`;
}

export function transformationLabel(kind) {
  return TRANSFORMATION_LABELS[kind] || kind.replaceAll("_", " ");
}

export function resultGrain(analysis) {
  const grouping = (analysis?.grouping || []).filter(item => !item.scope);
  if (grouping.length) return `One row per ${grouping.map(item => item.expression).join(" + ")}`;
  if (analysis?.outputs?.some(output => output.derivation === "aggregate")) {
    return "One aggregate row";
  }
  if (analysis?.distinct) return "Distinct result rows";
  if (analysis?.setOperations?.length) return "Combined result rows";
  if (!analysis?.sources?.length) return "One constructed row";
  return "One row per matching source row";
}

export function queryStorySummary(analysis) {
  if (!analysis) return "Analyze the query to reveal its relational meaning.";
  const columns = plural(analysis.outputs.length, "column");
  const relations = plural(analysis.sources.length, "source relation");
  return `${resultGrain(analysis)}, producing ${columns} from ${relations}.`;
}

export function queryStoryPhases(analysis) {
  return (analysis?.querySteps || []).flatMap(step => (
    step.kind === "final"
      ? [{ kind: "operation", step }, { kind: "result", step }]
      : [{ kind: "operation", step }]
  ));
}

function inputIdentity(input) {
  return input.source ? `${input.source}.${input.column}` : input.column;
}

function outputIdentity(output) {
  return output.name || `expression ${output.ordinal}`;
}

export function selectProjectionMappings(step) {
  return (step?.outputs || []).map(output => ({
    expression: output.expression || "Expression not reported",
    alias: outputIdentity(output),
    derivation: output.derivation || "derived",
    inputs: output.inputs || [],
  }));
}

function projectionInputCount(mapping) {
  return new Set(mapping.inputs.map(inputIdentity)).size;
}

export function compositeProjectionMappings(step) {
  return selectProjectionMappings(step).filter(mapping => projectionInputCount(mapping) > 1);
}

export function selectProjectionsForColumn(step, participant, columnName) {
  const sources = new Set([participant?.reference, participant?.name].filter(Boolean));
  return selectProjectionMappings(step).filter(mapping => projectionInputCount(mapping) <= 1 && mapping.inputs.some(input => (
    input.column === columnName && sources.has(input.source)
  )));
}

function selectedInputKeys(output) {
  return new Set((output?.inputs || []).map(input => inputIdentity(input)));
}

function stepGrain(step) {
  if (step.grouping?.length) return `One row per ${step.grouping.map(item => item.expression).join(" + ")}`;
  if (step.outputs?.some(output => output.derivation === "aggregate")) return "One aggregate row";
  if (step.distinct) return "Distinct rows";
  if (!step.participants?.length) return "One constructed row";
  return "One row per match";
}

function participantIndex(step) {
  const index = new Map();
  (step.participants || []).forEach((participant, position) => {
    index.set(participant.reference, position % 6);
    index.set(participant.name, position % 6);
  });
  return index;
}

export function expressionSegments(expression, step) {
  const value = expression || "Not reported";
  const accents = participantIndex(step);
  const outputs = new Set((step?.outputs || []).map(output => outputIdentity(output).toLocaleLowerCase()));
  const pattern = /'(?:''|[^'])*'|"(?:""|[^"])*"|[A-Za-z_][A-Za-z0-9_$]*(?:\.[A-Za-z_][A-Za-z0-9_$]*)?/g;
  const segments = [];
  let cursor = 0;
  for (const match of value.matchAll(pattern)) {
    if (match.index > cursor) segments.push({ text: value.slice(cursor, match.index), className: "" });
    const token = match[0];
    let className = "";
    if (token.includes(".") && !token.startsWith("'") && !token.startsWith('"')) {
      const reference = token.split(".", 1)[0];
      const accent = accents.get(reference);
      if (accent !== undefined) className = `query-accent-text-${accent}`;
    } else if (!token.startsWith("'")) {
      const identifier = token.startsWith('"')
        ? token.slice(1, -1).replaceAll('""', '"')
        : token;
      if (outputs.has(identifier.toLocaleLowerCase())) className = "query-output-reference";
    }
    segments.push({ text: token, className });
    cursor = match.index + token.length;
  }
  if (cursor < value.length) segments.push({ text: value.slice(cursor), className: "" });
  return segments;
}

// Compare compact and formatted SQL without matching inside a name or quoted value.
export function expressionRange(sql, expression) {
  if (!expression) return null;
  const tokens = /'(?:''|[^'])*'|"(?:""|[^"])*"|[\p{L}\p{N}_$]+|\S/gu;
  const value = text => /^['"]/.test(text) ? text : text.toLowerCase();
  const target = (expression.match(tokens) || []).map(value);
  if (!target.length) return null;
  const parts = [...sql.matchAll(tokens)];
  const normalized = "\0" + parts.map(([text]) => value(text)).join("\0") + "\0";
  const offset = normalized.indexOf("\0" + target.join("\0") + "\0");
  if (offset < 0) return null;
  const index = normalized.slice(0, offset).split("\0").length - 1;
  const last = parts[index + target.length - 1];
  return [parts[index].index, last.index + last[0].length];
}

export function createQueryStoryRenderer({
  element,
  emptyPanel,
  errorPanel,
  replace,
  installOverflowDisclosure,
}) {

function coloredExpression(expression, step) {
  const value = expression || "Not reported";
  const code = element("code", { className: "query-colored-expression", title: value });
  for (const segment of expressionSegments(value, step)) {
    if (segment.className) {
      code.append(element("span", { className: segment.className, text: segment.text }));
    } else {
      code.append(document.createTextNode(segment.text));
    }
  }
  return code;
}

function sourceType(dataType) {
  return element("small", {
    className: `query-step-column-type${dataType ? "" : " unresolved"}`,
    text: dataType || "?",
    title: dataType ? `Source type · ${dataType}` : "Source type unresolved",
  });
}

function projectionLine(mapping, step, dataType = null) {
  const line = element("div", {
    className: `query-step-column-select-line${dataType ? "" : " no-type"}`,
    title: `${mapping.expression} → ${mapping.alias}`,
  });
  const type = dataType ? sourceType(dataType) : null;
  const expression = coloredExpression(mapping.expression, step);
  const outputName = element("strong", { text: mapping.alias });
  if (type) line.append(type);
  line.append(
    expression,
    element("span", {
      className: "query-step-column-select-arrow",
      text: "→",
      attrs: { "aria-hidden": "true" },
    }),
    element("span", { className: "query-step-column-select-output" }, [
      outputName,
      element("small", { text: mapping.derivation }),
    ]),
  );
  return {
    line,
    targets: [type, expression, outputName].filter(Boolean),
  };
}

function disclosedProjectionLine(mapping, step, dataType = null) {
  const projection = projectionLine(mapping, step, dataType);
  installOverflowDisclosure(projection.line, {
    targets: projection.targets,
    label: `column mapping to ${mapping.alias}`,
  });
  return projection.line;
}

function sourceColumnLine(participant, column, step) {
  const identity = `${participant.reference}.${column.name}`;
  const line = element("div", {
    className: "query-step-column-source-line",
    title: `${identity} · ${column.dataType || "type unresolved"}`,
  });
  const type = sourceType(column.dataType);
  const expression = coloredExpression(identity, step);
  line.append(type, expression);
  return { line, targets: [type, expression] };
}

function participantRow(participant, index, selectedKeys, step) {
  const row = element("article", {
    className: `query-step-participant query-accent-${index}${participant.resolved ? "" : " unresolved"}`,
  });
  const identity = participant.namespace ? `${participant.namespace}.${participant.name}` : participant.name;
  const label = element("header");
  label.append(
    element("small", { text: participant.kind.replaceAll("_", " ") }),
    element("strong", { text: participant.name, title: identity }),
  );
  if (participant.reference !== participant.name) {
    label.append(element("code", { text: `as ${participant.reference}`, title: `Query alias ${participant.reference}` }));
  }
  row.append(label);

  const columns = element("div", { className: "query-step-columns" });
  if (!participant.columns?.length) {
    columns.append(element("p", { text: "No named column reference" }));
  }
  for (const column of participant.columns || []) {
    const identityKeys = new Set([
      `${participant.reference}.${column.name}`,
      `${participant.name}.${column.name}`,
    ]);
    const projections = selectProjectionsForColumn(step, participant, column.name);
    const card = element("div", {
      className: `query-step-column${column.filterOnly ? " filter-only" : ""}${[...identityKeys].some(key => selectedKeys.has(key)) ? " lineage-active" : ""}`,
      title: `${participant.reference}.${column.name} · ${column.dataType || "type unresolved"} · ${(column.roles || []).map(role => USE_LABELS[role] || role).join(", ")}${projections.length ? ` · ${projections.map(mapping => `${mapping.expression} → ${mapping.alias}`).join("; ")}` : ""}`,
    });
    const select = element("div", { className: "query-step-column-select" });
    const overflowTargets = [];
    if (projections.length) {
      for (const mapping of projections) {
        const projection = projectionLine(mapping, step, column.dataType);
        select.append(projection.line);
        overflowTargets.push(...projection.targets);
      }
    } else {
      const source = sourceColumnLine(participant, column, step);
      select.append(source.line);
      overflowTargets.push(...source.targets);
    }
    card.append(select);

    const roles = element("span", { className: "query-step-column-roles" });
    if (column.filterOnly) {
      roles.append(element("i", { className: "filter-only", text: "FILTER ONLY" }));
    } else {
      for (const role of column.roles || []) {
        if (role === "output" && projections.length) continue;
        roles.append(element("i", { text: USE_LABELS[role] || role }));
      }
    }
    card.append(roles);
    installOverflowDisclosure(card, {
      targets: overflowTargets,
      label: `column ${participant.reference}.${column.name}`,
    });
    columns.append(card);
  }
  row.append(columns);
  return row;
}

function logicCard(kind, label, title, expressions, step) {
  const card = element("article", { className: `query-step-logic query-step-logic-${kind}` });
  const head = element("header");
  head.append(
    element("span", { text: label }),
    element("strong", { text: title, title }),
    element("small", { text: plural(expressions.length, "condition") }),
  );
  card.append(head);
  const body = element("div");
  for (const expression of expressions) body.append(coloredExpression(expression, step));
  card.append(body);
  return card;
}

function unboundProjectionMappings(step) {
  const participantInputs = new Set((step.participants || []).flatMap(participant => (
    (participant.columns || []).flatMap(column => [
      `${participant.reference}.${column.name}`,
      `${participant.name}.${column.name}`,
    ])
  )));
  return selectProjectionMappings(step).filter(mapping => (
    !mapping.inputs.some(input => participantInputs.has(inputIdentity(input)))
  ));
}

function appendUnboundProjections(participants, step) {
  const mappings = unboundProjectionMappings(step);
  if (!mappings.length) return;
  const section = element("section", { className: "query-step-unbound-select" });
  section.append(element("header", {}, [
    element("strong", { text: "SELECT" }),
    element("small", { text: "Output without a resolved source column" }),
  ]));
  const rows = element("div");
  mappings.forEach(mapping => rows.append(disclosedProjectionLine(mapping, step)));
  section.append(rows);
  participants.append(section);
}

function appendCompositeProjections(participants, step) {
  const mappings = compositeProjectionMappings(step);
  if (!mappings.length) return;
  const section = element("section", { className: "query-step-unbound-select query-step-composite-select" });
  section.append(element("header", {}, [
    element("strong", { text: "COMBINE" }),
    element("small", { text: "Multiple SELECT inputs" }),
  ]));
  const rows = element("div");
  mappings.forEach(mapping => rows.append(disclosedProjectionLine(mapping, step)));
  section.append(rows);
  participants.append(section);
}

function stepLogic(step) {
  const logic = element("div", { className: "query-step-logic-grid" });
  for (const join of step.joins || []) {
    const target = join.alias ? `${join.target} as ${join.alias}` : join.target;
    logic.append(logicCard("join", "JOIN", `${join.joinType} JOIN · ${target}`, [join.expression || "No join predicate"], step));
  }
  if (step.rowFilters?.length) {
    logic.append(logicCard("filter", "FILTER", "WHERE", step.rowFilters.map(item => item.expression), step));
  }
  if (step.aggregateFilters?.length) {
    logic.append(logicCard("aggregate-filter", "AGG FILTER", "Aggregate input filter", step.aggregateFilters.map(item => item.expression), step));
  }
  if (step.grouping?.length) {
    logic.append(logicCard("group", "GROUP", "GROUP BY", step.grouping.map(item => item.expression), step));
  }
  if (step.groupFilters?.length) {
    logic.append(logicCard("having", "HAVING", "Grouped-row filter", step.groupFilters.map(item => item.expression), step));
  }
  if (step.distinct) logic.append(logicCard("distinct", "DISTINCT", "Remove duplicate rows", ["DISTINCT"], step));
  if (step.ordering?.length) {
    logic.append(logicCard("order", "ORDER", "ORDER BY", step.ordering.map(item => item.expression), step));
  }
  if (step.limit) logic.append(logicCard("limit", "LIMIT", "Maximum result rows", [`LIMIT ${step.limit}`], step));
  if (!logic.childNodes.length) {
    logic.append(element("p", { className: "query-step-direct", text: "Direct projection · no join, filter, grouping, or ordering rule" }));
  }
  return logic;
}

function operationCard(step, subject, selected) {
  const isFinal = step.kind === "final";
  const card = element("article", { className: `query-operation${isFinal ? " final" : ""}` });
  const heading = element("header", { className: "query-card-head" });
  const title = isFinal ? `Build ${subject.name}` : `Build ${step.resultName}`;
  heading.append(
    element("span", { text: String(step.ordinal).padStart(2, "0") }),
    element("div", {}, [
      element("small", { text: isFinal ? "OUTER QUERY" : step.kind.replaceAll("_", " ") }),
      element("strong", { text: title, title }),
    ]),
    element("code", { text: `${plural(step.participants.length, "input")} · ${plural(step.outputs.length, "output")}` }),
  );
  card.append(heading);

  const participants = element("section", { className: "query-step-participants" });
  participants.append(element("header", {}, [
    element("strong", { text: "Source columns → SELECT outputs" }),
    element("small", { text: "Relation color · expression → output" }),
  ]));
  const stepSelected = isFinal
    ? step.outputs.find(output => output.ordinal === selected?.ordinal) || selected
    : null;
  const selectedKeys = selectedInputKeys(stepSelected);
  if (!step.participants.length) {
    participants.append(element("p", { className: "query-meaning-empty", text: "This step does not read a relation." }));
  } else {
    step.participants.forEach((participant, index) => participants.append(participantRow(participant, index, selectedKeys, step)));
  }
  appendCompositeProjections(participants, step);
  appendUnboundProjections(participants, step);
  card.append(participants, stepLogic(step));
  return card;
}

function outputAccent(output, step) {
  const accents = participantIndex(step);
  const values = new Set((output.inputs || []).map(input => accents.get(input.source)).filter(value => value !== undefined));
  return values.size === 1 ? ` query-accent-${[...values][0]}` : values.size > 1 ? " query-accent-multi" : "";
}

function resultColumn(output, step, selected, onSelect) {
  const isFinal = step.kind === "final";
  const direct = output.derivation === "direct" && output.name === output.expression;
  const card = element(isFinal ? "button" : "article", {
    className: `query-step-output${outputAccent(output, step)}${selected ? " selected" : ""}`,
    type: isFinal ? "button" : null,
    title: direct ? output.name : `${outputIdentity(output)} ← ${output.expression || "expression not reported"}`,
    attrs: isFinal ? { "aria-pressed": selected ? "true" : "false" } : {},
  });
  card.append(
    element("span", { text: String(output.ordinal).padStart(2, "0") }),
    element("div", {}, [
      element("strong", { text: outputIdentity(output) }),
      direct ? null : coloredExpression(output.expression, step),
    ]),
    element("small", { text: output.derivation }),
  );
  if (isFinal) card.addEventListener("click", () => onSelect(output));
  return card;
}

function resultCard(step, subject, selected, onSelectOutput) {
  const isFinal = step.kind === "final";
  const card = element("article", { className: `query-result${isFinal ? " final" : ""}` });
  const name = isFinal ? subject.name : step.resultName;
  const heading = element("header", { className: "query-result-head" });
  heading.append(
    element("span", { text: "↓", attrs: { "aria-hidden": "true" } }),
    element("div", {}, [
      element("small", { text: isFinal ? "QUERY RESULT" : "INTERMEDIATE TABLE" }),
      element("strong", { text: name, title: name }),
    ]),
    element("code", { text: stepGrain(step), title: stepGrain(step) }),
  );
  card.append(heading);
  const outputs = element("div", { className: "query-step-outputs" });
  if (!step.outputs.length) {
    outputs.append(element("p", { className: "query-meaning-empty", text: "No stable output columns were derived." }));
  } else {
    for (const output of step.outputs) {
      outputs.append(resultColumn(output, step, isFinal && output.ordinal === selected?.ordinal, onSelectOutput));
    }
  }
  card.append(outputs);
  return card;
}

function chronologicalStory(analysis, subject, selected, onSelectOutput) {
  const section = element("section", { className: "query-timeline" });
  const heading = element("header", { className: "query-timeline-head" });
  heading.append(element("div", {}, [
    element("small", { text: "CHRONOLOGICAL QUERY STORY" }),
    element("strong", { text: "Read each operation from source columns through the final result" }),
  ]));
  heading.append(element("span", { text: plural(analysis.querySteps.length, "query step") }));
  section.append(heading);
  const flow = element("div", { className: "query-flow" });
  for (const phase of queryStoryPhases(analysis)) {
    flow.append(phase.kind === "operation"
      ? operationCard(phase.step, subject, selected)
      : resultCard(phase.step, subject, selected, onSelectOutput));
  }
  section.append(flow);
  return section;
}

function sqlPanel(analysis, subject, selected) {
  const details = element("details", { className: "query-sql-panel", attrs: { open: "" } });
  const summary = element("summary");
  summary.append(
    element("span", {}, [element("small", { text: "Source of truth" }), element("strong", { text: "Query definition" })]),
    element("code", { text: "formatted PostgreSQL" }),
  );
  const pre = element("pre");
  const sql = analysis.formattedSql || subject.definition;
  const range = expressionRange(sql, selected?.expression);
  if (!range) pre.textContent = sql;
  else {
    const [start, end] = range;
    pre.append(sql.slice(0, start), element("mark", { text: sql.slice(start, end) }), sql.slice(end));
  }
  details.append(summary, pre);
  return details;
}

function impactBadge(impactItems) {
  const label = impactItems.length ? `Used by ${plural(impactItems.length, "dependent query")}` : "No dependent queries";
  const badge = element("span", { className: "query-impact-badge", text: label, title: label });
  if (impactItems.length) badge.title = impactItems.map(item => item.name).join(", ");
  return badge;
}

function renderQueryStory(container, {
  subject,
  analysis = null,
  loading = false,
  error = null,
  selectedOutputOrdinal = null,
  onSelectOutput = () => {},
  onEdit = null,
  onDelete = null,
  onRetry = null,
  compact = false,
  impactItems = [],
  emptyLabel = "QUERY",
  emptyTitle = "No query selected",
  emptyMessage = "Select a query to see its source-derived relational meaning.",
  warningCopy = {},
} = {}) {
  const focusedOutput = container.querySelector("button.query-step-output:focus");
  replace(container);
  if (!subject) {
    container.append(emptyPanel(emptyLabel, emptyTitle, emptyMessage));
    return;
  }
  const story = element("div", { className: `query-story${compact ? " compact" : ""}` });
  const heading = element("header", { className: "query-story-head" });
  const title = element("div");
  title.append(
    element("span", { className: "eyebrow", text: subject.eyebrow || "SOURCE-DERIVED QUERY" }),
    element("h2", { text: subject.name, title: subject.name }),
    element("p", { text: queryStorySummary(analysis) }),
  );
  heading.append(title);
  const headingActions = element("div", { className: "query-story-actions" });
  if (loading && analysis) {
    headingActions.append(element("span", {
      className: "query-story-refreshing",
      text: "Refreshing analysis…",
      attrs: { role: "status" },
    }));
  }
  if (analysis) headingActions.append(impactBadge(impactItems));
  if (onEdit || onDelete) {
    const actions = element("div", { className: "ui-action-group" });
    if (onEdit) {
      const edit = createIconButton({ icon: "edit", label: `Edit ${subject.name}`, tooltip: "Edit query", className: "compact" });
      edit.addEventListener("click", onEdit);
      actions.append(edit);
    }
    if (onDelete) {
      const remove = createIconButton({ icon: "delete", label: `Delete ${subject.name}`, tooltip: "Delete query", className: "compact danger" });
      remove.addEventListener("click", onDelete);
      actions.append(remove);
    }
    headingActions.append(actions);
  }
  if (headingActions.childNodes.length) heading.append(headingActions);
  story.append(heading);

  if (loading && !analysis) {
    story.append(element("div", { className: "query-story-loading", attrs: { role: "status" } }, [
      element("span", { attrs: { "aria-hidden": "true" } }),
      element("strong", { text: "Reading the query structure…" }),
    ]));
    container.append(story);
    return;
  }
  if (error && !analysis) {
    story.append(errorPanel(error, { retryLabel: onRetry ? "Analyze again" : null, onRetry }));
    const sql = element("details", { className: "query-sql-panel", attrs: { open: "" } });
    sql.append(element("summary", { text: "Query definition" }), element("pre", { text: subject.definition }));
    story.append(sql);
    container.append(story);
    return;
  }
  if (error) story.append(errorPanel(error, { retryLabel: onRetry ? "Analyze again" : null, onRetry }));
  if (!analysis) {
    story.append(emptyPanel("SQL", "No query analysis", "Enter a valid SELECT query to reveal its relational meaning."));
    container.append(story);
    return;
  }

  const selected = analysis.outputs.find(output => output.ordinal === selectedOutputOrdinal) || null;
  if (analysis.querySteps?.length) {
    story.append(chronologicalStory(analysis, subject, selected, onSelectOutput));
  } else {
    story.append(emptyPanel("SQL", "No query steps", "The query parsed, but no executable SELECT scope was derived."));
  }
  if (!compact) story.append(sqlPanel(analysis, subject, selected));
  if (analysis.warnings.length) {
    const warnings = element("details", { className: "query-story-warnings" });
    const prefix = analysis.status === "partial" ? "Partial analysis · " : "";
    warnings.append(element("summary", { text: prefix + plural(analysis.warnings.length, "warning") }));
    const list = element("ul");
    for (const warning of analysis.warnings) {
      list.append(element("li", { text: warningCopy[warning] || WARNING_COPY[warning] || warning.replaceAll("_", " ") }));
    }
    warnings.append(list);
    heading.after(warnings);
  }
  container.append(story);
  if (focusedOutput) story.querySelector('.query-step-output[aria-pressed="true"]')?.focus({ preventScroll: true });
}

return { renderQueryStory };
}
