import { currentAccount, canAccessProduct } from "#common/accounts-session.js";
import { element } from "#common/dom.js";
import { requestJson } from "#common/http.js";
import { installProductNavigation } from "#common/product-navigation.js";
import {
  createIconElement as icon, initializeUi, renderStatePanel, setControlLoading,
} from "#common/ui.js";
import { renderDataFlow } from "./detail-map.js";
import { sourceLocation } from "./inspection-map.js";
import { codeBlock, sourceDefinitionContent } from "./source-inspection.js";
import {
  buildEntryCatalog, buildJourneyStageSteps, buildSelectedJourneyOverview, buildSystemMapModel,
  buildVisibleFlow, entriesForLens, filterSteps, mapLocation, routeFeatureGroups, sourceNarrativeStep,
} from "./system-graph.js";

const byId = id => document.getElementById(id);
const dialog = byId("entry-dialog");
const inspector = byId("source-inspector");
const railSearch = byId("rail-entry-search");
const dialogSearch = byId("dialog-entry-search");
const groupPicker = byId("entry-group");
const stepSearch = byId("flow-search");
const inlineDetail = matchMedia("(max-width: 760px)");
const locationState = mapLocation(location, inlineDetail.matches);
const lensIcons = { e2e: "explain", api: "migration", internals: "objects", database: "database", response: "begin" };
const lensLabels = {
  e2e: ["Request journeys", "Choose a journey", "Search routes and source"],
  api: ["API routes", "Choose an operation", "Search routes and schemas"],
  internals: ["Components", "Choose a component", "Search components and methods"],
  database: ["Database operations", "Choose an operation", "Search operations and SQL"],
};

let model;
let entries = [];
const lensEntries = new Map();
const entryButtons = new WeakMap();
let entry;
let overview;
let steps = [];
let selected;
let sourceTrigger;

function action(label, onClick, glyph, className = "ui-button compact") {
  const button = element("button", { className, type: "button", text: label });
  if (glyph) button.prepend(icon(glyph));
  button.onclick = onClick;
  return button;
}

function syncUrl() {
  const { lens, depth, showOutcomes, rootObjectId, stage } = locationState;
  const params = new URLSearchParams({ lens, depth });
  if (entry) params.set("entry", entry.id);
  if (showOutcomes) params.set("outcomes", "1");
  if (rootObjectId) params.set("root", rootObjectId);
  else if (stage) params.set("stage", stage);
  history.replaceState(null, "", `${location.pathname}?${params}`);
}

// Provide natural wrap points without changing the selectable or copied text.
function technicalLabel(value) {
  const label = element("span");
  for (const part of value.split(/(?=[/.])/)) {
    if (label.hasChildNodes()) label.append(element("wbr"));
    label.append(part);
  }
  return label;
}

function methodBadge(method) {
  return element("span", { className: `method-badge method-${method}`, text: method.toUpperCase() });
}

function entryButton(item) {
  const existing = entryButtons.get(item);
  if (existing) {
    existing.setAttribute("aria-current", String(item === entry));
    return existing;
  }
  const copy = element("span", { className: "entry-copy" }, [
    element("strong", { text: item.title }),
    element("code", {}, technicalLabel(item.path || item.subtitle)),
  ]);
  const button = element("button", {
    type: "button", className: "entry-button",
    attrs: { "aria-current": item === entry, "data-entry-id": item.id },
    title: [item.title, item.subtitle].join(" · "),
  }, [item.method ? methodBadge(item.method) : icon(lensIcons[locationState.lens]), copy]);
  if (item.lifecycle === "planned") copy.append(element("small", { className: "planned", text: "Planned" }));
  button.onclick = () => {
    byId("entry-list").querySelector('[aria-current="true"]')?.setAttribute("aria-current", "false");
    button.setAttribute("aria-current", "true");
    if (dialog.open) dialog.close();
    selectEntry(item);
    syncUrl();
  };
  entryButtons.set(item, button);
  return button;
}

function resetEntries() {
  railSearch.value = dialogSearch.value = "";
  groupPicker.value = "all";
  renderEntries();
  (dialog.open ? dialogSearch : railSearch).focus();
}

