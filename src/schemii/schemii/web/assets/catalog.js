import { element, emptyPanel, normalizedSearch, replace } from "#common/dom.js";
import { createIconButton } from "#common/ui.js";
import { desiredViewColumnSummary } from "./view-analysis.js";
import { catalogViews } from "./workspace-state.js";
import { actionButton, metadataGrid, valueText } from "./catalog-fields.js";

const MAX_BROWSER_ITEMS = 250;

export function renderCatalogStats(container, catalog) {
  replace(container);
  if (!catalog) return;
  const entries = [
    ["Tables", catalog.tables.length],
    ["Views", catalog.views.length + catalog.materializedViews.length],
    ["Types", (catalog.types || []).length],
    ["Routines", catalog.functions.length],
    ["Triggers", catalog.triggers?.length ?? catalog.tables.reduce((total, table) => total + table.triggers.length, 0)],
  ];
  for (const [label, value] of entries) {
    const item = element("div");
    item.append(element("dt", { text: label }), element("dd", { text: value }));
    container.append(item);
  }
}

export function allViews(catalog) {
  return catalogViews(catalog).sort((left, right) => left.name.localeCompare(right.name));
}

function viewListEmpty(title, copy) {
  return element("div", { className: "view-list-empty", attrs: { role: "status" } }, [
    element("strong", { text: title }),
    element("span", { text: copy }),
  ]);
}

export function renderViewsList(container, { catalog, query = "", filter = "all", selectedName, onSelect }) {
  replace(container);
  if (!catalog) {
    container.append(viewListEmpty("No workspace loaded", "Open a workspace to browse its views."));
    return [];
  }
  const desired = catalog.source === "design";
  const needle = normalizedSearch(query);
  const views = allViews(catalog).filter(view => (filter === "all" || view.catalogKind === filter) && (!needle || `${view.namespace}.${view.name}`.toLocaleLowerCase().includes(needle)));
  if (!views.length) {
    container.append(viewListEmpty(
      query || filter !== "all" ? "No matching views" : "No views yet",
      query || filter !== "all"
        ? "Try a different search or filter."
        : desired
          ? "Create an ordinary or materialized view."
          : "The live catalog reported no views.",
    ));
    return views;
  }
  for (const view of views.slice(0, MAX_BROWSER_ITEMS)) {
    const button = element("button", {
      className: `view-list-button${view.name === selectedName ? " active" : ""}`,
      type: "button",
      attrs: { "aria-pressed": view.name === selectedName ? "true" : "false" },
      dataset: view.designId ? {
        changeObjectId: view.designId,
        changeRoot: "",
        changeField: "name kind definition populateOnCreate order",
      } : {},
    });
    const detail = desired
      ? `${view.catalogKind === "view" ? "Ordinary view" : "Materialized view"} · designed query`
      : `${view.catalogKind === "view" ? "Ordinary view" : "Materialized view"} · ${view.columns.length} ${view.columns.length === 1 ? "column" : "columns"}`;
    button.append(element("strong", { text: view.name, title: view.name }), element("span", { text: detail }));
    button.addEventListener("click", () => onSelect(view));
    container.append(button);
  }
  if (views.length > MAX_BROWSER_ITEMS) container.append(element("p", { className: "none-reported", text: `Showing the first ${MAX_BROWSER_ITEMS} of ${views.length} matching views. Refine the search to narrow the list.` }));
  return views;
}

