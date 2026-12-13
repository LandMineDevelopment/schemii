import assert from "node:assert/strict";
import test from "node:test";

import { inspectionRoutes } from "../../src/schemii/schemii/web/assets/inspection-map.js";
import { CatalogCanvas } from "../../src/schemii/schemii/web/assets/canvas.js";
import { buildDbMapModel } from "../../src/schemii/schemii/web/assets/db-map.js";
import { buildEntryCatalog, entriesForLens } from "../../src/schemii/schemii/web/assets/system-graph.js";

function sourceObject(id, name, kind = "helper") {
  return {
    id,
    name,
    qualname: `ExampleGateway.${name}`,
    module: "schemii.example",
    kind,
    docstring: "Derived intent.",
    docstringTruncated: false,
    location: {
      path: "schemii/example.py",
      sourceStartLine: 10,
      definitionLine: 10,
      endLine: 12,
    },
    source: {
      available: true,
      sha256: id.padEnd(64, "0").slice(0, 64),
      text: `def ${name}():\n    pass\n`,
      tokens: [["keyword", "def"], ["plain", ` ${name}():\n    `], ["keyword", "pass"], ["plain", "\n"]],
      truncated: false,
    },
  };
}

const contractClass = sourceObject("contract-class", "ExampleGateway", "gateway-contract");
const implementationClass = sourceObject("implementation-class", "LiveGateway", "gateway-implementation");
const contractMethod = sourceObject("contract-read", "read", "gateway-contract");
const implementationMethod = sourceObject("implementation-read", "read", "gateway-operation");
const execute = sourceObject("helper-execute", "_execute", "helper");

const databaseDocument = {
  schemaVersion: 1,
  analysis: { kind: "bounded-python-source" },
  gateway: {
    serviceName: "postgres",
    contractObjectId: contractClass.id,
    implementationObjectId: implementationClass.id,
  },
  operations: [{
    id: "read",
    name: "read",
    contractObjectId: contractMethod.id,
    implementationObjectId: implementationMethod.id,
    parameters: [{ name: "namespace", kind: "positional_or_keyword", annotation: "str", required: true }],
    returnAnnotation: "Catalog",
    implementationDigest: "a".repeat(64),
  }],
  callables: [{
    objectId: implementationMethod.id,
    depth: 0,
    calls: [{
      sequence: 1,
      expression: "self._execute",
      objectId: execute.id,
      resolution: "runtime-binding",
      line: 11,
      queryIds: ["sql:catalog"],
    }],
    queryIds: ["sql:catalog"],
    inlineStatements: [],
    truncated: { calls: false },
  }, {
    objectId: execute.id,
    depth: 1,
    calls: [],
    queryIds: [],
    inlineStatements: [],
    truncated: { calls: false },
  }],
  queries: [{
    id: "sql:catalog",
    name: "CATALOG_QUERY",
    marker: "schemii_catalog",
    statement: "SELECT",
    placeholderCount: 1,
    resultColumns: ["oid", "relname"],
    catalogObjects: ["pg_catalog.pg_class"],
    location: { path: "schemii/queries.py", definitionLine: 4, endLine: 8 },
    sha256: "b".repeat(64),
    sql: "SELECT * FROM pg_catalog.pg_class WHERE relnamespace = %s",
    truncated: false,
  }],
  objects: [contractClass, implementationClass, contractMethod, implementationMethod, execute],
};

const routeDocument = {
  schemaVersion: 1,
  objects: [sourceObject("route-handler", "get_catalog", "handler"), implementationMethod],
  routes: [{
    id: "get:/catalog",
    method: "get",
    path: "/catalog",
    operationId: "get_catalog",
    endpointId: "route-handler",
    calls: [{ objectId: implementationMethod.id, expression: "services.postgres.read", line: 20 }],
  }],
};

test("DB map joins runtime gateway operations to API callers and reachable SQL", () => {
  const model = buildDbMapModel(databaseDocument, inspectionRoutes(routeDocument));

  assert.equal(model.serviceName, "postgres");
  assert.equal(model.contract.name, "ExampleGateway");
  assert.equal(model.implementation.name, "LiveGateway");
  assert.equal(model.operations.length, 1);
  const operation = model.operations[0];
  assert.equal(operation.name, "read");
  assert.equal(operation.returnAnnotation, "Catalog");
  assert.deepEqual(operation.parameters.map(parameter => parameter.name), ["namespace"]);
  assert.deepEqual(operation.queries.map(query => query.name), ["CATALOG_QUERY"]);
  assert.deepEqual(operation.queries[0].resultColumns, ["oid", "relname"]);
  assert.deepEqual(operation.callers.map(route => route.id), ["get:/catalog"]);
  assert.match(operation.searchText, /pg_catalog\.pg_class/);
});

test("operation search includes named SQL and only reachable inline SQL", () => {
  const document = structuredClone(databaseDocument);
  document.callables[1].inlineStatements = [
    { expression: "SELECT set_config('statement_timeout', '0', true)" },
    { expression: "BEGIN TRANSACTION READ ONLY" },
  ];
  document.objects.push(sourceObject("unrelated", "other"));
  document.callables.push({ objectId: "unrelated", inlineStatements: [{ expression: "SET LOCAL work_mem" }] });
  const entries = entriesForLens({ database: buildDbMapModel(document) }, "database");
  for (const query of ["SELECT set_config", "BEGIN TRANSACTION", "where relnamespace"]) {
    assert.equal(buildEntryCatalog(entries, { query }).visibleCount, 1, query);
  }
  assert.equal(buildEntryCatalog(entries, { query: "SET LOCAL work_mem" }).visibleCount, 0);
});

test("DB map rejects non-versioned inspection data instead of guessing", () => {
  assert.throws(
    () => buildDbMapModel({ schemaVersion: 2 }),
    /unsupported schema version/,
  );
});

test("catalog canvas arrow keys pan the graph when its host is focused", () => {
  const listeners = new Map();
  const host = {
    ownerDocument: { activeElement: null },
    clientWidth: 800,
    clientHeight: 600,
    style: {},
    classList: { add() {}, remove() {} },
    addEventListener(type, callback) { listeners.set(type, callback); },
    removeEventListener(type) { listeners.delete(type); },
  };
  const stage = { style: {} };
  const canvas = new CatalogCanvas({
    canvas: host,
    stage,
    layer: {},
    lines: {},
    zoomOutput: {},
    onSelect() {},
    onPositionsChanged() {},
    onRelationshipVisibilityChanged() {},
    scheduleFrame() { return 1; },
    cancelFrame() {},
  });
  host.ownerDocument.activeElement = host;
  let prevented = false;
  listeners.get("keydown")({ target: host, key: "ArrowDown", preventDefault() { prevented = true; } });

  assert.equal(prevented, true);
  assert.equal(canvas.viewport.getView().y, 22);
  assert.match(stage.style.transform, /translate\(75px, 22px\)/);
  canvas.viewport.destroy();
});
