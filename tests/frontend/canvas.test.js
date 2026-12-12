import assert from "node:assert/strict";
import test from "node:test";

import { CatalogCanvas, columnBadgeDescriptors } from "../../src/schemii/schemii/web/assets/canvas.js";

class ClassList {
  values = new Set();

  add(name) {
    this.values.add(name);
  }

  remove(name) {
    this.values.delete(name);
  }

  toggle(name, force) {
    if (force) this.add(name);
    else this.remove(name);
  }

  contains(name) {
    return this.values.has(name);
  }
}

class PointerTarget {
  constructor() {
    this.listeners = new Map();
    this.capturedPointers = new Set();
    this.classList = new ClassList();
    this.style = {};
    this.attributes = new Map();
  }

  addEventListener(type, listener) {
    const listeners = this.listeners.get(type) || new Set();
    listeners.add(listener);
    this.listeners.set(type, listeners);
  }

  removeEventListener(type, listener) {
    this.listeners.get(type)?.delete(listener);
  }

  setPointerCapture(pointerId) {
    this.capturedPointers.add(pointerId);
  }

  hasPointerCapture(pointerId) {
    return this.capturedPointers.has(pointerId);
  }

  releasePointerCapture(pointerId) {
    this.capturedPointers.delete(pointerId);
  }

  setAttribute(name, value) {
    this.attributes.set(name, value);
  }

  removeAttribute(name) {
    this.attributes.delete(name);
  }

  dispatch(type, values = {}) {
    const event = {
      button: 0,
      pointerId: 7,
      clientX: 0,
      clientY: 0,
      preventDefault() {},
      ...values,
      type,
      currentTarget: this,
    };
    for (const listener of [...(this.listeners.get(type) || [])]) listener(event);
    event.currentTarget = null;
    return event;
  }
}

class FrameScheduler {
  constructor() {
    this.nextId = 1;
    this.callbacks = new Map();
  }

  schedule(callback) {
    const id = this.nextId;
    this.nextId += 1;
    this.callbacks.set(id, callback);
    return id;
  }

  cancel(id) {
    this.callbacks.delete(id);
  }

  flush() {
    const callbacks = [...this.callbacks.values()];
    this.callbacks.clear();
    for (const callback of callbacks) callback();
  }
}

class AttributeTarget {
  constructor() {
    this.writes = [];
  }

  setAttribute(name, value) {
    this.writes.push([name, value]);
  }

  remove() {}
}

function fixture({ getViewportInsets = () => ({}) } = {}) {
  const host = new PointerTarget();
  const stage = { style: {} };
  const zoomOutput = {};
  const frames = new FrameScheduler();
  let savedPositionCount = 0;
  let selectionCount = 0;
  const relationshipColumnSelections = [];
  const keyColumnSelections = [];
  const indexColumnSelections = [];
  const canvas = new CatalogCanvas({
    canvas: host,
    stage,
    layer: { replaceChildren() {} },
    lines: { replaceChildren() {} },
    zoomOutput,
    onSelect() { selectionCount += 1; },
    onRelationshipColumnSelect(table, column) {
      relationshipColumnSelections.push([table.name, column.name]);
    },
    onKeyColumnSelect(table, column) {
      keyColumnSelections.push([table.name, column.name]);
    },
    onIndexColumnSelect(table, column) {
      indexColumnSelections.push([table.name, column.name]);
    },
    onPositionsChanged() {
      savedPositionCount += 1;
    },
    onRelationshipVisibilityChanged() {},
    getViewportInsets,
    scheduleFrame: callback => frames.schedule(callback),
    cancelFrame: frame => frames.cancel(frame),
  });
  const card = new PointerTarget();
  const handle = new PointerTarget();
  const orders = { namespace: "public", name: "orders" };
  const ordersId = "catalog-table:public:orders";
  canvas.catalog = { namespace: "public", tables: [orders], relationships: [] };
  canvas.tableById.set(ordersId, orders);
  canvas.tableIdByName.set("orders", ordersId);
  canvas.tableByName.set("orders", orders);
  canvas.positions.set(ordersId, { x: 100, y: 200 });
  canvas.cards.set(ordersId, card);
  handle.addEventListener("pointerdown", event => canvas.startDrag(event, "orders", card));
  return {
    canvas,
    card,
    frames,
    handle,
    savedPositionCount: () => savedPositionCount,
    selectionCount: () => selectionCount,
    relationshipColumnSelections,
    keyColumnSelections,
    indexColumnSelections,
  };
}

