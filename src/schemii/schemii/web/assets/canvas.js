import { element, replace } from "#common/dom.js";
import { GraphViewport } from "#common/graph-viewport.js";
import { catalogTableId } from "./workspace-state.js";

const CARD_WIDTH = 302;
const HEADER_HEIGHT = 42;
const COLUMN_HEIGHT = 32;
const MAX_CARD_COLUMNS = 40;
const MAX_DIAGRAM_RELATIONSHIPS = 1000;
const MAX_COORDINATE = 1_000_000;

function clamp(value, minimum, maximum) {
  return Math.min(maximum, Math.max(minimum, value));
}

function namesLabel(singular, plural, names) {
  if (names.length === 1) return `${singular}: ${names[0]}`;
  return `${names.length} ${plural}: ${names.join(", ")}`;
}

function uniqueKeysByColumn(table) {
  const columns = new Map();
  for (const key of table.uniqueConstraints || []) {
    for (const column of key.columns) {
      if (!columns.has(column)) columns.set(column, []);
      columns.get(column).push(key);
    }
  }
  return columns;
}

export function columnBadgeDescriptors(table, foreignKeys, columnName, keys = uniqueKeysByColumn(table)) {
  const descriptors = [];
  if (table.primaryKey?.columns?.includes(columnName)) {
    descriptors.push({
      kind: "primary",
      label: table.primaryKey.name ? `Primary key: ${table.primaryKey.name}` : "Primary key",
      count: 1,
    });
  }
  const unique = keys.get(columnName) || [];
  const singleUnique = unique.filter(key => key.columns.length === 1).map(key => key.name || "Unnamed unique key");
  const compositeUnique = unique.filter(key => key.columns.length > 1).map(key => key.name || "Unnamed unique key");
  if (singleUnique.length) descriptors.push({
    kind: "unique",
    label: namesLabel("Unique key", "unique keys", singleUnique),
    count: singleUnique.length,
  });
  if (compositeUnique.length) descriptors.push({
    kind: "composite-unique",
    label: namesLabel("Composite unique key", "composite unique keys", compositeUnique),
    count: compositeUnique.length,
  });
  if (foreignKeys?.single?.length) descriptors.push({
    kind: "foreign",
    label: namesLabel("Foreign key", "foreign keys", foreignKeys.single),
    count: foreignKeys.single.length,
  });
  if (foreignKeys?.composite?.length) descriptors.push({
    kind: "composite-foreign",
    label: namesLabel("Composite foreign key", "composite foreign keys", foreignKeys.composite),
    count: foreignKeys.composite.length,
  });
  return descriptors;
}

function svgElement(tagName, attributes = {}) {
  const node = document.createElementNS("http://www.w3.org/2000/svg", tagName);
  for (const [name, value] of Object.entries(attributes)) node.setAttribute(name, String(value));
  return node;
}

function keySymbol({ composite = false } = {}) {
  const svg = svgElement("svg", { viewBox: composite ? "0 0 19 16" : "0 0 16 16", "aria-hidden": "true" });
  const appendKey = (parent, transform = null) => {
    const group = transform ? svgElement("g", { transform }) : parent;
    group.append(
      svgElement("circle", { cx: "5", cy: "7", r: composite ? "2.6" : "3" }),
      svgElement("path", { d: composite ? "m7.2 8.3 4.5 3.7M9.3 10l1.3-1.3" : "m7.5 8.5 5 4M10 10.5l1.5-1.5" }),
    );
    if (transform) parent.append(group);
  };
  if (composite) {
    appendKey(svg, "translate(0 -1.5)");
    appendKey(svg, "translate(4 2)");
  } else appendKey(svg);
  return svg;
}

function foreignSymbol() {
  const svg = svgElement("svg", { viewBox: "0 0 20 20", "aria-hidden": "true" });
  svg.append(svgElement("circle", { cx: 5, cy: 6, r: 2.5 }),
    svgElement("circle", { cx: 15, cy: 14, r: 2.5 }),
    svgElement("path", { d: "M7.5 6H10q2 0 2 2v4q0 2 1 2" }));
  return svg;
}

function uniqueSymbol({ composite = false } = {}) {
  const svg = svgElement("svg", { viewBox: "0 0 12 12", "aria-hidden": "true" });
  svg.append(svgElement("path", composite
    ? { d: "M3.5 2v5.5a2.5 2.5 0 0 0 5 0V2" }
    : { d: "M6 1.5 10.5 6 6 10.5 1.5 6Z" }));
  return svg;
}

function badgeSymbol(descriptor) {
  const badge = element("span", {
    className: `column-symbol ${descriptor.kind}`,
    attrs: { "aria-hidden": "true" },
    dataset: { uiTooltip: descriptor.label, uiTooltipTouch: "" },
  });
  if (descriptor.kind.includes("unique")) badge.append(uniqueSymbol({ composite: descriptor.kind === "composite-unique" }));
  else if (descriptor.kind === "foreign") badge.append(foreignSymbol());
  else badge.append(keySymbol({ composite: descriptor.kind === "composite-foreign" }));
  if (descriptor.count > 1) badge.append(element("span", { className: "column-symbol-count", text: descriptor.count }));
  return badge;
}