function renderEntries({ refreshGroups = false } = {}) {
  const catalog = buildEntryCatalog(entries, {
    query: railSearch.value,
    groupId: groupPicker.value || "all",
    includeEmptyRouteOwners: entry?.type === "route",
  });
  if (refreshGroups) {
    const group = groupPicker.value;
    const owners = entry?.type === "route";
    groupPicker.replaceChildren(new Option(owners ? "All products" : "All modules", "all"));
    for (const { id, label, entries } of catalog.availableGroups) {
      groupPicker.add(new Option(`${label} (${entries.length})`, id));
    }
    groupPicker.hidden = catalog.availableGroups.length < 2;
    if (group && catalog.availableGroups.some(item => item.id === group)) groupPicker.value = group;
    else if (group && group !== "all") return renderEntries();
  }
  const count = catalog.visibleCount === entries.length ? entries.length : `${catalog.visibleCount} of ${entries.length}`;
  byId("entry-count").textContent = count;
  byId("entry-dialog-count").textContent = `${count} entries`;
  const list = byId("entry-list");
  if (!catalog.visibleCount) {
    const empty = element("div", { className: "entry-empty" });
    renderStatePanel(empty, {
      mark: "0", title: "No matching entries", message: "Try a different search or group.",
      action: action("Clear filters", resetEntries),
    });
    list.replaceChildren(empty);
    return;
  }
  const sections = [];
  for (const group of catalog.groups) {
    const features = group.entries[0].type === "route" ? routeFeatureGroups(group.entries) : [group];
    for (const feature of features) {
      const heading = element("h3", {}, [
        element("span", { text: feature === group ? group.label : `${group.label} / ${feature.label}` }),
        element("small", { text: feature.entries.length }),
      ]);
      sections.push(element("section", { className: "entry-group" }, [heading, ...feature.entries.map(entryButton)]));
    }
  }
  list.replaceChildren(...sections);
  list.scrollTop = 0;
  if (refreshGroups) list.querySelector('[aria-current="true"]')?.scrollIntoView({ block: "center" });
}

// The picker and the rail share the actual results, including selection and scroll position.
function moveBrowser(parent) {
  const list = byId("entry-list");
  const scroll = list.scrollTop;
  parent.append(byId("entry-browser"));
  list.scrollTop = scroll;
}

function showLens(lens, { refresh = false } = {}) {
  const [title, prompt, placeholder] = lensLabels[lens];
  if (!refresh && lens !== locationState.lens) {
    locationState.rootObjectId = locationState.stage = null;
    railSearch.value = dialogSearch.value = "";
    groupPicker.value = "all";
  }
  locationState.lens = lens;
  byId("browse-select").value = lens;
  byId("browse-select").disabled = false;
  for (const button of byId("lenses").children) {
    button.disabled = false;
    button.setAttribute("aria-pressed", String(button.dataset.lens === lens));
  }
  byId("rail-title").textContent = title;
  byId("entry-dialog-title").textContent = prompt;
  railSearch.disabled = false;
  railSearch.placeholder = dialogSearch.placeholder = placeholder;
  // Journeys and API routes use the same catalog. Keep at most one set
  // of entries per catalog, only for the currently displayed snapshot.
  const key = lens === "e2e" ? "api" : lens;
  if (!lensEntries.has(key)) lensEntries.set(key, entriesForLens(model, lens));
  entries = lensEntries.get(key);
  const match = entries.find(item => item.id === locationState.entryId);
  selectEntry(match || entries[0], { preserve: refresh && Boolean(match || !locationState.entryId) });
  renderEntries({ refreshGroups: true });
  if (!refresh) syncUrl();
}

function selectEntry(item, { preserve = false } = {}) {
  entry = item;
  locationState.entryId = item?.id;
  if (!preserve) locationState.rootObjectId = locationState.stage = null;
  byId("entry-picker-trigger").disabled = !entries.length;
  byId("entry-picker-trigger").setAttribute("aria-label", `${lensLabels[locationState.lens][1]} · ${item?.title || "No entries"}`);
  byId("flow-title").textContent = item?.title || "No entries";
  byId("system-state").hidden = Boolean(entry);
  byId("journey").hidden = !entry;
  if (!entry) {
    renderStatePanel(byId("system-state"), {
      mark: "0", title: "No entries in this view", message: "Choose another view to explore this snapshot.",
    });
    return;
  }
  if (!model.objects.has(locationState.rootObjectId)) locationState.rootObjectId = null;
  if (!preserve) document.querySelector(".flow-surface").scrollTop = 0;
  renderJourney(preserve);
}