test("pointerup drops a table after the pointerdown event has finished dispatching", () => {
  const { canvas, card, frames, handle, savedPositionCount } = fixture();

  const pointerDown = handle.dispatch("pointerdown", { clientX: 10, clientY: 20 });
  assert.equal(pointerDown.currentTarget, null);
  assert.equal(card.classList.contains("dragging"), true);

  handle.dispatch("pointermove", { clientX: 50, clientY: 70 });
  handle.dispatch("pointerup", { clientX: 50, clientY: 70 });

  assert.equal(canvas.drag, null);
  assert.equal(card.classList.contains("dragging"), false);
  assert.deepEqual(canvas.positions.get("catalog-table:public:orders"), { x: 140, y: 250 });
  assert.equal(savedPositionCount(), 1);
  assert.equal(frames.callbacks.size, 0);
  assert.equal(handle.hasPointerCapture(7), false);
  for (const type of ["pointermove", "pointerup", "pointercancel", "lostpointercapture"]) {
    assert.equal(handle.listeners.get(type)?.size || 0, 0);
  }
});

test("lost pointer capture also closes an active table drag", () => {
  const { canvas, card, handle, savedPositionCount } = fixture();

  handle.dispatch("pointerdown", { clientX: 10, clientY: 20 });
  handle.dispatch("pointermove", { clientX: 25, clientY: 35 });
  handle.capturedPointers.delete(7);
  handle.dispatch("lostpointercapture", { clientX: 25, clientY: 35 });

  assert.equal(canvas.drag, null);
  assert.equal(card.classList.contains("dragging"), false);
  assert.equal(savedPositionCount(), 1);
  assert.deepEqual(canvas.positions.get("catalog-table:public:orders"), { x: 115, y: 215 });
});

test("authoring banner controls do not start a canvas pan", () => {
  const { canvas } = fixture();
  const control = {
    closest(selector) {
      return selector.includes(".relationship-authoring-banner") ? {} : null;
    },
  };

  canvas.canvas.dispatch("pointerdown", { target: control, clientX: 20, clientY: 30 });

  assert.equal(canvas.pan, null);
  assert.equal(canvas.canvas.hasPointerCapture(7), false);
});

test("clearing a table selection updates the card and notifies navigation", () => {
  const { canvas, card, selectionCount } = fixture();
  canvas.selectedId = "catalog-table:public:orders";
  card.classList.add("selected");

  assert.equal(canvas.clearSelection({ notify: true }), true);
  assert.equal(canvas.selectedId, null);
  assert.equal(card.classList.contains("selected"), false);
  assert.equal(card.attributes.get("aria-pressed"), "false");
  assert.equal(selectionCount(), 1);
  assert.equal(canvas.clearSelection({ notify: true }), false);
  assert.equal(selectionCount(), 1);
});