export function renderFunctions(container, catalog, query = "", { onEdit = null, onDelete = null } = {}) {
  replace(container);
  if (!catalog) {
    container.append(emptyPanel("FN", "No catalog loaded", "Open a workspace to browse functions and procedures."));
    return { shown: 0, matching: 0 };
  }
  const needle = normalizedSearch(query);
  const routines = catalog.functions.filter(routine => !needle || `${routine.namespace}.${routine.name} ${routine.language} ${routine.kind} ${routine.arguments} ${routine.returnType || ""} ${routine.definition}`.toLocaleLowerCase().includes(needle));
  if (!routines.length) {
    const source = catalog.source === "design" ? "design contains" : "live catalog reported";
    container.append(emptyPanel("0", "No matching routines", query ? "No routine matches this search." : `The ${source} no functions or procedures.`));
    return { shown: 0, matching: 0 };
  }
  const visible = routines.slice(0, MAX_BROWSER_ITEMS);
  for (const routine of visible) {
    const wrapper = element("details", {
      className: "catalog-object",
      dataset: routine.designId ? { changeObjectId: routine.designId, changeRoot: "" } : {},
    });
    const summary = element("summary");
    const identity = element("span");
    identity.append(element("strong", { text: `${routine.namespace}.${routine.name}(${routine.identityArguments})` }), element("small", { text: `${routine.kind} · ${routine.language}` }));
    summary.append(identity, element("span", { className: "object-kind", text: routine.kind }));
    const body = element("div", { className: "catalog-object-body" });
    const metadata = element("dl");
    for (const [label, value] of [["Arguments", routine.arguments], ["Returns", routine.returnType], ["Language", routine.language]]) metadata.append(element("dt", { text: label }), element("dd", { text: valueText(value) }));
    body.append(metadata, element("pre", { className: "routine-definition", text: routine.definition }));
    if (routine.designId && (onEdit || onDelete)) {
      const actions = element("div", { className: "catalog-object-actions" });
      if (onEdit) {
        const edit = createIconButton({ icon: "edit", label: `Edit ${routine.name}`, tooltip: "Edit source", className: "compact" });
        edit.addEventListener("click", () => onEdit(routine));
        actions.append(edit);
      }
      if (onDelete) {
        const remove = createIconButton({ icon: "delete", label: `Delete ${routine.name}`, tooltip: "Delete routine", className: "compact danger" });
        remove.addEventListener("click", () => onDelete(routine));
        actions.append(remove);
      }
      body.append(actions);
    }
    wrapper.append(summary, body);
    container.append(wrapper);
  }
  if (routines.length > visible.length) container.append(element("p", { className: "none-reported", text: `Showing the first ${visible.length} of ${routines.length} matching routines. Refine the search to narrow the list.` }));
  return { shown: visible.length, matching: routines.length };
}

export function renderTypes(container, catalog, query = "", filter = "all", { onEdit = null, onDelete = null } = {}) {
  replace(container);
  if (!catalog) {
    container.append(emptyPanel("TYPE", "No catalog loaded", "Open a local or imported design to browse its custom types."));
    return { shown: 0, matching: 0, total: 0 };
  }
  const available = catalog.types || [];
  const needle = normalizedSearch(query);
  const types = available.filter(designType => {
    if (filter !== "all" && designType.kind !== filter) return false;
    const checks = (designType.checks || []).map(check => `${check.name || ""} ${check.expression}`).join(" ");
    const searchable = `${designType.kind} ${designType.name} ${(designType.enumValues || []).join(" ")} ${designType.baseType || ""} ${designType.defaultExpression || ""} ${checks} ${designType.definition}`;
    return !needle || searchable.toLocaleLowerCase().includes(needle);
  });
  if (!types.length) {
    const message = query || filter !== "all"
      ? "No custom types match this search and filter."
      : catalog.source === "design"
        ? "This design has no enums or domains yet."
        : "Custom-type browsing is not available for this live catalog.";
    container.append(emptyPanel("0", "No matching types", message));
    return { shown: 0, matching: 0, total: available.length };
  }

  const visible = types.slice(0, MAX_BROWSER_ITEMS);
  for (const kind of ["enum", "domain"]) {
    const group = visible.filter(designType => designType.kind === kind);
    if (!group.length) continue;
    const section = element("section", { className: "catalog-object-group" });
    section.append(element("h3", { text: `${kind === "enum" ? "Enums" : "Domains"} · ${group.length}` }));
    for (const designType of group) {
      const wrapper = element("details", {
        className: "catalog-object type-object",
        dataset: designType.designId ? { changeObjectId: designType.designId, changeRoot: "" } : {},
      });
      const summary = element("summary");
      const identity = element("span");
      const summaryDetail = kind === "enum"
        ? `${designType.enumValues.length} ${designType.enumValues.length === 1 ? "value" : "values"}`
        : `Based on ${designType.baseType}`;
      identity.append(
        element("strong", { text: designType.name }),
        element("small", { text: summaryDetail }),
      );
      summary.append(identity, element("span", { className: "object-kind", text: kind }));
      const body = element("div", { className: "catalog-object-body" });
      if (kind === "enum") {
        body.append(element("div", { className: "type-enum-values" }, designType.enumValues.map(value => (
          element("code", { text: value, title: value })
        ))));
      } else {
        body.append(metadataGrid([
          ["Base type", designType.baseType],
          ["Default", designType.defaultExpression],
          ["Not null", designType.notNull],
          ["Collation", designType.collation],
        ]));
        if (designType.checks.length) {
          const checks = element("div", { className: "type-domain-checks" });
          checks.append(element("strong", { text: `Checks · ${designType.checks.length}` }));
          for (const check of designType.checks) {
            checks.append(element("code", { text: `${check.name ? `${check.name}: ` : ""}${check.expression}` }));
          }
          body.append(checks);
        }
      }
      body.append(element("pre", { className: "routine-definition", text: designType.definition }));
      if (designType.designId && (onEdit || onDelete)) {
        const actions = element("div", { className: "catalog-object-actions" });
        if (onEdit) {
          const edit = createIconButton({ icon: "edit", label: `Edit ${designType.name}`, tooltip: "Edit source", className: "compact" });
          edit.addEventListener("click", () => onEdit(designType));
          actions.append(edit);
        }
        if (onDelete) {
          const remove = createIconButton({ icon: "delete", label: `Delete ${designType.name}`, tooltip: "Delete type", className: "compact danger" });
          remove.addEventListener("click", () => onDelete(designType));
          actions.append(remove);
        }
        body.append(actions);
      }
      wrapper.append(summary, body);
      section.append(wrapper);
    }
    container.append(section);
  }
  if (types.length > visible.length) container.append(element("p", { className: "none-reported", text: `Showing the first ${visible.length} of ${types.length} matching types. Refine the search to narrow the list.` }));
  return { shown: visible.length, matching: types.length, total: available.length };
}