function focusObject(object) {
  locationState.rootObjectId = object?.id || null;
  renderJourney();
  syncUrl();
  byId("flow-title").focus();
}

function renderJourney(preserve = false) {
  const { lens, rootObjectId, depth, showOutcomes } = locationState;
  const root = model.objects.get(rootObjectId);
  overview = root ? null : buildSelectedJourneyOverview(model, entry, lens);
  const flow = root ? buildVisibleFlow(model, { entry, lens, depth, showOutcomes, rootObjectId }) : overview.flow;
  const title = byId("flow-title");
  title.replaceChildren(technicalLabel(root?.qualname || entry.title));
  if (!root && entry.method) title.prepend(methodBadge(entry.method));
  if (!root && entry.lifecycle === "planned") title.append(element("small", { className: "planned", text: "Planned · 501" }));
  byId("flow-eyebrow").textContent = root ? "Focused internal function" : [entry.groupLabel, entry.featureLabel].filter(Boolean).join(" / ");
  byId("flow-description").replaceChildren(technicalLabel(root ? sourceLocation(root) : entry.path || entry.subtitle));
  byId("step-count").textContent = flow.nodes.length;
  byId("link-count").textContent = flow.edgeCount;
  byId("sql-count").textContent = flow.sqlCount;
  byId("focus-controls").hidden = !root;
  byId("show-outcomes").checked = showOutcomes;
  for (const button of document.querySelectorAll("button[data-depth]")) {
    button.setAttribute("aria-pressed", String(button.dataset.depth === String(depth)));
    button.disabled = lens === "api";
  }
  const tabs = byId("journey-tabs");
  tabs.hidden = Boolean(root) || lens !== "e2e";
  tabs.replaceChildren();
  if (!tabs.hidden) {
    // Several source nodes can describe one API step. Count the same steps we display.
    const apiStage = overview.stages.find(stage => stage.id === "api");
    apiStage.steps = buildJourneyStageSteps(model, entry, overview, "api");
    for (const stage of overview.stages) {
      const total = stage.id === "response"
        ? overview.responses.success.length + overview.responses.sourceErrors.length
        : (stage.steps || stage.nodes).length;
      const unit = stage.id === "response" ? "path" : "step";
      const button = action("", () => {
        locationState.stage = stage.id;
        renderStage();
        syncUrl();
      }, lensIcons[stage.id], "journey-stage-toggle");
      button.dataset.journeyStage = stage.id;
      button.title = [stage.eyebrow, stage.title, stage.summary].join(" · ");
      button.setAttribute("aria-label", `Jump to ${stage.label}`);
      button.append(element("span", {}, [
        element("strong", { text: stage.label }),
        element("small", { text: total ? `${total} ${unit}${total === 1 ? "" : "s"}` : "Not reached" }),
      ]));
      tabs.append(button);
    }
  }
  const issues = overview?.issues.length || 0;
  byId("integrity").hidden = !issues;
  byId("integrity").textContent = `${issues} unclassified source relationship${issues === 1 ? "" : "s"}. Check the installed source.`;
  byId("flow-note").textContent = flow.truncated ? "Inspection limit reached. Only bounded source is shown." : "Branches show possible outcomes.";
  const digest = entry.route?.implementationDigest || entry.operation?.implementationDigest;
  byId("digest").textContent = digest ? `sha ${digest.slice(0, 9)}` : "";
  if (root) {
    steps = flow.nodes.map(node => sourceNarrativeStep(model, node, "source"));
    byId("step-title").textContent = "Call graph";
    renderFacts(null);
    renderSteps(preserve);
  } else {
    renderStage(preserve);
  }
}

function renderStage(preserve = false) {
  const stage = overview.stages.find(item => item.id === locationState.stage) || overview.stages[0];
  for (const button of byId("journey-tabs").children) {
    button.setAttribute("aria-pressed", String(button.dataset.journeyStage === stage.id));
  }
  stage.steps ??= buildJourneyStageSteps(model, entry, overview, stage.id);
  steps = stage.steps;
  byId("step-title").textContent = {
    internals: "Internal calls", database: "Database calls", api: "API steps", response: "Response paths",
  }[stage.id];
  renderFacts(stage);
  renderSteps(preserve);
}