function columnBadges(table, foreignKeys, columnName, keys) {
  const descriptors = columnBadgeDescriptors(table, foreignKeys, columnName, keys);
  const badges = element("span", {
    className: "column-badges",
    attrs: { role: "img", "aria-label": descriptors.map(descriptor => descriptor.label).join("; ") || "No key constraints" },
  });
  badges.append(...descriptors.map(badgeSymbol));
  if (!badges.childElementCount) badges.append(element("span", { className: "column-symbol-empty", text: "·", attrs: { "aria-hidden": "true" } }));
  return badges;
}

function foreignKeysByColumn(relationships) {
  const result = new Map();
  for (const relationship of relationships) {
    const kind = relationship.sourceColumns.length > 1 ? "composite" : "single";
    for (const columnName of relationship.sourceColumns) {
      const key = `${relationship.sourceTable}\u0000${columnName}`;
      const value = result.get(key) || { single: [], composite: [] };
      value[kind].push(relationship.name || "Unnamed foreign key");
      result.set(key, value);
    }
  }
  return result;
}

function relationshipKey(relationship) {
  return `${relationship.sourceNamespace}\u0000${relationship.sourceTable}\u0000${relationship.name}`;
}

function indexRelationships(relationships) {
  const byTable = new Map();
  const add = (name, relationship) => {
    if (!byTable.has(name)) byTable.set(name, []);
    byTable.get(name).push(relationship);
  };
  for (const relationship of relationships) {
    add(relationship.sourceTable, relationship);
    if (relationship.targetTable !== relationship.sourceTable) add(relationship.targetTable, relationship);
  }
  return byTable;
}