function objectDescriptors(catalog, getViewAnalysis) {
  const objects = [];
  const hasTopLevelTriggers = Array.isArray(catalog.triggers);
  for (const table of catalog.tables) {
    objects.push({ designId: table.designId, kind: table.kind, name: `${table.namespace}.${table.name}`, meta: `${table.columns.length} columns`, target: "table", table: table.name });
    if (table.primaryKey) objects.push({ designId: table.primaryKey.designId, kind: "primary key", name: table.primaryKey.name, meta: table.primaryKey.definition, target: "table", table: table.name });
    for (const constraint of [...table.uniqueConstraints, ...table.checks, ...table.notNullConstraints, ...table.exclusionConstraints]) objects.push({ designId: constraint.designId, kind: "constraint", name: constraint.name, meta: constraint.definition, target: "table", table: table.name });
    for (const index of table.indexes) objects.push({ designId: index.designId, kind: "index", name: index.name, meta: index.definition, target: "table", table: table.name });
    if (!hasTopLevelTriggers) {
      for (const trigger of table.triggers) objects.push({ designId: trigger.designId, kind: "trigger", name: trigger.name, meta: trigger.definition, target: "table", table: table.name });
    }
  }
  for (const key of catalog.relationships) objects.push({
    designId: key.designId, kind: "foreign key", name: key.name, target: "table", table: key.sourceTable,
    meta: `${key.sourceNamespace}.${key.sourceTable} (${key.sourceColumns.join(", ")}) → ${key.targetNamespace}.${key.targetTable} (${key.targetColumns.join(", ")})`,
  });
  for (const view of allViews(catalog)) objects.push({
    designId: view.designId,
    kind: view.catalogKind,
    name: `${view.namespace}.${view.name}`,
    meta: catalog.source === "design"
      ? desiredViewColumnSummary(getViewAnalysis?.(view))
      : `${view.columns.length} columns`,
    target: "view",
    view,
  });
  for (const routine of catalog.functions) objects.push({ designId: routine.designId, kind: routine.kind, name: `${routine.namespace}.${routine.name}(${routine.identityArguments})`, meta: routine.language, target: "routine" });
  for (const trigger of catalog.triggers || []) objects.push({
    designId: trigger.designId,
    kind: "trigger",
    name: `${trigger.relationName}.${trigger.name}`,
    meta: `${trigger.timing.replaceAll("_", " ")} ${trigger.events.join(" or ")} · ${trigger.orientation}`,
    target: "trigger",
    trigger,
  });
  for (const designType of catalog.types || []) objects.push({
    designId: designType.designId,
    kind: designType.kind,
    name: designType.name,
    meta: designType.kind === "enum" ? designType.enumValues.join(", ") : designType.baseType,
    target: "type",
    designType,
  });
  return objects.sort((left, right) => left.kind.localeCompare(right.kind) || left.name.localeCompare(right.name));
}

