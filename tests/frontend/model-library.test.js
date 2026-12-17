import test from "node:test";
import assert from "node:assert/strict";
import { modelFromCatalog } from "#model/model-draft.js";

const catalog = { connectionId: "source", namespace: "Sales", fingerprint: "native-hash",
  sourceToken: "opaque-binding", tables: [{ name: "people", columns: [{ name: "id" }] }], relationships: [] };

test("model creation preserves both inspected values without storing the source token in the draft", () => {
  const body = modelFromCatalog("Report", "source", "Sales", catalog);
  assert.equal(body.catalogFingerprint, catalog.fingerprint);
  assert.equal(body.sourceToken, catalog.sourceToken);
  assert.equal(body.definition.root, "people");
  for (const part of [body.definition, body.explore, body.layout]) {
    assert.ok(!JSON.stringify(part).includes(catalog.sourceToken));
  }
});

test("model creation refuses an incomplete catalog or a changed source selection", () => {
  for (const change of [{ connectionId: "other" }, { namespace: "other" }, { fingerprint: "" }, { sourceToken: undefined }]) {
    assert.throws(() => modelFromCatalog("Report", "source", "Sales", { ...catalog, ...change }), /source changed/);
  }
});