test("many pointer events produce one frame and mutate only incident relationships", () => {
  const { canvas, card, frames, handle, savedPositionCount } = fixture();
  const connected = {
    sourceNamespace: "public",
    sourceTable: "orders",
    sourceColumns: ["customer_id"],
    targetNamespace: "public",
    targetTable: "customers",
    targetColumns: ["id"],
    name: "orders_customer_fkey",
  };
  const unrelated = {
    sourceNamespace: "public",
    sourceTable: "products",
    sourceColumns: ["category_id"],
    targetNamespace: "public",
    targetTable: "categories",
    targetColumns: ["id"],
    name: "products_category_fkey",
  };
  const entry = () => ({
    group: new AttributeTarget(),
    shadow: new AttributeTarget(),
    line: new AttributeTarget(),
    sourceEnd: new AttributeTarget(),
    targetEnd: new AttributeTarget(),
  });
  const connectedEntry = entry();
  const unrelatedEntry = entry();
  const customers = { namespace: "public", name: "customers" };
  canvas.tableByName.set("customers", customers);
  canvas.tableById.set("catalog-table:public:customers", customers);
  canvas.tableIdByName.set("customers", "catalog-table:public:customers");
  canvas.positions.set("catalog-table:public:customers", { x: 600, y: 300 });
  canvas.columnIndexes.set("orders", new Map([["customer_id", 1]]));
  canvas.columnIndexes.set("customers", new Map([["id", 0]]));
  canvas.relationshipsByTable.set("orders", [connected]);
  canvas.relationshipElements.set("public\u0000orders\u0000orders_customer_fkey", connectedEntry);
  canvas.relationshipElements.set("public\u0000products\u0000products_category_fkey", unrelatedEntry);
  canvas.diagramRelationships = new Proxy([connected, unrelated], {
    get(target, property, receiver) {
      if (property === Symbol.iterator) throw new Error("drag rendering scanned every relationship");
      return Reflect.get(target, property, receiver);
    },
  });

  Object.defineProperty(card, "offsetWidth", {
    get() {
      throw new Error("drag rendering forced a card width read");
    },
  });

  handle.dispatch("pointerdown", { clientX: 10, clientY: 20 });
  for (let step = 1; step <= 100; step += 1) {
    handle.dispatch("pointermove", { clientX: 10 + step, clientY: 20 + step });
  }

  assert.equal(frames.callbacks.size, 1);
  assert.equal(card.style.transform, undefined);
  assert.deepEqual(canvas.getPositions(), [{ name: "orders", x: 100, y: 200 }]);
  assert.equal(connectedEntry.line.writes.length, 0);
  frames.flush();

  assert.equal(card.style.transform, "translate3d(100px, 100px, 0)");
  assert.equal(connectedEntry.shadow.writes.length, 1);
  assert.equal(connectedEntry.line.writes.length, 1);
  assert.equal(connectedEntry.sourceEnd.writes.length, 2);
  assert.equal(connectedEntry.targetEnd.writes.length, 2);
  assert.equal(unrelatedEntry.line.writes.length, 0);

  handle.dispatch("pointerup", { clientX: 110, clientY: 120 });
  assert.equal(card.style.transform, "");
  assert.deepEqual(canvas.positions.get("catalog-table:public:orders"), { x: 200, y: 300 });
  assert.equal(savedPositionCount(), 1);
  assert.equal(connectedEntry.line.writes.length, 1);
});

test("revealing a card in the same frame as wheel movement uses the latest transform", () => {
  const { canvas, card, frames } = fixture();
  canvas.canvas.getBoundingClientRect = () => ({ top: 0, left: 0, right: 800, bottom: 600 });
  card.getBoundingClientRect = () => {
    const top = Number(canvas.stage.style.transform.match(/, (-?[\d.]+)px/)[1]);
    return { top, bottom: top + 100, left: 75, right: 377 };
  };
  canvas.canvas.dispatch("wheel", { deltaX: 0, deltaY: 200 });
  canvas.revealElement(card);
  frames.flush();
  assert.equal(card.getBoundingClientRect().top, 12);
});

test("unchanged geometry does no graph work and cancelling a rendered drag restores its edges", () => {
  const { canvas, handle, card, frames, savedPositionCount } = fixture();
  const routes = [];
  canvas.drawRelationships = name => routes.push([name, canvas.positionFor("orders").x]);
  card.offsetWidth = 302;
  canvas.refreshGeometry();
  canvas.setPositions(canvas.getPositions());
  assert.deepEqual(routes, []);
  card.offsetWidth = 280;
  canvas.refreshGeometry();
  handle.dispatch("pointerdown");
  handle.dispatch("pointermove", { clientX: 20 });
  frames.flush();
  canvas.discardDrag();
  assert.deepEqual(routes, [[undefined, 100], ["orders", 120], ["orders", 100]]);
  assert.equal(savedPositionCount(), 0);
});