function renderFacts(stage) {
  const facts = byId("entry-facts");
  const route = entry.route;
  const rows = element("dl");
  function fact(label, value) {
    if (value) rows.append(element("dt", { text: label }), element("dd", { text: value }));
  }
  if (!stage) {
    fact("Entry", entry.title);
    fact("Source", sourceLocation(model.objects.get(locationState.rootObjectId)));
  } else if (route) {
    const { responses } = overview;
    const body = route.request.bodyObjects.map(object => object.name);
    fact("Handler", route.endpoint.qualname);
    fact("Request", body.join(", ") || route.contract?.request.schemas.join(", ") || "No JSON body");
    fact("Success", responses.success.map(item => [item.status, ...item.schemas].join(" · ")).join(", ")
      || route.response.objects.map(object => object.name).join(", ") || route.response.statusCode);
    fact("Mapped errors", responses.sourceErrors.map(item => item.label).join(", ") || "None in source");
    const documented = new Map();
    for (const { status, schemas } of responses.documentedErrors) {
      const shape = schemas.join(", ");
      if (!documented.has(shape)) documented.set(shape, []);
      documented.get(shape).push(status);
    }
    for (const [shape, statuses] of documented) {
      fact("Documented errors", [statuses.join(", "), shape].filter(Boolean).join(" · "));
    }
    if (stage.nodes.length && stage.id !== "api") fact(stage.label, stage.summary);
  } else if (entry.operation) {
    fact("Contract", entry.operation.contract.qualname);
    fact("Parameters", entry.operation.parameters.map(item => `${item.name}: ${item.annotation}`).join(", ") || "None");
    fact("Returns", entry.operation.returnAnnotation);
    for (const route of entry.operation.callers) {
      rows.append(element("dt", { text: "Caller" }), element("dd", {}, element("a", {
        text: `${route.method} ${route.path}`, attrs: { href: `/api-map?entry=${encodeURIComponent(route.id)}` },
      })));
    }
  } else {
    fact("Component", entry.component.implementation.qualname);
    fact("Methods", stage.summary);
  }
  facts.replaceChildren(element("h3", { text: stage && route ? "Route contract" : "Source context" }), rows);
}

function stepButton(step, index, matches) {
  const evidence = step.evidence[0];
  const name = evidence?.call?.resolution === "inline-sql"
    ? evidence.query.sql : evidence?.query?.name || evidence?.object?.qualname;
  const button = action("", () => {
    if (selected?.button === button && !sourceTrigger) {
      closeDetail();
      return;
    }
    selectStep(step, button);
    if (inlineDetail.matches) button.scrollIntoView({ block: "start" });
  }, null, "step-button");
  button.setAttribute("aria-expanded", "false");
  button.setAttribute("aria-controls", "source-inspector");
  const eyebrow = element("small", { text: step.eyebrow });
  if (matches) {
    const direct = matches.has(step);
    eyebrow.append(element("span", {
      className: direct ? "step-match" : "step-parent",
      text: direct ? "Match" : "Parent",
    }));
  }
  button.append(
    element("span", { className: "step-number", text: String(index + 1).padStart(2, "0") }),
    element("span", { className: "step-copy" }, [
      eyebrow,
      element("strong", { text: step.title }),
      element("code", { text: name || step.summary }),
    ]),
    icon("expand"),
  );
  return element("li", { dataset: { kind: step.kind, level: Math.min(step.depth || 0, 3) } }, button);
}

function renderSteps(preserve = false) {
  if (!preserve) stepSearch.value = "";
  const { visible, matches } = filterSteps(steps, stepSearch.value);
  const choices = matches ? [...matches] : visible;
  const chosen = (preserve && choices.find(step => step.id === selected?.step.id)) || choices[0];
  // On small screens the same inspector lives inside the selected list item.
  byId("journey-track").append(inspector);
  closeDetail();
  const list = byId("flow-list");
  list.replaceChildren(...visible.map((step, index) => stepButton(step, index, matches)));
  byId("step-count-visible").textContent = matches
    ? `${matches.size} of ${steps.length} matched` : steps.length;
  const state = byId("step-state");
  state.hidden = Boolean(visible.length);
  document.querySelector(".step-scroll").scrollTop = 0;
  if (chosen) {
    const button = list.children[visible.indexOf(chosen)].firstElementChild;
    selectStep(chosen, button);
    if (preserve && !inlineDetail.matches) button.scrollIntoView({ block: "nearest" });
    return;
  }
  const db = locationState.stage === "database" && !locationState.rootObjectId;
  const filtering = Boolean(stepSearch.value.trim());
  renderStatePanel(state, {
    mark: filtering ? "0" : "–",
    title: filtering ? "No matching steps in this area" : db ? "No PostgreSQL call" : "No source steps in this area",
    message: filtering ? "Try another name or clear the filter." : db
      ? "This path does not cross the installed PostgreSQL gateway." : "Choose another area or entry to continue.",
    action: filtering ? action("Clear filter", () => {
      stepSearch.value = "";
      renderSteps();
      stepSearch.focus();
    }) : null,
  });
}

