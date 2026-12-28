import { element, emptyPanel, formatTimestamp, replace } from "#common/dom.js";
import { CatalogCanvas } from "./canvas.js";
import { coverageWarnings } from "./snapshot-coverage.js";
import { DockPane } from "./ui.js";
import { createTableBrowser } from "./workspace-browser.js";
import { catalogTableId } from "./workspace-state.js";

// Only SchemaModel.tables and SchemaModel.views have persisted positions.
const tableKinds = new Set(["table", "partitioned_table", "foreign_table"]);

// The native SQLite inspector also reports CREATE UNIQUE INDEX entries.
// A partial index or an expression does not prove the listed columns unique.
function uniqueKeys(object, indexes) {
  const keys = [...object.uniqueConstraints];
  for (const name of object.indexes || []) {
    const index = indexes.get(name);
    if (index?.origin !== "c" || !index.unique || index.partial) continue;
    const terms = index.terms.filter(term => term.key);
    if (terms.length && terms.every(term => term.cid >= 0 && term.name !== null)) {
      keys.push({ name, columns: terms.map(term => term.name) });
    }
  }
  return keys;
}

export function snapshotDiagram(catalog) {
  const { namespace } = catalog;
  const indexes = new Map(catalog.objects.filter(object => object.index).map(object => [object.name, object.index]));
  const tables = [];
  const relations = new Map();
  const objects = catalog.objects.map(object => {
    const { name, kind } = object;
    const card = tableKinds.has(kind) || kind === "view";
    const columns = object.columns || [];
    const id = card ? catalogTableId({ namespace, name }) : JSON.stringify([kind, name]);
    const entry = { id, name, kind, columns, object, card, relationships: [] };
    if (card) {
      const label = object.virtual ? "Virtual" : kind[0].toUpperCase() + kind.slice(1).replaceAll("_", " ");
      const summary = object.columns == null ? "Columns unavailable"
        : `${columns.length} ${columns.length === 1 ? "column" : "columns"}`;
      tables.push({
        namespace, name, columnSummary: `${label} · ${summary}`,
        columns: columns.map(column => {
          const type = column.dataType || "No declared type";
          return { name: column.name, dataType: type, displayType: type };
        }),
        primaryKey: object.primaryKey, uniqueConstraints: uniqueKeys(object, indexes),
      });
      relations.set(name, { entry, names: new Set(columns.map(column => column.name)), omitted: [] });
    }
    return entry;
  });
  const relationships = [];
  for (const key of catalog.relationships) {
    const source = relations.get(key.sourceTable);
    if (!source || key.sourceNamespace !== namespace || key.targetNamespace !== namespace) continue;
    const target = relations.get(key.targetTable);
    const { sourceColumns, targetColumns } = key;
    const name = key.name || `FK ${source.entry.relationships.length}`;
    const relation = { ...key, name };
    source.entry.relationships.push(relation);
    // An unresolved endpoint would attach to row zero. Keep its details in
    // the inspector, and draw only complete, ordered pairs of exact names.
    let reason;
    if (!tableKinds.has(target?.entry.kind)) reason = "The referenced table is unavailable.";
    else if (!sourceColumns.length || !sourceColumns.every(column => source.names.has(column))) reason = "A source column is unavailable.";
    else if (!targetColumns?.length || !targetColumns.every(column => target.names.has(column))) reason = "A referenced column is unavailable.";
    else if (sourceColumns.length !== targetColumns.length) reason = "The column counts differ.";
    if (reason) source.omitted.push(`${name} is not drawn. ${reason}`);
    else relationships.push(relation);
  }
  for (const { entry, omitted } of relations.values()) {
    if (omitted.length) entry.object = { ...entry.object, warnings: [...entry.object.warnings, ...omitted] };
  }
  return { namespace, tables, relationships, objects };
}

function section(title, ...children) {
  const section = element("section", { className: "inspector-section" });
  const heading = element("header", { className: "section-title" });
  heading.append(element("h3", { text: title }));
  section.append(heading, ...children);
  return section;
}

