import { element } from "./dom.js";
import { createIconButton } from "./ui.js";

export const MAX_PLAN_NODES = 500;
const MAX_DEPTH = 32, MAX_BYTES = 256 * 1024;
const engines = new Map([
  ["postgresql", ["PostgreSQL", "EXPLAIN (FORMAT JSON)"]],
  ["sqlite", ["SQLite", "EXPLAIN QUERY PLAN"]],
]);

function postgresPlan(source) {
  const decoded = typeof source === "string" ? JSON.parse(source) : source;
  if (Array.isArray(decoded) && decoded.length !== 1) return;
  const document = Array.isArray(decoded) ? decoded[0] : decoded;
  const nodes = [];
  function visit(value, parent, depth) {
    if (depth > MAX_DEPTH || nodes.length >= MAX_PLAN_NODES) throw new RangeError();
    const { Plans = [], ...details } = value;
    if (Object.keys(details).length > 128) throw new RangeError();
    const label = details["Node Type"];
    if (!Array.isArray(Plans) || typeof label !== "string" || !label.trim()) return false;
    const id = nodes.length + 1;
    const object = [details.Schema, details["Relation Name"]].filter(Boolean).join(".")
      || details["Index Name"] || details["CTE Name"];
    if (object != null && typeof object !== "string") return false;
    const loops = details["Actual Loops"];
    const metrics = {};
    for (const [name, key] of [
      ["Cost", "Total Cost"], ["Est. rows", "Plan Rows"], ["Loops", "Actual Loops"],
      ...(loops === 0 ? [] : [["Rows / loop", "Actual Rows"], ["ms / loop", "Actual Total Time"]]),
    ]) {
      if (Number.isFinite(details[key])) metrics[name] = details[key];
    }
    for (const [key, field] of Object.entries(details)) {
      if (typeof field === "object") details[key] = JSON.stringify(field);
    }
    nodes.push({ id, parent, label, object, details, metrics });
    return Plans.every(child => visit(child, id, depth + 1));
  }
  if (!visit(document.Plan, null, 1)) return;
  return { nodes, planningMs: document["Planning Time"], executionMs: document["Execution Time"] };
}

function sqlitePlan(columns, rows) {
  const names = ["id", "parent", "notused", "detail"];
  if (columns.length !== names.length || !names.every((name, i) => name === columns[i])) return;
  const children = new Map(), ids = new Set();
  for (const row of rows) {
    const [id, parent, , label] = row;
    if (row.length !== 4 || !Number.isSafeInteger(id) || id <= 0 || ids.has(id)
      || !Number.isSafeInteger(parent) || parent < 0 || typeof label !== "string" || !label.trim()) return;
    ids.add(id);
    // Preserve opaque native detail and sibling order, even when children precede their parent.
    if (!children.has(parent)) children.set(parent, []);
    children.get(parent).push({ id, parent: parent || null, label });
  }
  const nodes = [];
  function visit(parent, depth) {
    for (const node of children.get(parent) || []) {
      if (depth > MAX_DEPTH) throw new RangeError();
      nodes.push(node);
      visit(node.id, depth + 1);
    }
  }
  visit(0, 1);
  // A cycle or a missing parent leaves an unreachable component.
  if (nodes.length && nodes.length === rows.length) return { nodes };
}

// A versioned document is the sole input to the view, comparison and download.
// An incomplete native result must never look like a complete operation tree.
export function parseQueryPlan(page, engine) {
  const [, format] = engines.get(engine) || [];
  const plan = { version: 1, engine, format, nodes: [], raw: "", truncated: false };
  try {
    const columns = page.columns.map(column => column?.name ?? column);
    const rows = page.rows.slice(0, MAX_PLAN_NODES);
    const postgres = engine === "postgresql" && columns.length === 1 && columns[0] === "QUERY PLAN"
      && rows.length === 1 && rows[0].length === 1;
    const source = postgres ? rows[0][0] : { columns, rows };
    const raw = typeof source === "string" ? source : JSON.stringify(source);
    // encodeInto stops at a complete Unicode character, even for multibyte identifiers.
    const length = raw.length * 3 <= MAX_BYTES ? raw.length
      : new TextEncoder().encodeInto(raw, new Uint8Array(MAX_BYTES)).read;
    plan.raw = raw.slice(0, length);
    plan.truncated = Boolean(page.truncated || page.nextCursor || rows.length < page.rows.length || length < raw.length);
    if (!plan.truncated && (page.version === undefined || page.version === 1)) {
      const parsed = postgres ? postgresPlan(source) : engine === "sqlite" && sqlitePlan(columns, rows);
      if (parsed) Object.assign(plan, parsed);
    }
  } catch (error) {
    // A malformed plan is still useful evidence. Keep the bounded original.
    if (error instanceof RangeError || !plan.raw) plan.truncated = true;
  }
  return plan;
}