function placeInspector() {
  if (!selected) return;
  const container = inlineDetail.matches ? selected.button.parentElement : byId("journey-track");
  if (inspector.parentElement !== container) container.append(inspector);
}

function inspectorCloseLabel(label) {
  const button = byId("close-source-inspector");
  button.setAttribute("aria-label", label);
  button.dataset.uiTooltip = label;
}

function closeDetail() {
  selected?.button.setAttribute("aria-expanded", "false");
  selected = sourceTrigger = null;
  inspector.hidden = true;
  byId("source-inspector-body").replaceChildren();
}

function selectStep(step, button) {
  selected?.button.setAttribute("aria-expanded", "false");
  selected = { step, button };
  button.setAttribute("aria-expanded", "true");
  placeInspector();
  inspector.hidden = false;
  sourceTrigger = null;
  byId("source-inspector-title").textContent = "Step details";
  inspectorCloseLabel("Close step details");
  const body = byId("source-inspector-body");
  const actions = element("div", { className: "definition-actions" });
  const nodes = new Map(step.evidence.map(node => [node.query?.id || node.object.id, node]));
  for (const node of nodes.values()) {
    const label = node.query ? "Open SQL" : `Open ${node.object.qualname || node.object.name} source`;
    const source = action(!node.query && nodes.size === 1 ? "Open source" : label,
      () => openSource(node, source), node.query ? "sql" : "views");
    source.setAttribute("aria-label", label);
    actions.append(source);
  }
  const object = step.evidence[0]?.object;
  if (step.key && object && object.id !== locationState.rootObjectId) {
    actions.append(action("Focus here", () => focusObject(object), "fit"));
  }
  const summary = element("section", { className: "detail-summary" }, [
    element("h3", { text: step.title }),
    element("code", { text: step.summary }),
    actions,
  ]);
  body.replaceChildren(summary, renderDataFlow(step.dataFlow));
  const call = step.evidence[0]?.call;
  if (call && step.key) {
    body.append(element("code", { className: "call-site", text: [call.expression, call.line && `line ${call.line}`,
      call.repeatCount > 1 && `Repeated at lines ${call.lines.join(", ")}`].filter(Boolean).join(" · ") }));
  }
  body.append(element("p", { className: "explanation", text: step.explanation }));
  if (step.nextStage) {
    const target = byId("journey-tabs").querySelector(`[data-journey-stage="${step.nextStage}"]`);
    body.append(action(`Continue into ${target.querySelector("strong").textContent}`, () => {
      target.click();
      target.focus();
    }, "later", "ui-button primary"));
  }
  body.scrollTop = 0;
}