export function renderObjects(container, catalog, query = "", onOpen, {
  getViewAnalysis = null,
  onAnalyzeView = null,
  onRetryViewAnalysis = null,
} = {}) {
  const viewUpdates = new Map();
  const updateViewAnalysis = (viewId, analysisState) => viewUpdates.get(viewId)?.(analysisState);
  const expandedIds = new Set(Array.from(
    container.querySelectorAll("details.catalog-object[open]"),
    node => node.dataset.changeObjectId,
  ));
  replace(container);
  if (!catalog) {
    container.append(emptyPanel("DB", "No catalog loaded", "Open a workspace to browse its database objects."));
    return { shown: 0, matching: 0, updateViewAnalysis };
  }
  const needle = normalizedSearch(query);
  const objects = objectDescriptors(catalog, getViewAnalysis).filter(item => !needle || `${item.kind} ${item.name} ${item.meta}`.toLocaleLowerCase().includes(needle));
  if (!objects.length) {
    container.append(emptyPanel("0", "No matching objects", "No workspace objects match this search."));
    return { shown: 0, matching: 0, updateViewAnalysis };
  }
  const visible = objects.slice(0, MAX_BROWSER_ITEMS);
  for (const object of visible) {
    let analysisState = null;
    if (catalog.source === "design" && object.target === "view") {
      analysisState = getViewAnalysis?.(object.view);
      if (!analysisState || analysisState.status === "idle") onAnalyzeView?.(object.view);
      analysisState = getViewAnalysis?.(object.view);
      object.meta = desiredViewColumnSummary(analysisState);
    }
    const wrapper = element("details", {
      className: "catalog-object",
      dataset: object.designId ? { changeObjectId: object.designId, changeRoot: "" } : {},
    });
    if (object.designId && expandedIds.has(object.designId)) wrapper.open = true;
    const summary = element("summary");
    const identity = element("span");
    const summaryText = element("small", { text: object.meta });
    identity.append(element("strong", { text: object.name }), summaryText);
    summary.append(identity, element("span", { className: "object-kind", text: object.kind.replaceAll("_", " ") }));
    const body = element("div", { className: "catalog-object-body" });
    const metadata = metadataGrid([["Type", object.kind], ["Identity", object.name], ["Catalog detail", object.meta]]);
    body.append(metadata);
    if (object.target === "table") {
      body.append(actionButton("Show table inspector", () => onOpen(object)));
    } else if (object.target === "view") {
      body.append(actionButton("Open view definition", () => onOpen(object)));
      if (catalog.source === "design") {
        let retryAction = null;
        const update = next => {
          const text = desiredViewColumnSummary(next);
          summaryText.textContent = text;
          metadata.lastElementChild.lastElementChild.textContent = text;
          if (next?.status === "error" && onRetryViewAnalysis) {
            if (!retryAction) {
              retryAction = actionButton("Retry column analysis", () => onRetryViewAnalysis(object.view));
              body.append(retryAction);
            }
          } else {
            retryAction?.remove();
            retryAction = null;
          }
        };
        viewUpdates.set(object.designId, update);
        update(analysisState);
      }
    } else if (object.target === "routine") {
      body.append(actionButton("Open routines browser", () => onOpen(object)));
    } else if (object.target === "trigger") {
      const action = createIconButton({ icon: "edit", label: `Edit ${object.name}`, tooltip: "Edit trigger source", className: "compact" });
      action.addEventListener("click", () => onOpen(object));
      body.append(action);
    } else if (object.target === "type") {
      const action = element("button", { className: "ui-button compact", type: "button", text: "Open custom types" });
      action.addEventListener("click", () => onOpen(object));
      body.append(action);
    }
    wrapper.append(summary, body);
    container.append(wrapper);
  }
  if (objects.length > visible.length) container.append(element("p", { className: "none-reported", text: `Showing the first ${visible.length} of ${objects.length} matching objects. Refine the search to narrow the list.` }));
  return { shown: visible.length, matching: objects.length, updateViewAnalysis };
}