const number = new Intl.NumberFormat("en-US", { maximumFractionDigits: 3 }).format;

function estimateWarning(metrics) {
  const estimate = metrics["Est. rows"], actual = metrics["Rows / loop"];
  if (metrics.Loops === 0) return "Never executed";
  if (estimate === undefined || actual === undefined || estimate === actual) return;
  if (!actual || !estimate) return "Estimated and actual rows differ (one is zero)";
  const ratio = Math.max(actual / estimate, estimate / actual);
  if (ratio >= 10) return `Row estimate differs ${ratio.toFixed(1)}×`;
}

let branchId = 0;

// Native lists expose the hierarchy. Each disclosure owns only its child list.
function operations(plan, label) {
  const container = element("div", { className: "query-plan-workbench" });
  const tree = element("ul", { className: "query-plan-tree", attrs: { role: "list", "aria-label": `${label} operations` } });
  const properties = element("section", { className: "query-plan-properties", attrs: { tabindex: 0, "aria-label": "Operation details" } });
  const entries = new Map();
  let selected;
  function select(entry) {
    selected?.button.setAttribute("aria-pressed", "false");
    selected = entry;
    entry.button.setAttribute("aria-pressed", "true");
    const { label, metrics, details } = entry.node;
    const warning = estimateWarning(metrics);
    const values = element("dl");
    for (const [key, value] of Object.entries(details)) {
      values.append(element("dt", { text: key }), element("dd", { text: value }));
    }
    properties.replaceChildren(element("h4", { text: "Operation details" }),
      element("strong", { text: label }), values);
    if (warning) values.before(element("p", { className: "query-plan-warning", text: warning }));
    properties.scrollTop = 0;
  }
  function expand(entry, open) {
    const { toggle, children, node } = entry;
    if (!open) {
      if (children.contains(document.activeElement)) toggle.focus();
      if (selected && children.contains(selected.button)) select(entry);
    }
    children.hidden = !open;
    const action = `${open ? "Collapse" : "Expand"} ${node.label}`;
    toggle.setAttribute("aria-expanded", String(open));
    toggle.setAttribute("aria-label", action);
    toggle.dataset.uiTooltip = action;
  }
  function branch(entry) {
    if (!entry.children) {
      const id = `query-plan-branch-${++branchId}`;
      entry.children = element("ul", { attrs: { id, role: "list" } });
      entry.item.append(entry.children);
      entry.toggle = createIconButton({ icon: "expand", label: "Collapse", className: "query-plan-toggle" });
      entry.toggle.setAttribute("aria-controls", id);
      entry.toggle.onclick = () => expand(entry, entry.children.hidden);
      entry.row.prepend(entry.toggle);
      expand(entry, true);
    }
    return entry.children;
  }
  for (const node of plan.nodes) {
    const item = element("li");
    const row = element("div", { className: "query-plan-operation" });
    const entry = { node, row, item };
    entries.set(node.id, entry);
    const list = node.parent === null ? tree : branch(entries.get(node.parent));
    list.append(item);
    item.append(row);
    if (!node.details) {
      row.append(element("span", { className: "query-plan-label", text: node.label }));
      continue;
    }
    const button = element("button", { className: "query-plan-label", type: "button", attrs: { "aria-pressed": "false" } });
    entry.button = button;
    button.onclick = () => select(entry);
    button.append(element("strong", { text: node.label }));
    if (node.object) button.append(element("span", { text: node.object }));
    for (const [key, value] of Object.entries(node.metrics)) {
      button.append(element("span", { className: "query-plan-metric", text: `${key} ${number(value)}` }));
    }
    row.append(button);
    if (!selected) select(entry);
  }
  container.append(tree);
  if (selected) container.append(properties);
  const branches = [...entries.values()].filter(entry => entry.toggle);
  return { container, expandable: !!branches.length, expandAll(open) {
    for (const entry of branches) expand(entry, open);
  } };
}