function openSource(node, trigger) {
  sourceTrigger = trigger;
  const title = byId("source-inspector-title");
  const body = byId("source-inspector-body");
  const { query, object } = node;
  inspectorCloseLabel("Close source inspector");
  title.textContent = query ? "SQL inspector" : "Source inspector";
  const summary = element("section", { className: "detail-summary" });
  body.replaceChildren(summary);
  if (query) {
    summary.append(
      element("h3", { text: query.name }),
      element("p", { text: `${query.statement} · ${query.placeholderCount} parameter placeholders` }),
      element("code", { text: `Catalog sources · ${query.catalogObjects.join(", ") || "None"}` }),
    );
    body.append(codeBlock({ text: query.sql, label: `${query.location.path}:${query.location.definitionLine || "?"}`, language: "sql" }));
    if (query.truncated) body.append(element("p", { text: "SQL truncated by the inspection limit." }));
  } else {
    summary.append(element("h3", {}, technicalLabel(object.qualname)), element("code", { text: `${object.kind} · ${sourceLocation(object)}` }));
    if (locationState.rootObjectId !== object.id) summary.append(action("Focus here", () => focusObject(object), "fit"));
    const calls = model.system.callables.get(object.id)?.calls || [];
    const targets = new Set(calls.map(call => call.object));
    const callers = [...model.system.callables.values()].filter(item => item.calls.some(call => call.object.id === object.id));
    const links = element("section", { className: "relationships" }, element("h3", { text: "Relationships" }));
    for (const caller of callers) links.append(action(`Caller · ${caller.object.qualname}`, () => focusObject(caller.object), "earlier"));
    for (const target of targets) links.append(action(`Calls · ${target.qualname}`, () => focusObject(target), "later"));
    if (!callers.length && !targets.size) links.append(element("p", { text: "No first-party relationships found." }));
    body.append(sourceDefinitionContent(object), links);
  }
  body.scrollTop = 0;
  title.focus();
}

function dismissInspector() {
  if (sourceTrigger) {
    const index = [...sourceTrigger.parentElement.children].indexOf(sourceTrigger);
    selectStep(selected.step, selected.button);
    inspector.querySelector(".definition-actions").children[index].focus();
  } else if (selected) {
    selected.button.focus();
    closeDetail();
  }
}

function moveFocus(event, selector) {
  const { key, currentTarget, target } = event;
  if (!["ArrowDown", "ArrowUp", "Home", "End"].includes(key) || !target.matches(selector)) return;
  const buttons = [...currentTarget.querySelectorAll(selector)];
  const index = buttons.indexOf(target);
  const next = key === "Home" ? 0 : key === "End" ? buttons.length - 1 : index + (key === "ArrowUp" ? -1 : 1);
  event.preventDefault();
  buttons[next]?.focus();
}

function bindControls() {
  initializeUi();
  const browse = byId("browse-select");
  for (const option of browse.options) {
    const lens = option.value;
    const button = action(option.text, () => showLens(lens), lensIcons[lens], "lens");
    button.dataset.lens = lens;
    button.disabled = true;
    byId("lenses").append(button);
  }
  browse.onchange = () => showLens(browse.value);
  document.querySelectorAll(".ui-search").forEach(label => label.prepend(icon("search")));
  const picker = byId("entry-picker-trigger");
  picker.prepend(icon("search"));
  picker.onclick = () => {
    dialog.showModal();
    moveBrowser(dialog.querySelector(".ui-dialog__shell"));
    dialogSearch.focus();
    dialogSearch.select();
  };
  dialog.onclose = () => {
    moveBrowser(document.querySelector(".entry-rail"));
    picker.focus({ preventScroll: true });
  };
  dialog.onclick = event => { if (event.target === dialog) dialog.close(); };
  byId("close-entry-dialog").onclick = () => dialog.close();
  for (const search of [railSearch, dialogSearch]) {
    search.oninput = () => {
      railSearch.value = dialogSearch.value = search.value;
      renderEntries();
    };
    search.onkeydown = event => {
      if (event.key === "ArrowDown") {
        event.preventDefault();
        byId("entry-list").querySelector("button")?.focus();
      }
    };
  }
  groupPicker.onchange = () => renderEntries();
  byId("entry-list").onkeydown = event => moveFocus(event, ".entry-button");
  byId("flow-list").onkeydown = event => {
    if (event.key === "ArrowRight" && event.target.matches(".step-button")) {
      event.preventDefault();
      if (event.target !== selected?.button) event.target.click();
      byId("source-inspector-title").focus();
    } else moveFocus(event, ".step-button");
  };
  stepSearch.onkeydown = event => {
    if (event.key === "ArrowDown" || event.key === "Enter") {
      event.preventDefault();
      selected?.button.focus();
    }
  };
  stepSearch.oninput = () => renderSteps(true);
  byId("show-outcomes").onchange = event => {
    locationState.showOutcomes = event.target.checked;
    renderJourney(true);
    syncUrl();
  };
  for (const button of document.querySelectorAll("button[data-depth]")) {
    button.onclick = () => {
      locationState.depth = button.dataset.depth === "all" ? "all" : Number(button.dataset.depth);
      renderJourney(true);
      syncUrl();
    };
  }
  byId("reset-focus").onclick = () => focusObject(null);
  byId("close-source-inspector").onclick = dismissInspector;
  byId("journey-track").onkeydown = event => {
    if (event.key === "Escape" && event.target !== stepSearch) dismissInspector();
    if (event.key === "ArrowLeft" && event.target === byId("source-inspector-title")) selected?.button.focus();
  };
  inlineDetail.addEventListener("change", placeInspector);
  byId("refresh-system").onclick = loadSystem;
  document.addEventListener("visibilitychange", () => {
    if (document.visibilityState === "visible") loadSystem();
    else {
      clearTimeout(refreshTimer);
      activeRequest?.abort();
    }
  });
}