function displayType(type) {
  // PostgreSQL aliases keep typemods readable. The tooltip retains the full spelling.
  return type.replace(/^character varying(?=\(|\[|$)/, "varchar")
    .replace(/^timestamp with time zone$/, "timestamptz")
    .replace(/^timestamp without time zone$/, "timestamp");
}

function initialPositions(tables) {
  const positions = new Map();
  const columnCount = Math.min(10, Math.max(3, Math.ceil(Math.sqrt(tables.length))));
  const columnHeights = Array.from({ length: columnCount }, () => 90);
  for (const table of tables) {
    const column = columnHeights.indexOf(Math.min(...columnHeights));
    const y = clamp(columnHeights[column], -MAX_COORDINATE, MAX_COORDINATE);
    positions.set(catalogTableId(table), { x: clamp(90 + column * 350, -MAX_COORDINATE, MAX_COORDINATE), y });
    const visibleRows = Math.min(table.columns.length, MAX_CARD_COLUMNS)
      + (table.columns.length > MAX_CARD_COLUMNS ? 1 : 0);
    columnHeights[column] += HEADER_HEIGHT + visibleRows * COLUMN_HEIGHT + 80;
  }
  return positions;
}

function cardHeight(table) {
  const visibleRows = Math.min(table.columns.length, MAX_CARD_COLUMNS)
    + (table.columns.length > MAX_CARD_COLUMNS ? 1 : 0);
  return HEADER_HEIGHT + visibleRows * COLUMN_HEIGHT + 2;
}

export class CatalogCanvas {
  constructor({
    canvas,
    stage,
    layer,
    lines,
    zoomOutput,
    onSelect,
    onRelationshipColumnSelect = () => {},
    onKeyColumnSelect = () => {},
    onIndexColumnSelect = () => {},
    onPositionsChanged,
    onRelationshipVisibilityChanged,
    getViewportInsets = () => ({}),
    scheduleFrame = callback => window.requestAnimationFrame(callback),
    cancelFrame = frame => window.cancelAnimationFrame(frame),
  }) {
    this.canvas = canvas;
    this.stage = stage;
    this.layer = layer;
    this.lines = lines;
    this.zoomOutput = zoomOutput;
    this.onSelect = onSelect;
    this.onRelationshipColumnSelect = onRelationshipColumnSelect;
    this.onKeyColumnSelect = onKeyColumnSelect;
    this.onIndexColumnSelect = onIndexColumnSelect;
    this.onPositionsChanged = onPositionsChanged;
    this.onRelationshipVisibilityChanged = onRelationshipVisibilityChanged;
    this.getViewportInsets = getViewportInsets;
    this.catalog = null;
    this.positions = new Map();
    this.cards = new Map();
    this.tableById = new Map();
    this.tableIdByName = new Map();
    this.tableByName = new Map();
    this.columnIndexes = new Map();
    this.columnRows = new Map();
    this.uniqueKeys = new Map();
    this.relationshipElements = new Map();
    this.overflow = null;
    this.diagramRelationships = [];
    this.relationshipsByTable = new Map();
    this.measuredCardWidth = CARD_WIDTH;
    this.selectedId = null;
    this.relationshipMode = { enabled: false, source: null };
    this.keyMode = { enabled: false, tableName: null, columnNames: [] };
    this.indexMode = { enabled: false, tableName: null, columnNames: [] };
    this.interactive = true;
    this.viewport = new GraphViewport({
      host: canvas,
      stage,
      zoomOutput,
      initialView: { x: 75, y: 70, zoom: 1 },
      canStartPan: event => !event.target?.closest?.(
        ".table-card, .catalog-state, .conflict-banner, .relationship-authoring-banner",
      ),
      scheduleFrame,
      cancelFrame,
    });
  }

  get view() {
    return this.viewport.view;
  }

  set view(value) {
    this.viewport.setView(value);
  }

  get drag() {
    return this.viewport.drag;
  }

  get pan() {
    return this.viewport.pan;
  }

  clear() {
    this.viewport.cancelInteractions();
    this.catalog = null;
    this.positions.clear();
    this.cards.clear();
    this.tableById.clear();
    this.tableIdByName.clear();
    this.tableByName.clear();
    this.columnIndexes.clear();
    this.columnRows.clear();
    this.uniqueKeys.clear();
    this.relationshipElements.clear();
    this.overflow = null;
    this.diagramRelationships = [];
    this.relationshipsByTable.clear();
    this.onRelationshipVisibilityChanged(0, 0);
    this.selectedId = null;
    replace(this.layer);
    replace(this.lines);
    this.applyColumnAuthoringMode();
  }

  setCatalog(catalog, serverPositions = [], selectedTableId = null) {
    this.discardDrag();
    this.catalog = catalog;
    this.tableById = new Map(catalog.tables.map(table => [catalogTableId(table), table]));
    this.tableIdByName = new Map(catalog.tables.map(table => [table.name, catalogTableId(table)]));
    this.tableByName = new Map(catalog.tables.map(table => [table.name, table]));
    this.columnIndexes = new Map(catalog.tables.map(table => [
      table.name,
      new Map(table.columns.map((column, index) => [column.name, Math.min(index, MAX_CARD_COLUMNS)])),
    ]));
    const saved = new Map(serverPositions.map(position => [position.name, { x: position.x, y: position.y }]));
    const generated = initialPositions(catalog.tables);
    this.positions = new Map(catalog.tables.map(table => {
      const tableId = catalogTableId(table);
      return [tableId, saved.get(table.name) || generated.get(tableId)];
    }));
    this.selectedId = this.tableById.has(selectedTableId) ? selectedTableId : null;
    this.updateDiagramRelationships();
    this.render();
  }

  setPositions(serverPositions = []) {
    if (!this.catalog) return;
    const saved = new Map(serverPositions.map(position => [position.name, { x: position.x, y: position.y }]));
    const changed = new Set();
    for (const table of this.catalog.tables) {
      const position = saved.get(table.name);
      if (!position) continue;
      const tableId = catalogTableId(table);
      const previous = this.positions.get(tableId);
      if (previous?.x === position.x && previous.y === position.y) continue;
      this.positions.set(tableId, position);
      for (const edge of this.relationshipsByTable.get(table.name) || []) changed.add(edge);
      const card = this.cards.get(tableId);
      if (card) {
        card.style.left = `${position.x}px`;
        card.style.top = `${position.y}px`;
      }
    }
    if (changed.size) this.drawRelationships(null, { edges: changed });
  }

  keysFor(table) {
    if (!this.uniqueKeys.has(table)) this.uniqueKeys.set(table, uniqueKeysByColumn(table));
    return this.uniqueKeys.get(table);
  }

  render() {
    replace(this.layer);
    this.cards.clear();
    this.columnRows.clear();
    this.uniqueKeys.clear();
    if (!this.catalog) return;
    const foreignKeys = foreignKeysByColumn(this.catalog.relationships);
    for (const table of this.catalog.tables) {
      const tableId = catalogTableId(table);
      const columnSummary = table.columnSummary ?? `${table.columns.length} ${table.columns.length === 1 ? "column" : "columns"}`;
      const card = element("article", {
        className: `table-card${tableId === this.selectedId ? " selected" : ""}`,
        attrs: {
          tabindex: "0",
          role: "button",
          "aria-label": `${table.name}, ${columnSummary}. Use arrow keys to move this table.`,
          "aria-pressed": tableId === this.selectedId ? "true" : "false",
          "aria-disabled": this.interactive ? "false" : "true",
        },
        dataset: { tableId, tableName: table.name, changeObjectId: table.designId || "", changeRoot: "" },
      });
      const position = this.positions.get(tableId);
      card.style.left = `${position.x}px`;
      card.style.top = `${position.y}px`;

      // Geometry comes from the same constants used to place relationship endpoints.
      card.style.setProperty("--table-header", `${HEADER_HEIGHT}px`);
      card.style.setProperty("--table-row", `${COLUMN_HEIGHT}px`);
      const keys = this.keysFor(table);
      const head = element("header", { className: "table-head" });
      const glyph = svgElement("svg", { viewBox: "0 0 20 20", "aria-hidden": "true" });
      glyph.append(svgElement("rect", { x: 2, y: 3, width: 16, height: 14, rx: 2 }),
        svgElement("path", { d: "M2 8h16M2 12.5h16M8 8v9" }));
      head.append(
        glyph,
        element("strong", {
          text: table.name,
          dataset: { changeObjectId: table.designId || "", changeField: "name", uiTooltipOverflow: table.name },
        }),
        element("small", { text: columnSummary }),
      );
      head.addEventListener("pointerdown", event => this.startDrag(event, tableId, card));
      card.append(head);

      for (const column of table.columns.slice(0, MAX_CARD_COLUMNS)) {
        const row = element("div", {
          className: "table-column",
          dataset: {
            tableName: table.name,
            columnName: column.name,
            changeObjectId: column.designId || "",
            changeRoot: "",
            changeField: "order nullable defaultExpression identity generatedExpression check index",
          },
        });
        const badges = columnBadges(table, foreignKeys.get(`${table.name}\u0000${column.name}`), column.name, keys);
        badges.dataset.changeObjectId = column.designId || "";
        badges.dataset.changeField = "primary unique relationship";
        row.append(
          badges,
          element("span", {
            text: column.name,
            dataset: { changeObjectId: column.designId || "", changeField: "name", uiTooltipOverflow: column.name, uiTooltipTouch: "" },
          }),
          element("code", {
            text: column.displayType ?? displayType(column.dataType),
            attrs: { "aria-label": column.dataType },
            dataset: { changeObjectId: column.designId || "", changeField: "dataType", uiTooltip: column.dataType, uiTooltipTouch: "" },
          }),
        );
        row.addEventListener("click", event => {
          if (!this.relationshipMode.enabled && !this.keyMode.enabled && !this.indexMode.enabled) return;
          event.preventDefault();
          event.stopPropagation();
          if (this.relationshipMode.enabled) this.selectRelationshipColumn(table.name, column.name);
          else if (this.keyMode.enabled) this.selectKeyColumn(table.name, column.name);
          else this.selectIndexColumn(table.name, column.name);
        });
        row.addEventListener("keydown", event => {
          if ((!this.relationshipMode.enabled && !this.keyMode.enabled && !this.indexMode.enabled) || !["Enter", " "].includes(event.key)) return;
          event.preventDefault();
          event.stopPropagation();
          if (this.relationshipMode.enabled) this.selectRelationshipColumn(table.name, column.name);
          else if (this.keyMode.enabled) this.selectKeyColumn(table.name, column.name);
          else this.selectIndexColumn(table.name, column.name);
        });
        this.columnRows.set(`${table.name}\u0000${column.name}`, { row, table, column });
        card.append(row);
      }
      if (table.columns.length > MAX_CARD_COLUMNS) {
        const remaining = table.columns.length - MAX_CARD_COLUMNS;
        const row = element("div", { className: "table-column" });
        row.append(
          element("span", { className: "column-badges", text: "…", attrs: { "aria-hidden": "true" } }),
          element("span", { text: `${remaining} more ${remaining === 1 ? "column" : "columns"}` }),
          element("code", { text: "INSPECT" }),
        );
        card.append(row);
      }
      card.addEventListener("click", () => this.select(tableId, { notify: true }));
      card.addEventListener("keydown", event => this.handleCardKeydown(event, table.name, tableId));
      this.cards.set(tableId, card);
      this.layer.append(card);
    }
    this.measureCardWidth();
    this.drawRelationships();
    if (this.relationshipMode.enabled || this.keyMode.enabled || this.indexMode.enabled) this.applyColumnAuthoringMode();
  }

  setRelationshipMode({ enabled, source = null }) {
    this.relationshipMode = { enabled: Boolean(enabled), source: enabled ? source : null };
    if (enabled) this.keyMode = { enabled: false, tableName: null, columnNames: [] };
    if (enabled) this.indexMode = { enabled: false, tableName: null, columnNames: [] };
    this.applyColumnAuthoringMode();
  }

  setKeyMode({ enabled, tableName = null, columnNames = [] }) {
    this.keyMode = { enabled: Boolean(enabled), tableName: enabled ? tableName : null, columnNames: enabled ? [...columnNames] : [] };
    if (enabled) this.relationshipMode = { enabled: false, source: null };
    if (enabled) this.indexMode = { enabled: false, tableName: null, columnNames: [] };
    this.applyColumnAuthoringMode();
  }

  setIndexMode({ enabled, tableName = null, columnNames = [] }) {
    this.indexMode = { enabled: Boolean(enabled), tableName: enabled ? tableName : null, columnNames: enabled ? [...columnNames] : [] };
    if (enabled) this.relationshipMode = { enabled: false, source: null };
    if (enabled) this.keyMode = { enabled: false, tableName: null, columnNames: [] };
    this.applyColumnAuthoringMode();
  }

  applyColumnAuthoringMode() {
    const { enabled, source } = this.relationshipMode;
    const keyEnabled = this.keyMode.enabled;
    const keyColumns = new Set(this.keyMode.columnNames);
    const indexEnabled = this.indexMode.enabled;
    const indexColumns = new Set(this.indexMode.columnNames);
    this.canvas.classList.toggle("relationship-mode", enabled);
    this.canvas.classList.toggle("key-mode", keyEnabled);
    this.canvas.classList.toggle("index-mode", indexEnabled);
    for (const { row, table, column } of this.columnRows.values()) {
      const selected = Boolean(source && source.tableName === table.name && source.columnName === column.name);
      const target = Boolean(source && !selected && (
        table.primaryKey?.columns?.includes(column.name) || this.keysFor(table).has(column.name)
      ));
      const keySelected = Boolean(keyEnabled && this.keyMode.tableName === table.name && keyColumns.has(column.name));
      const keyInvalid = Boolean(keyEnabled && this.keyMode.tableName && this.keyMode.tableName !== table.name);
      const indexSelected = Boolean(indexEnabled && this.indexMode.tableName === table.name && indexColumns.has(column.name));
      const indexInvalid = Boolean(indexEnabled && this.indexMode.tableName && this.indexMode.tableName !== table.name);
      row.classList.toggle("relationship-source", selected);
      row.classList.toggle("relationship-target", target);
      row.classList.toggle("relationship-invalid", Boolean(enabled && source && !target && !selected));
      row.classList.toggle("key-selected", keySelected);
      row.classList.toggle("key-invalid", keyInvalid);
      row.classList.toggle("index-selected", indexSelected);
      row.classList.toggle("index-invalid", indexInvalid);
      if (enabled || keyEnabled || indexEnabled) {
        row.setAttribute("role", "button");
        row.setAttribute("tabindex", "0");
        row.setAttribute("aria-pressed", selected || keySelected || indexSelected ? "true" : "false");
        row.setAttribute("aria-disabled", keyInvalid || indexInvalid ? "true" : "false");
        row.setAttribute("aria-label", keyEnabled
          ? `${keySelected ? "Remove" : "Use"} ${table.name}.${column.name} ${keySelected ? "from" : "in"} the key`
          : indexEnabled
            ? `${indexSelected ? "Remove" : "Use"} ${table.name}.${column.name} ${indexSelected ? "from" : "in"} the index`
          : source
            ? `Reference ${table.name}.${column.name}`
            : `Use ${table.name}.${column.name} as the foreign key column`);
      } else {
        row.removeAttribute("role");
        row.removeAttribute("tabindex");
        row.removeAttribute("aria-pressed");
        row.removeAttribute("aria-disabled");
        row.removeAttribute("aria-label");
      }
    }
  }

  selectRelationshipColumn(tableName, columnName) {
    if (!this.interactive || !this.relationshipMode.enabled) return false;
    const table = this.tableByName.get(tableName);
    const column = table?.columns.find(item => item.name === columnName);
    if (!table || !column) return false;
    this.onRelationshipColumnSelect(table, column);
    return true;
  }

  selectKeyColumn(tableName, columnName) {
    if (!this.interactive || !this.keyMode.enabled) return false;
    if (this.keyMode.tableName && this.keyMode.tableName !== tableName) return false;
    const table = this.tableByName.get(tableName);
    const column = table?.columns.find(item => item.name === columnName);
    if (!table || !column) return false;
    this.onKeyColumnSelect(table, column);
    return true;
  }

  selectIndexColumn(tableName, columnName) {
    if (!this.interactive || !this.indexMode.enabled) return false;
    if (this.indexMode.tableName && this.indexMode.tableName !== tableName) return false;
    const table = this.tableByName.get(tableName);
    const column = table?.columns.find(item => item.name === columnName);
    if (!table || !column) return false;
    this.onIndexColumnSelect(table, column);
    return true;
  }

  resolveTableId(value) {
    if (value && typeof value === "object") return catalogTableId(value);
    if (this.tableById.has(value)) return value;
    return this.tableIdByName.get(value) || null;
  }

  selectedTable() {
    return this.tableById.get(this.selectedId) || null;
  }

  select(value, { focus = false, notify = false } = {}) {
    const tableId = this.resolveTableId(value);
    if (!tableId) return;
    const selectionChanged = this.selectedId !== tableId;
    if (!selectionChanged) {
      if (focus) this.cards.get(tableId)?.focus();
      if (notify) this.onSelect(this.tableById.get(tableId));
      return;
    }
    const previousId = this.selectedId;
    this.selectedId = tableId;
    this.highlightRelationships(previousId, false);
    this.highlightRelationships(tableId, true);
    for (const candidateId of [previousId, tableId]) {
      if (!candidateId) continue;
      const card = this.cards.get(candidateId);
      if (!card) continue;
      const selected = candidateId === tableId;
      card.classList.toggle("selected", selected);
      card.setAttribute("aria-pressed", selected ? "true" : "false");
    }
    if (focus) this.cards.get(tableId)?.focus();
    if (this.overflow) this.prioritizeRelationships();
    this.onSelect(this.tableById.get(tableId));
  }

  clearSelection({ notify = false } = {}) {
    if (!this.selectedId) return false;
    const previousId = this.selectedId;
    this.selectedId = null;
    this.highlightRelationships(previousId, false);
    const previous = this.cards.get(previousId);
    previous?.classList.toggle("selected", false);
    previous?.setAttribute("aria-pressed", "false");
    if (this.overflow) this.prioritizeRelationships();
    if (notify) this.onSelect(null);
    return true;
  }

  highlightRelationships(id, active) {
    const table = this.tableById.get(id);
    if (!table) return;
    for (const relationship of this.relationshipsByTable.get(table.name) || []) {
      this.relationshipElements.get(relationshipKey(relationship))?.group.setAttribute("class", active ? "incident" : "");
    }
  }

  updateDiagramRelationships() {
    this.overflow = null;
    if (!this.catalog) {
      this.diagramRelationships = [];
      this.relationshipsByTable.clear();
      this.onRelationshipVisibilityChanged(0, 0);
      return;
    }
    const namespace = this.catalog.namespace;
    const eligible = this.catalog.relationships.filter(relationship =>
      relationship.sourceNamespace === namespace && relationship.targetNamespace === namespace);
    if (eligible.length > MAX_DIAGRAM_RELATIONSHIPS) {
      this.overflow = { eligible, byTable: indexRelationships(eligible) };
      this.prioritizeRelationships({ draw: false });
    } else {
      this.diagramRelationships = eligible;
      this.relationshipsByTable = indexRelationships(eligible);
    }
    this.onRelationshipVisibilityChanged(this.diagramRelationships.length, eligible.length);
  }

  prioritizeRelationships({ draw = true } = {}) {
    const { eligible, byTable } = this.overflow;
    const connected = byTable.get(this.selectedTable()?.name) || [];
    const visible = new Set(connected.slice(0, MAX_DIAGRAM_RELATIONSHIPS));
    for (const edge of eligible) {
      if (visible.size === MAX_DIAGRAM_RELATIONSHIPS) break;
      visible.add(edge);
    }
    this.diagramRelationships = [...visible];
    this.relationshipsByTable = indexRelationships(visible);
    // Selection already toggled existing highlights. Only new lines need routing.
    if (draw) this.drawRelationships(null, { selectionOnly: true });
  }

  // Keyboard navigation must pan the stage, never the clipped host. Only read
  // geometry on focus or activation, outside the incremental drag frame.
  revealElement(element) {
    if (this.drag || !element) return false;
    this.viewport.flushView();
    const { right = 0, bottom = 0 } = this.getViewportInsets();
    const viewport = this.canvas.getBoundingClientRect();
    const bounds = element.getBoundingClientRect();
    const offset = (start, end, low, high) => {
      if (start < low || end - start > high - low) return low - start;
      return Math.min(0, high - end);
    };
    const dx = offset(bounds.left, bounds.right, viewport.left + 12, viewport.right - right - 12);
    const dy = offset(bounds.top, bounds.bottom, viewport.top + 12, viewport.bottom - bottom - 12);
    if (!dx && !dy) return false;
    this.view = { ...this.view, x: this.view.x + dx, y: this.view.y + dy };
    return true;
  }

  locateTable(id, { preserveView = false } = {}) {
    const position = this.positions.get(id);
    const table = this.tableById.get(id);
    if (!position || !table) return;
    const { right = 0, bottom = 0 } = this.getViewportInsets();
    const width = this.canvas.clientWidth - right;
    const height = this.canvas.clientHeight - bottom;
    const card = this.cards.get(id);
    const fitZoom = (width - 24) / this.measuredCardWidth;
    if (preserveView && this.view.zoom <= fitZoom) {
      this.revealElement(card);
    } else {
      const zoom = Math.min(1, fitZoom);
      this.view = {
        x: (width - this.measuredCardWidth * zoom) / 2 - position.x * zoom,
        y: Math.max(16, (height - cardHeight(table) * zoom) / 2) - position.y * zoom,
        zoom,
      };
    }
    card?.focus({ preventScroll: true });
  }

  focusTable(table) {
    this.select(table, { focus: true, notify: true });
  }

  startDrag(event, value, card) {
    if (!this.interactive) return;
    const tableId = this.resolveTableId(value);
    const table = this.tableById.get(tableId);
    const position = this.positions.get(tableId);
    if (!table || !position) return;
    this.viewport.beginNodeDrag(event, {
      key: tableId,
      element: card,
      position,
      constrain: candidate => ({
        x: clamp(candidate.x, -MAX_COORDINATE, MAX_COORDINATE),
        y: clamp(candidate.y, -MAX_COORDINATE, MAX_COORDINATE),
      }),
      onStart: () => this.select(tableId),
      onFrame: () => this.drawRelationships(table.name),
      onCancel: () => this.drawRelationships(table.name),
      onCommit: next => {
        this.positions.set(tableId, next);
        this.onPositionsChanged();
      },
    });
  }

  moveDrag(event) {
    this.viewport.moveNodeDrag(event);
  }

  scheduleDragRender() {
    this.viewport.scheduleNodeDragRender();
  }

  renderDrag(drag, { commit = false } = {}) {
    this.viewport.renderNodeDrag(drag, { commit });
  }

  endDrag(event) {
    this.viewport.endNodeDrag(event);
  }

  discardDrag() {
    this.viewport.cancelNodeDrag();
  }

  handleCardKeydown(event, name, tableId = this.resolveTableId(name)) {
    if (!this.interactive) return;
    if (event.key === "Enter" || event.key === " ") {
      event.preventDefault();
      this.select(tableId, { notify: true });
      return;
    }
    const delta = {
      ArrowLeft: [-1, 0],
      ArrowRight: [1, 0],
      ArrowUp: [0, -1],
      ArrowDown: [0, 1],
    }[event.key];
    if (!delta) return;
    event.preventDefault();
    this.select(tableId);
    const step = event.shiftKey ? 32 : 8;
    const position = this.positions.get(tableId);
    const next = {
      x: clamp(position.x + delta[0] * step, -MAX_COORDINATE, MAX_COORDINATE),
      y: clamp(position.y + delta[1] * step, -MAX_COORDINATE, MAX_COORDINATE),
    };
    if (next.x === position.x && next.y === position.y) return;
    this.positions.set(tableId, next);
    const card = this.cards.get(tableId);
    card.style.left = `${next.x}px`;
    card.style.top = `${next.y}px`;
    this.drawRelationships(name);
    this.onPositionsChanged();
  }

  getPositions() {
    if (!this.catalog) return [];
    return this.catalog.tables.map(table => {
      const position = this.positions.get(catalogTableId(table));
      return { name: table.name, x: position.x, y: position.y };
    });
  }

  measureCardWidth() {
    const card = this.cards.values().next().value;
    this.measuredCardWidth = card?.offsetWidth || Number.parseFloat(card ? getComputedStyle(card).width : "") || CARD_WIDTH;
  }

  refreshGeometry() {
    const previous = this.measuredCardWidth;
    this.measureCardWidth();
    if (this.measuredCardWidth !== previous) this.drawRelationships();
  }

  positionFor(value) {
    const tableId = this.resolveTableId(value);
    return tableId ? this.viewport.dragPosition(tableId) || this.positions.get(tableId) : null;
  }

  drawRelationships(changedTable = null, { edges = null, selectionOnly = false } = {}) {
    if (!this.catalog) {
      replace(this.lines);
      this.relationshipElements.clear();
      return;
    }
    const relationships = edges || (changedTable
      ? (this.relationshipsByTable.get(changedTable) || [])
      : this.diagramRelationships);
    const activeKeys = changedTable || edges ? null : new Set();
    for (const relationship of relationships) {
      const key = relationshipKey(relationship);
      activeKeys?.add(key);
      if (selectionOnly && this.relationshipElements.has(key)) continue;
      // Relationship endpoints are names, even when a name itself looks like a table ID.
      const source = this.positionFor(this.tableIdByName.get(relationship.sourceTable));
      const target = this.positionFor(this.tableIdByName.get(relationship.targetTable));
      if (!source || !target) {
        this.relationshipElements.get(key)?.group.remove();
        this.relationshipElements.delete(key);
        continue;
      }
      const sourceIndex = this.columnIndexes.get(relationship.sourceTable)?.get(relationship.sourceColumns[0]) ?? 0;
      const targetIndex = this.columnIndexes.get(relationship.targetTable)?.get(relationship.targetColumns[0]) ?? 0;
      // Stacked tables and self references need a route outside the cards.
      const stacked = Math.abs(source.x - target.x) < this.measuredCardWidth;
      const direction = stacked || source.x < target.x ? 1 : -1;
      const x1 = source.x + (direction === 1 ? this.measuredCardWidth : 0);
      const x2 = target.x + (stacked || direction === -1 ? this.measuredCardWidth : 0);
      const y1 = source.y + 1 + HEADER_HEIGHT + (sourceIndex + .5) * COLUMN_HEIGHT;
      const y2 = target.y + 1 + HEADER_HEIGHT + (targetIndex + .5) * COLUMN_HEIGHT;
      const bend = Math.max(20, Math.abs(x2 - x1) * .48);
      const outside = Math.max(x1, x2) + 46;
      const c1 = stacked ? outside : x1 + bend * direction;
      const c2 = stacked ? outside : x2 - bend * direction;
      const loop = stacked && y1 === y2 ? 32 : 0;
      const data = `M ${x1} ${y1} C ${c1} ${y1 - loop}, ${c2} ${y2 + loop}, ${x2} ${y2}`;
      let entry = this.relationshipElements.get(key);
      if (!entry) {
        const group = document.createElementNS("http://www.w3.org/2000/svg", "g");
        const shadow = document.createElementNS("http://www.w3.org/2000/svg", "path");
        shadow.setAttribute("class", "relationship-shadow");
        const line = document.createElementNS("http://www.w3.org/2000/svg", "path");
        line.setAttribute("class", "relationship-line");
        const sourceEnd = document.createElementNS("http://www.w3.org/2000/svg", "circle");
        sourceEnd.setAttribute("class", "relationship-end");
        sourceEnd.setAttribute("r", "4");
        const targetEnd = document.createElementNS("http://www.w3.org/2000/svg", "circle");
        targetEnd.setAttribute("class", "relationship-end target");
        targetEnd.setAttribute("r", "4");
        group.append(shadow, line, sourceEnd, targetEnd);
        this.lines.append(group);
        entry = { group, shadow, line, sourceEnd, targetEnd };
        this.relationshipElements.set(key, entry);
      }
      if (activeKeys) {
        const selected = this.selectedTable()?.name;
        const incident = selected === relationship.sourceTable || selected === relationship.targetTable;
        entry.group.setAttribute("class", incident ? "incident" : "");
        if (relationship.designId) {
          entry.group.setAttribute("data-change-object-id", relationship.designId);
          entry.group.setAttribute("data-change-root", "");
        } else {
          entry.group.removeAttribute?.("data-change-object-id");
          entry.group.removeAttribute?.("data-change-root");
        }
      }
      if (entry.data === data) continue;
      entry.data = data;
      const { shadow, line, sourceEnd, targetEnd } = entry;
      shadow.setAttribute("d", data);
      line.setAttribute("d", data);
      sourceEnd.setAttribute("cx", String(x1));
      sourceEnd.setAttribute("cy", String(y1));
      targetEnd.setAttribute("cx", String(x2));
      targetEnd.setAttribute("cy", String(y2));
    }
    if (activeKeys) {
      for (const [key, entry] of this.relationshipElements) {
        if (activeKeys.has(key)) continue;
        entry.group.remove();
        this.relationshipElements.delete(key);
      }
    }
  }

  applyView() {
    this.viewport.applyView();
  }

  setInteractive(interactive) {
    if (this.interactive === interactive) return;
    this.interactive = interactive;
    this.canvas.classList.toggle("is-loading", !interactive);
    for (const card of this.cards.values()) card.setAttribute("aria-disabled", interactive ? "false" : "true");
  }

  startPan(event) {
    this.viewport.startPan(event);
  }

  movePan(event) {
    this.viewport.movePan(event);
  }

  endPan(event) {
    this.viewport.endPan(event);
  }

  handleWheel(event) {
    this.viewport.handleWheel(event);
  }

  zoomBy(amount) {
    const reserved = window.matchMedia("(max-width: 680px)").matches
      ? 0
      : Math.max(0, Number(this.getViewportInsets().right) || 0);
    const centerX = Math.max(120, (this.canvas.clientWidth - reserved) / 2);
    const centerY = this.canvas.clientHeight / 2;
    const bounds = this.canvas.getBoundingClientRect();
    this.zoomAt(amount, bounds.left + centerX, bounds.top + centerY);
  }

  zoomAt(amount, clientX, clientY) {
    return this.viewport.zoomAt(amount, clientX, clientY);
  }

  fit() {
    if (!this.catalog?.tables.length) return false;
    const entries = this.catalog.tables.map(table => {
      const position = this.positions.get(catalogTableId(table));
      return { ...position, width: this.measuredCardWidth, height: cardHeight(table) };
    });
    const minX = Math.min(...entries.map(item => item.x));
    const minY = Math.min(...entries.map(item => item.y));
    const maxX = Math.max(...entries.map(item => item.x + item.width));
    const maxY = Math.max(...entries.map(item => item.y + item.height));
    const insets = this.getViewportInsets();
    const left = 24;
    const top = 24;
    const right = Math.max(24, Number(insets.right) || 0);
    const bottom = 24 + (insets.bottom || 0);
    return this.viewport.fitBounds({ minX, minY, maxX, maxY }, {
      left,
      top,
      right,
      bottom,
      maxZoom: 1.25,
    });
  }
}
