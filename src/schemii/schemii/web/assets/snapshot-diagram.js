import { element, emptyPanel, formatTimestamp, replace } from "#common/dom.js";
import { CatalogCanvas } from "./canvas.js";
import { DockPane } from "./ui.js";
import { createTableBrowser } from "./workspace-browser.js";
import { catalogTableId } from "./workspace-state.js";

// SQLite resolves references case-insensitively for ASCII letters only. Keep
// the reported spelling and ordering for the inspector and all layout writes.
function sqliteName(name) {
  return name.replace(/[A-Z]/g, letter => letter.toLowerCase());
}

function primaryColumns(object) {
  return (object.columns || []).filter(column => column.primary_key_position > 0)
    .sort((a, b) => a.primary_key_position - b.primary_key_position).map(column => column.name);
}

function uniqueKeys(object, indexes) {
  const keys = [];
  for (const name of object.indexes || []) {
    const index = indexes.get(name);
    if (!index?.unique || index.partial || index.origin === "pk") continue;
    const terms = index.terms.filter(term => term.key);
    // Expression indexes and partial uniqueness do not make the remaining
    // columns unique. The inspector still shows all terms and the definition.
    if (terms.length && terms.every(term => term.cid >= 0 && term.name !== null)) {
      keys.push({ name, columns: terms.map(term => term.name) });
    }
  }
  return keys;
}

export function snapshotDiagram(catalog) {
  const indexes = new Map(catalog.objects.filter(object => object.kind === "index").map(object => [object.name, object.index]));
  const tables = [];
  const relations = new Map();
  const objects = catalog.objects.map(object => {
    const card = object.kind === "table" || object.kind === "view";
    const columns = object.columns || [];
    const id = card ? catalogTableId({ namespace: catalog.namespace, name: object.name })
      : JSON.stringify([object.kind, object.name]);
    const entry = { id, name: object.name, kind: object.kind, columns, object, card };
    if (card) {
      const primary = primaryColumns(object);
      const kind = object.virtual ? "Virtual" : object.kind === "view" ? "View" : "Table";
      const summary = object.columns == null ? "Columns unavailable"
        : `${columns.length} ${columns.length === 1 ? "column" : "columns"}`;
      tables.push({
        namespace: catalog.namespace, name: object.name, columnSummary: `${kind} · ${summary}`,
        columns: columns.map(column => {
          const type = column.declared_type || "No declared type";
          return { name: column.name, dataType: type, displayType: type };
        }),
        primaryKey: primary.length ? { columns: primary } : null,
        uniqueConstraints: uniqueKeys(object, indexes),
      });
      relations.set(sqliteName(object.name), {
        entry, primary,
        names: new Map(columns.map(column => [sqliteName(column.name), column.name])),
      });
    }
    return entry;
  });
  const relationships = [];
  for (const { entry, names } of relations.values()) {
    const { object } = entry;
    const omitted = [];
    for (const key of object.foreign_keys || []) {
      const target = relations.get(sqliteName(key.target_table));
      const sourceColumns = key.source_columns.map(name => names.get(sqliteName(name)));
      const targetColumns = key.target_columns === null
        ? target?.primary
        : key.target_columns.map(name => target?.names.get(sqliteName(name)));
      // The canvas anchors an unknown endpoint at row zero. Resolve every
      // component first, including empty quoted names, or leave the key in the inspector.
      let reason;
      if (target?.entry.kind !== "table") reason = "The referenced table is unavailable.";
      else if (sourceColumns.includes(undefined)) reason = "A source column is unavailable.";
      else if (!targetColumns.length) reason = "The referenced primary key is unavailable.";
      else if (targetColumns.includes(undefined)) reason = "A referenced column is unavailable.";
      else if (sourceColumns.length !== targetColumns.length) reason = "The column counts differ.";
      if (reason) {
        omitted.push(`Foreign key ${key.id} is not drawn. ${reason}`);
        continue;
      }
      relationships.push({
        name: `FK ${key.id}`,
        sourceNamespace: catalog.namespace,
        sourceTable: object.name,
        sourceColumns,
        targetNamespace: catalog.namespace,
        targetTable: target.entry.name,
        targetColumns,
      });
    }
    if (omitted.length) entry.object = { ...object, warnings: [...(object.warnings || []), ...omitted] };
  }
  return { namespace: catalog.namespace, tables, relationships, objects };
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
    values.append(element("dt", { text: label }), element("dd", { text: value ?? "Unavailable" }));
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
  return collection("Coverage warnings", messages, text => element("p", { className: "snapshot-warning", text }));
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
  return object.kind === "table" && typeof object.name === "string" && object.name.length > 0
    && !object.name.includes("\0") && !/^(sqlite|pragma)_/i.test(object.name) && object.virtual === false
    && typeof object.strict === "boolean" && typeof object.without_rowid === "boolean"
    && Array.isArray(object.indexes) && object.indexes.every(name => typeof name === "string")
    && Array.isArray(object.columns) && object.columns.length > 0
    && object.columns.every(column => column?.hidden === 0 && typeof column.name === "string")
    && Array.isArray(object.warnings) && object.warnings.every(warning => warning === "unresolved_foreign_key");
}

export function renderSnapshotObject(root, object, browse = null) {
  const { kind, index } = object;
  const fields = [["Kind", kind]];
  if (kind === "table") {
    fields.push(["Virtual", flag(object.virtual)], ["STRICT", flag(object.strict)], ["WITHOUT ROWID", flag(object.without_rowid)]);
  }
  if (kind === "index" || kind === "trigger") fields.push(["On", object.table_name]);
  if (index) {
    fields.push(["Sequence", index.seq], ["Unique", flag(index.unique)], ["Partial", flag(index.partial)],
      ["Origin", { pk: "Primary key", u: "Unique constraint", c: "CREATE INDEX" }[index.origin]]);
  }
  const summary = section("Protected object", item(object.name, fields));
  if (browse) summary.querySelector("header").append(browse);
  replace(root, summary);
  if (object.warnings?.length) root.append(warnings(object.warnings));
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
    renderSnapshotObject(details, entry.object, browse);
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
      ["Updated", formatTimestamp(workspace.updatedAt)], ["Fingerprint", catalog.fingerprint],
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
  window.addEventListener("resize", () => { if (current) canvas.refreshGeometry(); });

  function show(view) {
    // A layout acknowledgement updates the revision without replacing the
    // selection, open definition, zoom or keyboard focus.
    const sameCatalog = current?.catalog === view?.catalog;
    current = view;
    if (sameCatalog) return;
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