test("returning to the origin redraws but does not save a layout revision", () => {
  const { canvas, card, frames, handle, savedPositionCount } = fixture();

  handle.dispatch("pointerdown", { clientX: 10, clientY: 20 });
  handle.dispatch("pointermove", { clientX: 50, clientY: 60 });
  frames.flush();
  assert.equal(card.style.transform, "translate3d(40px, 40px, 0)");

  handle.dispatch("pointermove", { clientX: 10, clientY: 20 });
  handle.dispatch("pointerup", { clientX: 10, clientY: 20 });

  assert.equal(card.style.transform, "");
  assert.deepEqual(canvas.getPositions(), [{ name: "orders", x: 100, y: 200 }]);
  assert.equal(savedPositionCount(), 0);
});

test("fit uses cached card geometry without layout reads", () => {
  const { canvas, card } = fixture();
  canvas.canvas.clientWidth = 1_200;
  canvas.canvas.clientHeight = 800;
  canvas.catalog.tables[0].columns = [{ name: "id" }];
  Object.defineProperty(card, "offsetHeight", {
    get() {
      throw new Error("fit forced a card height read");
    },
  });
  const previousWindow = globalThis.window;
  try {
    globalThis.window = {
      matchMedia() {
        return { matches: false };
      },
    };
    assert.equal(canvas.fit(), true);
    assert.match(canvas.stage.style.transform, /^translate\(.+\) scale\(.+\)$/);
  } finally {
    if (previousWindow === undefined) delete globalThis.window;
    else globalThis.window = previousWindow;
  }
});

test("fit reserves space reported by the active dock layout", () => {
  const { canvas } = fixture({ getViewportInsets: () => ({ right: 42 }) });
  canvas.catalog.tables[0].columns = [];
  let receivedInsets = null;
  canvas.viewport.fitBounds = (_bounds, insets) => {
    receivedInsets = insets;
    return true;
  };
  const previousWindow = globalThis.window;
  try {
    globalThis.window = { matchMedia: () => ({ matches: false }) };
    assert.equal(canvas.fit(), true);
  } finally {
    if (previousWindow === undefined) delete globalThis.window;
    else globalThis.window = previousWindow;
  }
  assert.equal(receivedInsets.right, 42);
});

test("clearing a catalog cancels a pending drag frame without stale writes", () => {
  const { canvas, card, frames, handle, savedPositionCount } = fixture();
  handle.dispatch("pointerdown", { clientX: 10, clientY: 20 });
  handle.dispatch("pointermove", { clientX: 80, clientY: 90 });
  assert.equal(frames.callbacks.size, 1);

  canvas.clear();
  frames.flush();

  assert.equal(canvas.drag, null);
  assert.equal(frames.callbacks.size, 0);
  assert.equal(card.style.transform, "");
  assert.equal(savedPositionCount(), 0);
});

test("relationship indexing includes target edges and indexes self-edges once", () => {
  const { canvas } = fixture();
  const targetEdge = {
    sourceNamespace: "public",
    sourceTable: "customers",
    targetNamespace: "public",
    targetTable: "orders",
  };
  const selfEdge = {
    sourceNamespace: "public",
    sourceTable: "orders",
    targetNamespace: "public",
    targetTable: "orders",
  };
  canvas.catalog.relationships = [targetEdge, selfEdge];

  canvas.updateDiagramRelationships();

  assert.deepEqual(canvas.relationshipsByTable.get("orders"), [targetEdge, selfEdge]);
  assert.deepEqual(canvas.relationshipsByTable.get("customers"), [targetEdge]);
});