function item(title, fields) {
  const row = element("div", { className: "inspector-item" });
  const values = element("dl");
  for (const [label, value] of fields) {
    values.append(element("dt", { text: label }), element("dd", {}, value ?? "Unavailable"));
  }
  row.append(element("strong", { text: title }), values);
  return row;
}

function collection(title, entries, render) {
  const list = element("div", { className: "inspector-list" });
  if (entries?.length) {
    for (const entry of entries) list.append(render(entry));
  } else {
    list.append(element("p", { className: "none-reported", text: entries == null ? "Unavailable" : "None" }));
  }
  return section(title, list);
}

function warnings(messages) {
  return collection("Coverage warnings", messages, text => element("p", {
    className: "snapshot-warning", text: coverageWarnings.get(text) ?? text,
  }));
}

function flag(value) {
  return value == null ? null : value ? "Yes" : "No";
}

function identifiers(names) {
  return names.map(name => `"${name.replaceAll('"', '""')}"`).join(", ");
}

function columnDetail(column) {
  return item(column.name, [
    ["Column ID", column.cid],
    ["Declared type", column.declared_type || "No declared type"],
    ["Affinity", column.affinity],
    ["NOT NULL flag", flag(column.not_null)],
    ["Default SQL", column.default_sql ?? "No default"],
    ["Primary key", column.primary_key_position ? `Position ${column.primary_key_position}` : "No"],
    ["Storage", ["Ordinary", "Hidden", "Generated · virtual", "Generated · stored"][column.hidden]],
  ]);
}

function foreignKeyDetail(key) {
  return item(`Foreign key ${key.id}`, [
    ["From", identifiers(key.source_columns)],
    ["To table", key.target_table],
    ["To columns", key.target_columns === null ? "Implicit primary key" : identifiers(key.target_columns)],
    ["On update", key.on_update], ["On delete", key.on_delete], ["Match", key.match],
  ]);
}

function indexTermDetail(term) {
  const label = term.cid === -2 ? "Expression" : term.cid === -1 ? "Row ID" : term.name;
  return item(label, [
    ["Position", term.seqno], ["Column ID", term.cid], ["Storage", term.key ? "Key" : "Auxiliary"],
    ["Order", term.descending ? "Descending" : "Ascending"], ["Collation", term.collation],
  ]);
}

export function canBrowseSnapshotTable(object) {
  return object.kind === "table" && object.browsable === true;
}

export function renderSnapshotObject(root, object, browse = null, relationships = []) {
  const { kind, index } = object;
  const native = object.protected === true;
  const fields = [["Kind", kind]];
  if (native && kind === "table") {
    fields.push(["Virtual", flag(object.virtual)], ["STRICT", flag(object.strict)], ["WITHOUT ROWID", flag(object.without_rowid)]);
  }
  if (native && (kind === "index" || kind === "trigger")) fields.push(["On", object.table_name]);
  if (native && index) {
    fields.push(["Sequence", index.seq], ["Unique", flag(index.unique)], ["Partial", flag(index.partial)],
      ["Origin", { pk: "Primary key", u: "Unique constraint", c: "CREATE INDEX" }[index.origin]]);
  }
  const summary = section("Protected object", item(object.name, fields));
  if (browse) summary.querySelector("header").append(browse);
  replace(root, summary);
  if (object.warnings?.length) root.append(warnings(object.warnings));
  if (!native) {
    if (tableKinds.has(kind) || kind === "view") {
      root.append(collection("Columns", object.columns, column => item(column.name, [
        ["Position", column.ordinal], ["Type", column.dataType || "No declared type"], ["Nullable", flag(column.nullable)],
      ])));
      const keys = object.primaryKey ? [object.primaryKey, ...object.uniqueConstraints] : object.uniqueConstraints;
      root.append(collection("Keys", keys, key => item(key === object.primaryKey ? "Primary key" : "Unique key", [
        ["Name", key.name ?? "Unnamed"], ["Columns", identifiers(key.columns)],
      ])), collection("Foreign keys", relationships, key => item(key.name, [
        ["From", identifiers(key.sourceColumns)], ["To table", key.targetTable],
        ["To columns", key.targetColumns && identifiers(key.targetColumns)],
      ])));
    }
    return;
  }
  const source = element("details", { className: "definition-panel" });
  source.append(element("summary", { text: "Native SQL · read only" }),
    element("pre", { text: object.sql ?? "No SQL definition was recorded." }));
  root.append(source);
  if (kind === "table" || kind === "view") root.append(collection("Columns", object.columns, columnDetail));
  if (kind === "table") {
    root.append(collection("Foreign keys", object.foreign_keys, foreignKeyDetail),
      collection("Indexes", object.indexes, name => element("code", { text: name })));
  }
  if (kind === "index") root.append(collection("Index terms", index?.terms, indexTermDetail));
}