export function downloadArtifact(filename, value, type = "application/json") {
  const url = URL.createObjectURL(value instanceof Blob ? value : new Blob([JSON.stringify(value, null, 2)], { type }));
  const link = element("a", { attrs: { href: url, download: filename } });
  link.click();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}

function source(label, text, open = false) {
  const details = element("details", { className: "query-plan-source" }, [
    element("summary", { text: label }), element("pre", { text, attrs: { tabindex: 0 } }),
  ]);
  details.open = open;
  return details;
}

export function createQueryPlanView(record, { comparison = null, onCompare = null, canDownload = null } = {}) {
  const root = element("article", { className: "query-plan-view", attrs: { "aria-label": "Execution plan" } });
  const toolbar = element("div", { className: "query-plan-toolbar" }, [element("strong", { text: "Execution plan" })]);
  const columns = element("div", { className: "query-plan-columns" });
  const trees = [];
  for (const entry of comparison && comparison !== record ? [comparison, record] : [record]) {
    const { plan } = entry;
    const label = entry === record ? "Current plan" : "Saved plan";
    const engine = engines.get(plan.engine)?.[0] || plan.engine || "Unknown engine";
    const summary = element("div", { className: "query-plan-summary" }, [element("strong", {
      text: `${label} · ${engine} · ${entry.analyze ? "Measured" : "Estimated"}`,
    })]);
    for (const [name, ms] of [["Planning", plan.planningMs], ["Execution", plan.executionMs]]) {
      if (Number.isFinite(ms)) summary.append(element("span", { text: `${name} ${number(ms)} ms` }));
    }
    const column = element("section", { attrs: { "aria-label": label } }, [summary]);
    const showTree = plan.version === 1 && !plan.truncated && plan.nodes.length;
    if (showTree) {
      const tree = operations(plan, label);
      if (tree.expandable) trees.push(tree);
      column.append(tree.container);
      if (plan.nodes.some(node => node.metrics?.Cost !== undefined)) {
        column.append(element("p", { className: "query-plan-note", text: "Cost is a planner estimate in database units." }));
      }
    } else {
      column.append(element("p", { className: "query-plan-warning", attrs: { role: "status" },
        text: plan.truncated ? "Plan incomplete or too large. Raw output may be truncated."
          : "Unrecognized plan format. Showing the raw output." }));
    }
    const context = entry.sessionContext ? "Current PostgreSQL session and transaction settings."
      : "Fresh read-only snapshot.";
    const sql = source("SQL and execution settings", [
      context, entry.sql, entry.settings && JSON.stringify(entry.settings, null, 2),
    ].filter(Boolean).join("\n\n"));
    column.append(sql, source(`Raw ${engine} ${plan.format || "output"}`, plan.raw, !showTree));
    columns.append(column);
  }
  const action = (icon, label, onclick) => {
    const button = createIconButton({ icon, label, className: "compact" });
    button.onclick = onclick;
    toolbar.append(button);
    return button;
  };
  if (trees.length) {
    action("fit", "Expand all", () => trees.forEach(tree => tree.expandAll(true)));
    action("minimize", "Collapse all", () => trees.forEach(tree => tree.expandAll(false)));
  }
  action("download", "Export plan + SQL", () => {
    if (!canDownload || canDownload(record)) downloadArtifact("query-plan.json", record);
  });
  if (onCompare) {
    const compare = action("pin", "Keep for comparison", () => {
      compare.setAttribute("aria-pressed", "true");
      onCompare(record);
    });
    compare.setAttribute("aria-pressed", String(comparison === record));
  }
  root.append(toolbar, columns);
  return root;
}