test("selection updates only the previous and next cards in a large catalog", () => {
  const { canvas } = fixture();
  canvas.selectedId = "catalog-table:public:orders";
  for (let index = 0; index < 2_000; index += 1) {
    const name = `table_${index}`;
    const table = { namespace: "public", name };
    const tableId = `catalog-table:public:${name}`;
    canvas.tableByName.set(name, table);
    canvas.tableById.set(tableId, table);
    canvas.tableIdByName.set(name, tableId);
    canvas.cards.set(tableId, new PointerTarget());
  }

  canvas.select("table_1999");

  const changedCards = [...canvas.cards.entries()].filter(([, card]) => card.attributes.has("aria-pressed"));
  assert.deepEqual(changedCards.map(([id]) => id), [
    "catalog-table:public:orders",
    "catalog-table:public:table_1999",
  ]);
  assert.equal(canvas.cards.get("catalog-table:public:orders").attributes.get("aria-pressed"), "false");
  assert.equal(canvas.cards.get("catalog-table:public:table_1999").attributes.get("aria-pressed"), "true");
});

test("an explicit same-table selection notifies the inspector without redrawing selection", () => {
  const { canvas, selectionCount } = fixture();
  canvas.selectedId = "catalog-table:public:orders";

  canvas.select("orders", { notify: true });

  assert.equal(selectionCount(), 1);
});

test("detached canvas selection and positions survive a table rename by stable ID", () => {
  const { canvas } = fixture();
  canvas.render = () => {};
  const before = {
    namespace: "desired",
    tables: [{ designId: "table-1", namespace: "desired", name: "orders", columns: [] }],
    relationships: [],
  };
  const after = {
    namespace: "desired",
    tables: [{ designId: "table-1", namespace: "desired", name: "purchases", columns: [] }],
    relationships: [],
  };

  canvas.setCatalog(before, [{ name: "orders", x: 140, y: 220 }], "table-1");
  canvas.select("table-1");
  canvas.setCatalog(after, [{ name: "purchases", x: 140, y: 220 }], "table-1");

  assert.equal(canvas.selectedId, "table-1");
  assert.equal(canvas.selectedTable().name, "purchases");
  assert.deepEqual(canvas.getPositions(), [{ name: "purchases", x: 140, y: 220 }]);
});

test("catalog rendering takes selection only from canonical workspace state", () => {
  const { canvas } = fixture();
  canvas.render = () => {};
  const catalog = {
    namespace: "desired",
    tables: [{ designId: "table-1", namespace: "desired", name: "orders", columns: [] }],
    relationships: [],
  };
  canvas.selectedId = "table-1";

  canvas.setCatalog(catalog, [], null);

  assert.equal(canvas.selectedId, null);
  assert.equal(canvas.selectedTable(), null);
});

test("authoritative layout positions update existing cards without rebuilding the canvas", () => {
  const { canvas, card } = fixture();
  let renderCount = 0;
  canvas.render = () => { renderCount += 1; };

  canvas.setPositions([{ name: "orders", x: 360, y: 410 }]);

  assert.equal(renderCount, 0);
  assert.equal(card.style.left, "360px");
  assert.equal(card.style.top, "410px");
  assert.deepEqual(canvas.getPositions(), [{ name: "orders", x: 360, y: 410 }]);
});