let fingerprint;
let refreshTimer;
let activeRequest;

async function readSnapshot(signal) {
  // Only validate a model that was successfully built and displayed. Keep
  // requestJson's no-store, same-origin, timeout and sign-in handling.
  const validator = fingerprint && `W/"${fingerprint}"`;
  try {
    return await requestJson("/_developer/inspection", {
      signal,
      fetcher: (path, options) => {
        if (validator) options.headers["If-None-Match"] = validator;
        return fetch(path, options);
      },
    });
  } catch (error) {
    // requestJson reports non-2xx responses (including 304) as ApiError.
    if (validator && error.status === 304) return undefined;
    throw error;
  }
}

async function loadSystem() {
  if (document.hidden || (activeRequest && !activeRequest.signal.aborted)) return;
  const controller = new AbortController();
  activeRequest = controller;
  const refresh = byId("refresh-system");
  const status = byId("inspection-status");
  setControlLoading(refresh, true, { loadingLabel: "Refreshing system map" });
  try {
    const snapshot = await readSnapshot(controller.signal);
    if (controller.signal.aborted) return;
    if (snapshot !== undefined) {
      if (snapshot?.schemaVersion !== 1 || snapshot.generation !== "application-startup" ||
          typeof snapshot.snapshotId !== "string" || !/^[a-f0-9]{64}$/.test(snapshot.snapshotId)) {
        throw new Error("The server returned an unsupported inspection snapshot.");
      }
      if (snapshot.snapshotId !== fingerprint) {
        const { system, routes, database, openapi } = snapshot.documents;
        model = buildSystemMapModel(system, routes, database, openapi);
        lensEntries.clear();
        showLens(locationState.lens, { refresh: true });
        fingerprint = snapshot.snapshotId;
      }
    }
    const time = new Date().toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit" });
    status.classList.remove("error");
    status.textContent = `${model.system.analysis.generation === "application-startup" ? "Startup snapshot" : "Source-derived"} · ${time}`;
  } catch (error) {
    if (controller.signal.aborted) return;
    status.classList.add("error");
    if (fingerprint && ![401, 403, 404].includes(error.status)) {
      status.textContent = "Refresh failed · showing last snapshot";
    } else {
      if (fingerprint) {
        // A revoked session must not retain the previous source tree or search results.
        document.body.replaceChildren();
        if (error.status !== 401) location.reload();
        return;
      }
      status.textContent = "Snapshot unavailable";
      const retry = action("Try again", () => {
        retry.disabled = true;
        refresh.focus();
        loadSystem();
      }, "refresh");
      byId("journey").hidden = true;
      byId("system-state").hidden = false;
      renderStatePanel(byId("system-state"), {
        variant: "error", mark: "!", title: "System map unavailable", action: retry,
        message: error.status === 404 ? "Developer inspection is disabled in this Schemii process." : error.message,
      });
    }
  } finally {
    if (activeRequest === controller) {
      activeRequest = null;
      setControlLoading(refresh, false);
      clearTimeout(refreshTimer);
      if (!document.hidden && refresh.isConnected) refreshTimer = setTimeout(loadSystem, 30_000);
    }
  }
}

async function setupNavigation() {
  const host = byId("product-navigation");
  try {
    const account = await currentAccount();
    installProductNavigation(host, { account });
    if (canAccessProduct(account, "schemii")) {
      const brand = byId("map-brand");
      brand.href = "/";
      brand.setAttribute("aria-label", "Return to Schemii");
    }
  } catch {
    host.replaceChildren(action("Reload apps", () => location.reload(), "refresh"));
  }
}

bindControls();
setupNavigation();
loadSystem();
