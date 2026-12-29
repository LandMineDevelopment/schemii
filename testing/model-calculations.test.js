import assert from "node:assert/strict";
import { test } from "node:test";
import { measurePlanIssue, previewOutputs } from "#model/preview-state.js";

const region = { table: "orders", column: "region" };
const product = { table: "sales", column: "product" };
const won = {
  id: "won", visibility: "visible", input: { table: "sales", column: "won", family: "integer" },
  aggregate: "sum", factKey: ["tenant", "id"], requiredScopeIds: ["complete", "recent"], dimensions: [region, product],
};
const attempts = {
  ...won, id: "attempts", input: { ...product, family: "text" }, aggregate: "count_distinct",
  requiredScopeIds: ["recent", "complete"], dimensions: [region],
};
const rate = {
  id: "rate", label: "Conversion", visibility: "visible", units: "", displayFormat: "percent",
  operation: "ratio", numeratorId: "won", denominatorId: "attempts", denominatorGrain: "group", filterScope: "filtered",
};
const pin = { id: "rate", modelRevision: 3 };

test("grouping uses every visible component and counts shared calculations only once", () => {
  const calculations = [rate];
  const rules = (changes = {}) => previewOutputs({ fields: [region], measure: { ...pin, id: calculations.at(-1).id } },
    { revision: 3, definition: { measures: [won, { ...attempts, ...changes }], calculations } });
  for (let i = 1; i <= 7; i++) {
    const previous = calculations.at(-1).id;
    calculations.push({ ...rate, id: String(i), numeratorId: previous, denominatorId: previous });
  }
  assert.deepEqual(rules().groups, [region]);
  assert.equal(rules().limit, 62); // Two distinct inputs, even with repeated references.
  assert(!rules().allows(product));
  for (const changes of [{ visibility: "hidden" }, { aggregate: "max" }, { requiredScopeIds: [] },
    { input: { ...attempts.input, table: "alias" } }, { factKey: ["id", "tenant"] }, { id: "missing" }]) {
    assert(rules(changes).stale);
  }
  calculations.push({ ...rate, id: "ninth", numeratorId: "7" });
  assert.match(rules().issue, /at most 8/);
  calculations.pop();
  calculations[1] = { ...calculations[1], numeratorId: "7" };
  assert.match(rules().issue, /cycle/);
});

test("grouping leaves room for shared operands at every intermediate grain", () => {
  const dimensions = Array.from({ length: 63 }, (_, i) => ({ ...region, column: String(i) }));
  const measures = [won, attempts].map(item => ({ ...item, dimensions }));
  const share = { ...rate, id: "share", operation: "percent_of_total", denominatorId: "won", denominatorGrain: "total" };
  for (const [denominatorId, limit] of [["won", 62], ["rate", 61]]) {
    const result = { ...rate, id: "result", numeratorId: "share", denominatorId };
    const model = { revision: 3, definition: { measures, calculations: [share, rate, result] } };
    const preview = n => previewOutputs({ fields: dimensions.slice(0, n), measure: { ...pin, id: "result" } }, model);
    assert.equal(preview(limit).issue, "");
    assert.equal(preview(limit).limit, limit);
    assert.match(preview(limit + 1).issue, /grouping fields/);
  }
});

test("a matching pin cannot authorize a stale calculation plan", () => {
  const draft = { fields: [], measure: pin, measures: [won, attempts], calculations: [rate] };
  const { operation, numeratorId, denominatorId, denominatorGrain, filterScope } = rate;
  const calculation = { operation, numeratorId, denominatorId, denominatorGrain, filterScope };
  const measure = { ...pin, label: rate.label, units: "", displayFormat: "percent", outputIndex: 0,
    grain: { table: "sales", keyCount: 2 }, effectiveScopes: [], dimensions: [region],
    componentIds: ["won", "attempts"], calculation };
  assert.equal(measurePlanIssue(draft, { measure }), "");
  for (const changes of [{ calculation: { ...calculation, denominatorGrain: "total" } },
    { aggregate: "avg" }, { componentIds: ["won"] }, { dimensions: [product] }, { calculation: undefined }]) {
    assert.match(measurePlanIssue(draft, { measure: { ...measure, ...changes } }), /does not match/);
  }
});