test("relationship mode exposes graphical source and eligible target columns", () => {
  const { canvas, relationshipColumnSelections } = fixture();
  const sourceTable = {
    name: "orders",
    columns: [{ name: "customer_id" }],
    primaryKey: null,
    uniqueConstraints: [],
  };
  let scans = 0;
  const targetTable = {
    name: "customers",
    columns: [{ name: "id" }, { name: "email" }, { name: "name" }],
    primaryKey: { columns: ["id"] },
    get uniqueConstraints() { scans++; return [{ columns: ["email"] }]; },
  };
  const sourceRow = new PointerTarget();
  const targetRow = new PointerTarget();
  const uniqueRow = new PointerTarget();
  const invalidRow = new PointerTarget();
  canvas.catalog.tables = [sourceTable, targetTable];
  canvas.tableByName = new Map([[sourceTable.name, sourceTable], [targetTable.name, targetTable]]);
  canvas.columnRows.set("orders\u0000customer_id", { row: sourceRow, table: sourceTable, column: sourceTable.columns[0] });
  canvas.columnRows.set("customers\u0000id", { row: targetRow, table: targetTable, column: targetTable.columns[0] });
  canvas.columnRows.set("customers\u0000email", { row: uniqueRow, table: targetTable, column: targetTable.columns[1] });
  canvas.columnRows.set("customers\u0000name", { row: invalidRow, table: targetTable, column: targetTable.columns[2] });

  canvas.setRelationshipMode({ enabled: true, source: { tableName: "orders", columnName: "customer_id" } });

  assert.equal(canvas.canvas.classList.contains("relationship-mode"), true);
  assert.equal(sourceRow.classList.contains("relationship-source"), true);
  assert.equal(targetRow.classList.contains("relationship-target"), true);
  assert.equal(uniqueRow.classList.contains("relationship-target"), true);
  assert.equal(invalidRow.classList.contains("relationship-invalid"), true);
  assert.equal(targetRow.attributes.get("role"), "button");
  assert.equal(canvas.selectRelationshipColumn("customers", "id"), true);
  assert.deepEqual(relationshipColumnSelections, [["customers", "id"]]);

  canvas.setRelationshipMode({ enabled: false });
  assert.equal(canvas.canvas.classList.contains("relationship-mode"), false);
  assert.equal(targetRow.attributes.has("role"), false);
  assert.equal(scans, 1, "relationship targets share one unique key index per table");
});

test("key mode preserves ordered same-table graphical column selection", () => {
  const { canvas, keyColumnSelections } = fixture();
  const orders = {
    name: "orders",
    columns: [{ name: "tenant_id" }, { name: "order_number" }],
    primaryKey: null,
    uniqueConstraints: [],
  };
  const customers = {
    name: "customers",
    columns: [{ name: "id" }],
    primaryKey: { columns: ["id"] },
    uniqueConstraints: [],
  };
  const tenantRow = new PointerTarget();
  const orderRow = new PointerTarget();
  const otherTableRow = new PointerTarget();
  canvas.catalog.tables = [orders, customers];
  canvas.tableByName = new Map([[orders.name, orders], [customers.name, customers]]);
  canvas.columnRows.set("orders\u0000tenant_id", { row: tenantRow, table: orders, column: orders.columns[0] });
  canvas.columnRows.set("orders\u0000order_number", { row: orderRow, table: orders, column: orders.columns[1] });
  canvas.columnRows.set("customers\u0000id", { row: otherTableRow, table: customers, column: customers.columns[0] });

  canvas.setKeyMode({ enabled: true, tableName: "orders", columnNames: ["tenant_id"] });

  assert.equal(canvas.canvas.classList.contains("key-mode"), true);
  assert.equal(tenantRow.classList.contains("key-selected"), true);
  assert.equal(tenantRow.attributes.get("aria-pressed"), "true");
  assert.equal(orderRow.attributes.get("aria-pressed"), "false");
  assert.equal(otherTableRow.classList.contains("key-invalid"), true);
  assert.equal(otherTableRow.attributes.get("aria-disabled"), "true");
  assert.equal(canvas.selectKeyColumn("customers", "id"), false);
  assert.equal(canvas.selectKeyColumn("orders", "order_number"), true);
  assert.deepEqual(keyColumnSelections, [["orders", "order_number"]]);

  canvas.setKeyMode({ enabled: false });
  assert.equal(canvas.canvas.classList.contains("key-mode"), false);
  assert.equal(tenantRow.attributes.has("role"), false);
  assert.equal(otherTableRow.classList.contains("key-invalid"), false);
});