// Keep the camera where the user left it unless resizing has pushed every
// card outside the usable canvas. Fitting never changes saved card positions.
export function resizeSnapshotCanvas(canvas) {
  const bounds = canvas.canvas.getBoundingClientRect();
  if (!bounds.width || !bounds.height || !canvas.cards.size) return;
  canvas.refreshGeometry();
  if (canvas.drag || canvas.pan) return;
  const { right = 0, bottom = 0 } = canvas.getViewportInsets();
  if (right >= bounds.width || bottom >= bounds.height) return;
  canvas.viewport.flushView();
  for (const card of canvas.cards.values()) {
    const rect = card.getBoundingClientRect();
    if (rect.left < bounds.right - right - 24 && rect.right > bounds.left + 24
        && rect.top < bounds.bottom - bottom - 16 && rect.bottom > bounds.top + 16) return;
  }
  canvas.fit();
}

export function createSnapshotDiagram(onMove, onBrowse) {
  const get = id => document.getElementById(`snapshot-${id}`);
  const panel = get("diagram");
  const details = get("details");
  const inspector = get("inspector");
  const cards = get("cards");
  const mobile = window.matchMedia("(max-width: 680px)");
  let objects = new Map();
  let current = null;
  let live = false;
  let browse = null;
  const pane = new DockPane({
    container: panel, pane: inspector, body: details, toggle: get("toggle"), dismiss: get("dismiss"),
    initialState: "dismissed", getRestoreFocusTarget: () => canvas.cards.get(canvas.selectedId) || get("overview"),
  });

  function inspect(entry) {
    browser.setSelection(entry.id);
    get("kind").textContent = `Protected ${entry.kind}`;
    get("object").textContent = entry.name;
    browse = null;
    if (canBrowseSnapshotTable(entry.object)) {
      const button = element("button", { type: "button", className: "ui-button compact", text: "Browse rows",
        hidden: !live, attrs: { "aria-controls": "snapshot-data" } });
      button.addEventListener("click", () => {
        if (live && browse === button) onBrowse(button, entry.object);
      });
      browse = button;
    }
    renderSnapshotObject(details, entry.object, browse, entry.relationships);
    details.scrollTop = 0;
    pane.expand();
  }

  const canvas = new CatalogCanvas({
    canvas: get("canvas"), stage: get("stage"), layer: cards, lines: get("lines"), zoomOutput: get("zoom"),
    onSelect: table => inspect(objects.get(catalogTableId(table))),
    onPositionsChanged: onMove,
    getViewportInsets() {
      if (pane.containerState() !== "expanded") return {};
      return mobile.matches ? { bottom: inspector.offsetHeight } : { right: inspector.offsetWidth };
    },
    onRelationshipVisibilityChanged(shown, available) {
      const output = get("overflow");
      output.hidden = shown === available;
      output.textContent = output.hidden ? "" : `${shown} of ${available} relationships shown`;
    },
  });
  const browser = createTableBrowser({
    prefix: "snapshot-", root: get("browser"), toggle: get("explore"), panel, summary: get("summary"),
    onLocate(id) {
      const entry = objects.get(id);
      if (entry.card) {
        canvas.select(id, { notify: true });
        canvas.locateTable(id);
      } else {
        canvas.clearSelection();
        inspect(entry);
        details.focus();
      }
    },
  });

  function overview() {
    if (!current) return;
    browse = null;
    const { catalog, workspace } = current;
    canvas.clearSelection();
    browser.setSelection(null);
    get("kind").textContent = workspace.mode === "read_write" ? "Working copy diagram" : "Saved snapshot";
    get("object").textContent = workspace.name;
    replace(details, section("Catalog", item(workspace.name, [
      ["Namespace", catalog.namespace], ["Source", workspace.mode === "read_write" ? "Working copy" : `Generation ${workspace.generation}`],
      ["Updated", element("time", {
        text: formatTimestamp(workspace.updatedAt), attrs: { datetime: workspace.updatedAt },
      })],
      ["Fingerprint", catalog.fingerprint],
    ])), warnings(catalog.warnings));
    details.scrollTop = 0;
    pane.expand();
    details.focus();
  }

  get("overview").addEventListener("click", overview);
  get("in").addEventListener("click", () => canvas.zoomBy(0.1));
  get("out").addEventListener("click", () => canvas.zoomBy(-0.1));
  get("fit").addEventListener("click", () => canvas.fit());
  cards.addEventListener("focusin", event => {
    if (event.target.matches(":focus-visible")) canvas.revealElement(event.target);
  });
  cards.addEventListener("keydown", event => {
    if (event.defaultPrevented) canvas.revealElement(event.target);
  });
  cards.addEventListener("click", event => canvas.revealElement(event.target.closest(".table-card.selected")));
  new ResizeObserver(() => {
    if (current) resizeSnapshotCanvas(canvas);
  }).observe(get("canvas"));

  function show(view) {
    // A layout acknowledgement updates the revision without replacing the
    // selection, open definition, zoom or keyboard focus.
    const sameCatalog = current?.catalog === view?.catalog;
    current = view;
    if (sameCatalog) {
      const updated = details.querySelector("time");
      if (updated && updated.dateTime !== view.workspace.updatedAt) {
        updated.dateTime = view.workspace.updatedAt;
        updated.textContent = formatTimestamp(updated.dateTime);
      }
      return;
    }
    browse = null;
    pane.dismiss();
    replace(details);
    replace(get("empty"));
    get("kind").textContent = get("object").textContent = "";
    canvas.clear();
    objects.clear();
    browser.setSelection(null);
    if (!view) {
      browser.setCatalog(null, null);
      return;
    }
    const diagram = snapshotDiagram(view.catalog);
    objects = new Map(diagram.objects.map(entry => [entry.id, entry]));
    browser.setCatalog(diagram, view.workspace.id, diagram.objects);
    canvas.setCatalog(diagram, view.tables);
    // A document-wide tooltip lives outside the modal and could retain a
    // protected name after close. Use native titles inside this dialog.
    for (const node of cards.querySelectorAll("[data-ui-tooltip], [data-ui-tooltip-overflow]")) {
      node.title = node.dataset.uiTooltip ?? node.dataset.uiTooltipOverflow;
      delete node.dataset.uiTooltip;
      delete node.dataset.uiTooltipOverflow;
    }
    get("fit").disabled = !diagram.tables.length;
    if (diagram.tables.length) canvas.fit();
    else get("empty").append(emptyPanel("∅", "No tables or views", diagram.objects.length
      ? "Open Explorer to inspect other saved objects." : "This saved catalog has no objects."));
    get("canvas").focus();
  }

  return {
    show,
    setLive(available) {
      live = available;
      if (browse) browse.hidden = !live;
    },
    positions: () => canvas.getPositions(),
    setSaving(saving) {
      if (saving) canvas.discardDrag();
      canvas.setInteractive(!saving);
    },
  };
}