test("index mode exposes ordered same-table graphical column selection", () => {
  const { canvas, indexColumnSelections } = fixture();
  const orders = {
    name: "orders",
    columns: [{ name: "created_at" }, { name: "status" }],
    primaryKey: null,
    uniqueConstraints: [],
  };
  const customers = {
    name: "customers",
    columns: [{ name: "id" }],
    primaryKey: { columns: ["id"] },
    uniqueConstraints: [],
  };
  const createdRow = new PointerTarget();
  const statusRow = new PointerTarget();
  const otherRow = new PointerTarget();
  canvas.catalog.tables = [orders, customers];
  canvas.tableByName = new Map([[orders.name, orders], [customers.name, customers]]);
  canvas.columnRows.set("orders\u0000created_at", { row: createdRow, table: orders, column: orders.columns[0] });
  canvas.columnRows.set("orders\u0000status", { row: statusRow, table: orders, column: orders.columns[1] });
  canvas.columnRows.set("customers\u0000id", { row: otherRow, table: customers, column: customers.columns[0] });

  canvas.setIndexMode({ enabled: true, tableName: "orders", columnNames: ["created_at"] });

  assert.equal(canvas.canvas.classList.contains("index-mode"), true);
  assert.equal(createdRow.classList.contains("index-selected"), true);
  assert.equal(otherRow.classList.contains("index-invalid"), true);
  assert.equal(canvas.selectIndexColumn("customers", "id"), false);
  assert.equal(canvas.selectIndexColumn("orders", "status"), true);
  assert.deepEqual(indexColumnSelections, [["orders", "status"]]);

  canvas.setIndexMode({ enabled: false });
  assert.equal(canvas.canvas.classList.contains("index-mode"), false);
  assert.equal(createdRow.attributes.has("role"), false);
});

test("unbound index mode allows the first column to come from any table", () => {
  const { canvas, indexColumnSelections } = fixture();
  const orders = {
    name: "orders",
    columns: [{ name: "created_at" }],
    primaryKey: null,
    uniqueConstraints: [],
  };
  const customers = {
    name: "customers",
    columns: [{ name: "email" }],
    primaryKey: null,
    uniqueConstraints: [],
  };
  const orderRow = new PointerTarget();
  const customerRow = new PointerTarget();
  canvas.catalog.tables = [orders, customers];
  canvas.tableByName = new Map([[orders.name, orders], [customers.name, customers]]);
  canvas.columnRows.set("orders\u0000created_at", { row: orderRow, table: orders, column: orders.columns[0] });
  canvas.columnRows.set("customers\u0000email", { row: customerRow, table: customers, column: customers.columns[0] });

  canvas.setIndexMode({ enabled: true });

  assert.equal(orderRow.classList.contains("index-invalid"), false);
  assert.equal(customerRow.classList.contains("index-invalid"), false);
  assert.equal(canvas.selectIndexColumn("customers", "email"), true);
  assert.deepEqual(indexColumnSelections, [["customers", "email"]]);
});

test("column symbols distinguish primary, unique, composite, and foreign roles", () => {
  const table = {
    primaryKey: { name: "orders_pkey", columns: ["tenant_id"] },
    uniqueConstraints: [
      { name: "orders_number_key", columns: ["number"] },
      { name: "orders_tenant_number_key", columns: ["tenant_id", "number"] },
      { name: "orders_tenant_external_key", columns: ["tenant_id", "external_id"] },
    ],
  };

  assert.deepEqual(columnBadgeDescriptors(table, {
    single: ["orders_tenant_fkey"],
    composite: ["orders_account_fkey", "orders_region_fkey"],
  }, "tenant_id"), [
    { kind: "primary", label: "Primary key: orders_pkey", count: 1 },
    { kind: "composite-unique", label: "2 composite unique keys: orders_tenant_number_key, orders_tenant_external_key", count: 2 },
    { kind: "foreign", label: "Foreign key: orders_tenant_fkey", count: 1 },
    { kind: "composite-foreign", label: "2 composite foreign keys: orders_account_fkey, orders_region_fkey", count: 2 },
  ]);
  assert.deepEqual(columnBadgeDescriptors(table, null, "number"), [
    { kind: "unique", label: "Unique key: orders_number_key", count: 1 },
    { kind: "composite-unique", label: "Composite unique key: orders_tenant_number_key", count: 1 },
  ]);
});
