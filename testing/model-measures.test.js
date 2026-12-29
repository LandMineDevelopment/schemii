import assert from "node:assert/strict";
import { test } from "node:test";
import { modelFromCatalog } from "#model/model-draft.js";
import { previewOutputs, reconcilePreview } from "#model/preview-state.js";
import { desktop, editor, expect, phone, table } from "./model-editor-fixture.js";

const capture = (page, name) => process.env.SCHEMII_SCREENSHOTS &&
  page.screenshot({ path: `${process.env.SCHEMII_SCREENSHOTS}/measure-${name}-${page.viewportSize().width}.png` });
const region = { table: "orders", column: "region" };
const product = { table: "lines", column: "product" };
const measure = {
  id: "sold", label: "Units sold", visibility: "visible",
  input: { table: "lines", column: "quantity", family: "integer" }, factKey: ["order_id", "line"],
  aggregate: "sum", dimensions: [product, region], timeField: { table: "orders", column: "placed" },
  requiredScopeIds: ["completed"], units: "pieces", displayFormat: "number", additivity: "additive",
};
const pin = { id: measure.id, modelRevision: 3 };
const inline = [{ table: "lines", column: "quantity", aggregate: "avg" }];
const field = item => ({ ...item, aggregate: "none" });
const scope = {
  id: "completed", label: "Completed orders", kind: "required", requirement: "optional",
  alternatives: [{ id: "done", label: "Done", inputs: [],
    conditions: [{ table: "orders", column: "status", operator: "eq", value: "done" }] }],
};

test("a stale saved query keeps its grouping and never inherits or upgrades a pin", () => {
  const model = { revision: 3, definition: { measures: [measure] } };
  const draft = { nodes: [], scopes: [], fields: [], measure: pin, selections: {}, reportFilters: [], root: "" };
  const stale = { ...pin, modelRevision: 2 };
  const explore = { measure: stale, fields: [field(region)] };
  const restored = reconcilePreview(explore, draft, { tables: [] });
  assert.deepEqual(restored.explore.fields, explore.fields);
  assert.deepEqual(restored.explore.measure, stale);
  assert.match(previewOutputs(restored.explore, model).issue, /revision 2/);
  assert.equal(reconcilePreview({ fields: [] }, draft, { tables: [] }).explore.measure, undefined);
  const rules = previewOutputs(draft, model);
  assert.equal(rules.limit, 63);
  assert(rules.allows(field(region)));
  assert(!rules.allows({ ...region, aggregate: "count" }));
  assert(!rules.allows({ ...region, table: "other" }));
  assert.match(previewOutputs({ ...draft, fields: Array(64).fill(region) }, model).issue, /63/);
});

// Exercise the mounted editor, including the normal query reservation, result
// and release lifecycle. Only the server side of the protocol is simulated.
async function mounted(t, viewport, existing = false) {
  const calculations = existing === "calculations";
  const lines = table("lines", ["order_id", "line", "quantity", "product", ...(calculations ? ["attempts"] : [])]);
  if (calculations) lines.columns[4].family = lines.columns[4].dataType = "integer";
  lines.primaryKey = ["order_id", "line"];
  lines.uniqueKeys = [["quantity"], ["line", "order_id"]];
  Object.assign(lines.columns[1], { family: "integer", dataType: "integer", nullable: false });
  lines.columns[2].family = lines.columns[2].dataType = "integer";
  const orders = table("orders", ["id", "region", "placed", "status"]);
  orders.columns[2].family = orders.columns[2].dataType = "date";
  const tags = table("tags", ["id", "order_id", "tag"]);
  const relationships = ["lines", "tags"].map(sourceTable => ({
    sourceTable, sourceColumn: "order_id", targetTable: "orders", targetColumn: "id", id: sourceTable + "_orders",
  }));
  const { page, $, api } = await editor(t, { tables: [lines, orders, tags], relationships });
  const model = { ...modelFromCatalog("Order activity", "source", "main", api.catalog),
    id: "current", database: api.catalog.database, revision: 3, layoutRevision: 5, exploreRevision: 7 };
  model.definition.scopes = [scope];
  model.definition.exposedFields = model.definition.exposedFields.filter(item => item.column !== "line");
  model.explore.fields = inline;
  if (existing) {
    model.definition.scopes.push({ ...scope, id: "tag", label: "Tag", requirement: "required" });
    model.definition.measures = [structuredClone(measure)];
    Object.assign(model.explore, { measure: pin, fields: [field(region)] });
  }
  if (calculations) {
    model.definition.measures.push(
      { ...measure, id: "attempts", label: "Attempts", input: { ...measure.input, column: "attempts" }, dimensions: [region] },
      { ...measure, id: "private", label: "Private", visibility: "hidden" },
      { ...measure, id: "other", label: "All orders", requiredScopeIds: [] },
    );
    model.explore.reportFilters = [{ id: "east", label: "East coast", mode: "rows",
      conditions: [{ ...region, operator: "eq", value: "East" }] }];
    model.explore.fields.push(field(product));
    model.explore.limit = 1;
  }
  api.models = [model];
  const writes = [], validations = [], executions = [], previews = [], releases = [];
  const inlinePlan = api.validate;
  function plan(explore) {
    const { measures, calculations = [] } = model.definition;
    const item = [...measures, ...calculations].find(entry => entry.id === explore.measure.id);
    const { operation, numeratorId, denominatorId, denominatorGrain, filterScope } = item;
    const expression = item.aggregate ? { aggregate: item.aggregate, dimensions: item.dimensions }
      : { calculation: { operation, numeratorId, denominatorId, denominatorGrain, filterScope },
          componentIds: ["sold", "attempts"], dimensions: [region] };
    return { ...inlinePlan().json, grain: explore.fields.length ? "Grouped rows" : "Total",
      sql: 'SELECT SUM("quantity") FROM "lines"', activeScopes: existing ? ["completed", "tag"] : ["completed"], usedRelationships: ["lines_orders"],
      measure: { ...explore.measure, label: item.label, ...expression, units: item.units,
        displayFormat: item.displayFormat, outputIndex: explore.fields.length, grain: { table: "lines", keyCount: 2 },
        effectiveScopes: [{ id: "completed", alternativeId: "done", requiredByMeasure: true }] } };
  }
  api.validate = body => {
    validations.push(body);
    return body.explore.measure ? { json: plan(body.explore) } : inlinePlan();
  };
  await page.route("**/api/v1/**", route => {
    const request = route.request();
    const path = new URL(request.url()).pathname.replace(/^\/api\/v1\/(schemoo\/models\/current|common)/, "");
    const send = json => route.fulfill({ json });
    const body = request.postDataJSON();
    if (path.startsWith("/previews") || path === "/explore") {
      // Match the serialized ScopeSelection, even when the draft omitted active.
      for (const choice of Object.values(body?.explore?.selections || {})) choice.active ??= false;
    }
    const key = `${request.method()} ${path}`;
    switch (key) {
      case "PUT ":
      case "PUT /explore": {
        writes.push(body);
        const { expectedRevision, ...data } = body;
        const revision = body.definition ? "revision" : "exploreRevision";
        Object.assign(model, structuredClone(data), { [revision]: expectedRevision + 1 });
        if (model.explore.measure === null) delete model.explore.measure;
        if (!model.definition.measures?.length) delete model.definition.measures;
        if (!model.definition.calculations?.length) delete model.definition.calculations;
        return send(model);
      }
      case "GET /previews": return send({ previews });
      case "POST /previews": {
        const record = { ...body, id: previews.length ? "copy" : "saved", revision: 1 };
        previews.push(record);
        return send(record);
      }
      case "PUT /previews/saved":
        writes.push(body);
        return send({ ...body, revision: body.expectedRevision + 1, id: "saved" });
      case "POST /query-controls": return send({ id: "ctl_" + "a".repeat(32) });
      case "POST /executions":
        executions.push(body);
        return send({ execution: { id: "run", status: "succeeded", results: [{ id: "output" }] }, plan: plan(body.explore) });
      case "GET /query-executions/run/results/output":
        if (calculations) return send({ columns: [{ name: "region" }, { name: "Conversion", dataType: "numeric" }],
          rows: [["East", 10 / 92]] });
        return send({ columns: [{ name: "region" }, { name: "Units sold", dataType: "integer" }], rows: [["East", 10]] });
      case "DELETE /query-executions/run/results/output":
        releases.push(path);
        return route.fulfill({ status: 204 });
      default: return route.fallback();
    }
  });
  await page.emulateMedia({ reducedMotion: "reduce" });
  await page.setViewportSize(viewport);
  await page.goto("https://model.invalid/schemoo?model=current");
  await expect($("#run")).toBeEnabled();
  const button = name => page.getByRole("button", { name, exact: true });
  const pick = async (name, option) => {
    await page.getByRole("combobox", { name, exact: true }).click();
    await page.getByRole("option", { name: option, exact: true }).click();
  };
  return { page, $, button, pick, api, model, writes, validations, executions, releases, previews };
}

for (const viewport of [desktop, phone]) test(`author, save, group and execute a measure at ${viewport.width}px`, async t => {
  const { page, $, button, pick, model, writes, validations, executions, releases, previews } = await mounted(t, viewport);
  await $("#show-explore").click();
  await button("New measure").click();
  const name = page.getByLabel("Measure name", { exact: true });
  await expect(name).toBeFocused();
  await name.fill("Discard");
  await page.keyboard.press("Escape");
  await expect(button("New measure")).toBeFocused();
  await expect($("#save-model")).toBeDisabled();
  await $("#show-model").click();
  await button("New measure").click();
  await button("Apply to model").click();
  await expect(name).toBeFocused();
  await expect(name).toHaveAttribute("aria-invalid", "true");
  await expect($(".mf-dialog-error")).toBeInViewport();
  await capture(page, "error");
  await name.fill(measure.label);
  const input = page.getByLabel("Input field", { exact: true });
  await input.selectOption("product");
  await expect(page.getByLabel("Aggregate", { exact: true }).locator("option[value=sum]")).toHaveCount(0);
  await input.selectOption("quantity");
  await expect(page.getByLabel("Ordered fact key").locator("option")).toHaveCount(2);
  await page.getByLabel("Time field").selectOption({ label: "orders · placed" });
  await page.getByLabel("Display format").selectOption("number");
  await page.getByLabel("Units", { exact: true }).fill("pieces");
  for (const label of ["lines · product", "orders · region", "Completed orders"]) {
    await page.getByRole("checkbox", { name: label, exact: true }).check();
  }
  await expect($(".measure-checks")).toHaveCount(2);
  await expect($(".measure-checks").first()).toContainText("Excluded to prevent repeated facts · tags");
  assert(await $(".measure-body").evaluate(node => node.scrollWidth <= node.clientWidth));
  await capture(page, "editor");
  await button("Apply to model").click();
  await expect(button("Edit measure Units sold")).toBeFocused();
  await expect($("#run")).toBeDisabled();
  await capture(page, "model");
  await $("#save-model").click();
  await expect($("#run")).toBeEnabled();
  const saved = model.definition.measures[0];
  assert(saved.id);
  assert.deepEqual(saved, { ...measure, id: saved.id });
  assert.equal(writes[0].expectedRevision, 3);
  await $("#reload-model").click();
  await expect($("#run")).toBeEnabled();
  await $("#show-explore").click();
  await pick("Saved measure", measure.label);
  await $(".ui-confirmation").getByText("Cancel").click();
  await expect($("#measure-preview input")).toBeFocused();
  await expect($(".preview-output input")).toHaveValue("Average");
  await pick("Saved measure", measure.label);
  await button("Use measure").click();
  await expect($(".measure-plan")).toContainText("Completed orders (required by measure)");
  await expect($(".measure-plan")).toContainText("lines (order_id + line)");
  await expect($(".measure-plan")).toContainText("pieces");
  await expect($(".mf-scope-status")).toContainText("Required by measure");
  await expect($("[data-scope-toggle]")).toHaveCount(0);
  const total = validations.at(-1);
  assert(!("definition" in total));
  assert.deepEqual(total.explore.fields, []);
  assert.equal(total.expectedRevision, 4);
  assert.deepEqual(total.explore.measure, { id: saved.id, modelRevision: 4 });
  await expect($("#preview-root")).toBeHidden();
  await expect($("#fields .preview-add-table")).toHaveCount(0);
  const inputAction = $(".sc-quick[aria-label='Add lines.quantity to preview']");
  await expect(inputAction).toBeDisabled();
  await expect(inputAction.locator("..")).toHaveClass(/sc-output/);
  await pick("Grouping field", "orders · region");
  await button("Add grouping field").click();
  await page.keyboard.press("Escape");
  await expect($("#run")).toBeEnabled();
  await expect($("#fields .grouping input")).toBeFocused();
  assert(await $("#explore-pane").evaluate(node => node.scrollWidth <= node.clientWidth));
  await page.mouse.move(0, 0);
  await capture(page, "explore");
  await $("#run").click();
  await expect($("#results td").last()).toHaveText("10");
  await expect($("#results-tab")).toBeFocused();
  await expect($("#result-status")).toContainText("Units sold · pieces · revision 4");
  assert.deepEqual(executions[0].explore, { ...total.explore, fields: [field(region)] });
  assert.equal(executions[0].expectedRevision, 4);
  assert.equal(releases.length, 1);
  await capture(page, "result");
  await $("#sql-tab").click();
  await expect($("#sql")).toHaveText('SELECT SUM("quantity") FROM "lines"');
  await $("#close-query").click();
  await button("Save preview as").click();
  await page.getByLabel("Preview name").fill("By region");
  await button("Save preview").click();
  await expect($("#saved-previews p")).toHaveText("Preview saved");
  assert.deepEqual(previews[0].explore, executions[0].explore);
  await pick("Saved measure", "Restore inline fields");
  await expect($(".preview-output input")).toHaveValue("Average");
  await button("Save changes to selected preview").click();
  await expect($("#saved-previews p")).toHaveText("Preview saved");
  assert.deepEqual(writes.at(-1).explore, { ...model.explore, measure: null });
  assert.equal(writes.at(-1).expectedRevision, 1);
});

test("a rename saves once, retains unsaved groups and needs explicit reselection before clearing a working pin", async t => {
  const { page, $, pick, button, writes, validations, model } = await mounted(t, desktop, true);
  await $("#show-explore").click();
  await expect($("#save-model")).toBeDisabled();
  await button("Add lines.product to preview").click();
  await button("Edit selected measure").click();
  await page.getByLabel("Measure name", { exact: true }).fill("Pieces sold");
  await button("Apply to model").click();
  await expect($("#plan-status")).toContainText("Save model changes");
  await $("#save-model").click();
  await expect($("#plan-status")).toContainText("revision 3");
  await expect($("#draft-status")).toContainText("Explore unsaved");
  await expect($("#run")).toBeDisabled();
  await expect(button("Save preview as")).toBeDisabled();
  assert.equal(writes.length, 1);
  assert.equal(model.definition.measures[0].id, pin.id);
  await expect($(".preview-output")).toHaveCount(2);
  await expect($("#fields button")).toHaveCount(0);
  assert.match(await $("#fields").ariaSnapshot(), /region[\s\S]*product/);
  await page.setViewportSize(phone);
  await capture(page, "stale");
  await pick("Saved measure", "Pieces sold");
  await expect($("#run")).toBeEnabled();
  assert.deepEqual(validations.at(-1).explore.measure, { ...pin, modelRevision: 4 });
  await $("#save-model").click();
  await expect($("#save-model")).toBeDisabled();
  assert.equal(writes.at(-1).expectedRevision, 7);
  assert.deepEqual(writes.at(-1).explore.fields, [field(region), field(product)]);
  await pick("Saved measure", "Inline fields");
  await $("#save-model").click();
  await expect($("#save-model")).toBeDisabled();
  assert.equal(writes.at(-1).expectedRevision, 8);
  assert.equal(writes.at(-1).explore.measure, null);
  assert(!("measure" in validations.at(-1).explore));
  assert(validations.at(-1).definition);
});

test("hidden and removed pins cannot fall back to inline fields or run the previous plan", async t => {
  const { page, $, button, writes, validations } = await mounted(t, phone, true);
  await $("#show-explore").click();
  await button("Edit selected measure").click();
  await page.getByLabel("Visibility").selectOption("hidden");
  await button("Apply to model").click();
  await $("#save-model").click();
  await expect($("#plan-status")).toContainText("hidden");
  await expect($("#run")).toBeDisabled();
  await button("Edit selected measure").click();
  await button("Remove").click();
  await $(".ui-confirmation").getByText("Cancel").click();
  await expect(button("Remove")).toBeFocused();
  await button("Remove").click();
  await button("Remove measure").click();
  await $("#save-model").click();
  await expect($("#plan-status")).toContainText("unavailable");
  assert.deepEqual(writes.at(-1).definition.measures, []);
  assert.equal(validations.length, 1);
  await expect($("#explain")).toBeDisabled();
});

test("repair obsolete filters explicitly while keeping active inputs and accepting server defaults", async t => {
  const { page, $, model, button, previews, pick, validations } = await mounted(t, phone, true);
  const completed = { alternativeId: "done", values: {} };
  const obsolete = { alternativeId: "removed", values: {}, active: true };
  previews.push({ id: "saved", name: "Older", revision: 1, explore: {
    ...model.explore, measure: { ...pin, modelRevision: 2 }, selections: { completed, missing: obsolete, tag: obsolete },
  } });
  await $("#show-explore").click();
  await button("Refresh saved preview list").click();
  await expect($("#saved-previews p")).toContainText("List refreshed");
  await pick("Saved preview", "Older");
  await pick("Saved measure", measure.label);
  await expect($(".ui-confirmation")).toContainText("2 unavailable filter selections", { timeout: 1000 });
  await capture(page, "repair");
  await button("Cancel").click();
  await expect($("#run")).toBeDisabled();
  await pick("Saved measure", measure.label);
  await button("Use measure").click();
  await expect($("#run")).toBeEnabled();
  assert.deepEqual(validations.at(-1).explore.selections, { completed });
  await expect($('[data-scope-id="tag"] .mf-scope-status')).toContainText("not applied");
  await button("Save changes to selected preview").click();
  await expect($("#saved-previews p")).toHaveText("Preview saved");
  await expect(button("Save changes to selected preview")).toBeDisabled();
  await button("Save preview as").click();
  await page.getByLabel("Preview name").fill("Repaired");
  await button("Save preview").click();
  await expect($("#saved-previews p")).toHaveText("Preview saved");
  await expect(button("Save changes to selected preview")).toBeDisabled();
  assert.deepEqual(previews.at(-1).explore.selections.completed, { ...completed, active: false });
  await $("#save-model").click();
  await expect($("#save-model")).toBeDisabled();
  assert.equal(model.explore.selections.completed.active, false);
  await expect($("#workbench")).not.toHaveAttribute("inert", "");
  await expect(button("Save changes to selected preview")).toBeDisabled();
  await pick("Saved preview", "Working preview");
  await expect($(".ui-confirmation")).toHaveCount(0);
});

test("switching saved groupings verifies the plan pin, keeps filters and restores the working query", async t => {
  const { api, page, $, model, validations, previews, pick, button } = await mounted(t, desktop, true);
  const reportFilters = [{ id: "east", label: "East coast", mode: "rows",
    conditions: [{ ...region, operator: "eq", value: "East" }] }];
  const byProduct = { ...model.explore, root: "", fields: [field(product)], reportFilters };
  previews.push({ id: "group", revision: 8, name: "By product", explore: byProduct },
    { id: "old", revision: 2, name: "Old count", explore: { ...byProduct, measure: { id: pin.id, modelRevision: 2 } } });
  await $("#show-explore").click();
  await button("Refresh saved preview list").click();
  await expect($("#saved-previews p")).toContainText("List refreshed");
  const validate = api.validate;
  api.validate = body => {
    const response = validate(body);
    response.json.measure.id = "different";
    return response;
  };
  await pick("Saved preview", "By product");
  await expect($("#plan-status")).toContainText("does not match");
  await expect($("#run")).toBeDisabled();
  assert.deepEqual(validations.at(-1).explore, byProduct);
  api.validate = validate;
  const before = validations.length;
  await pick("Saved preview", "Old count");
  await expect($("#plan-status")).toContainText("revision 2");
  assert.equal(validations.length, before);
  await pick("Saved measure", "Units sold");
  await expect($(".measure-plan")).toContainText("East coast");
  await expect($(".preview-output")).toContainText("product");
  await pick("Saved preview", "Working preview");
  await button("Switch preview").click();
  await expect($(".preview-output")).toContainText("region");
  await expect($("#run")).toBeEnabled();
  assert.deepEqual(validations.at(-1).explore, model.explore);
  await $("#model-name").fill("Changed");
  await expect($("#run")).toBeDisabled();
  await expect($("#measure-preview input")).toBeDisabled();
  await $("#model-name").fill(model.name);
  await expect($("#run")).toBeEnabled();
  await expect($("#save-model")).toBeDisabled();
  await expect(page.getByRole("combobox", { name: "Saved measure" })).toBeEnabled();
});

for (const viewport of [desktop, phone]) test(`filtered ratio and nested percent of total at ${viewport.width}px`, async t => {
  const { page, $, button, pick, model, writes, validations, executions } = await mounted(t, viewport, "calculations");
  const name = page.getByLabel("Measure name", { exact: true });
  const numerator = page.getByLabel("Numerator", { exact: true });
  const denominator = page.getByLabel("Denominator", { exact: true });
  const apply = () => button("Apply to model").click();
  await $("#show-explore").click();
  await button("New calculation").click();
  await name.fill("Conversion");
  await numerator.selectOption("sold");
  await expect(numerator.locator("option[value=private]")).toHaveCount(0);
  await expect(denominator.locator("option[value=other]")).toHaveCount(0);
  await apply();
  await expect(denominator).toBeFocused();
  await denominator.selectOption("attempts");
  await page.getByLabel("Units", { exact: true }).fill("units per attempt");
  await expect($(".measure-body")).toContainText("Ratio of sums");
  await expect($(".measure-body")).toContainText("Group by · orders · region");
  assert(await $(".measure-body").evaluate(node => node.scrollWidth <= node.clientWidth));
  await capture(page, "ratio");
  await apply();
  await expect($("#run")).toBeDisabled();
  await expect($("#measure-preview input")).toBeDisabled();
  await $("#show-model").click();
  await button("New calculation").click();
  await name.fill("Relative conversion");
  await page.getByLabel("Calculation", { exact: true }).selectOption("percent_of_total");
  await numerator.selectOption({ label: "Conversion" });
  await expect(denominator).toBeDisabled();
  await expect($(".measure-body")).toContainText("all filtered rows");
  await capture(page, "share");
  await apply();
  await button("Edit calculation Conversion").click();
  await expect(numerator.locator("option")).toHaveText(["Units sold", "Attempts", "All orders"]);
  await numerator.selectOption("other");
  await apply();
  await expect($(".mf-dialog-error")).toContainText("same required filters");
  await button("Cancel").click();
  await button("Edit measure Units sold").click();
  await button("Remove").click();
  await expect($(".mf-dialog-error")).toContainText("Conversion");
  await page.getByLabel("Visibility").selectOption("hidden");
  await apply();
  await expect($(".mf-dialog-error")).toContainText("Conversion");
  await button("Cancel").click();
  await $("#save-model").click();
  await $("#show-explore").click();
  await expect($("#plan-status")).toContainText("revision 3");
  const [rate, share] = writes[0].definition.calculations;
  assert.deepEqual(rate, { id: rate.id, label: "Conversion", operation: "ratio", visibility: "visible",
    numeratorId: "sold", denominatorId: "attempts", denominatorGrain: "group", filterScope: "filtered",
    displayFormat: "percent", units: "units per attempt" });
  assert.deepEqual(share, { ...rate, id: share.id, label: "Relative conversion", operation: "percent_of_total",
    numeratorId: rate.id, denominatorId: rate.id, denominatorGrain: "total", units: "" });
  assert.deepEqual(writes[0].definition.measures[0], measure);
  await pick("Saved measure", "Conversion");
  await expect($(".ui-confirmation")).toContainText("1 incompatible output");
  await button("Cancel").click();
  await expect($(".stale-groups li")).toHaveText(["orders · region", "lines · product"]);
  await expect($("#run")).toBeDisabled();
  await pick("Saved measure", "Conversion");
  await button("Use measure").click();
  await expect($(".measure-plan")).toContainText("Ratio of sums · Units sold ÷ Attempts");
  await expect($(".measure-plan")).toContainText("Display · units per attempt · percent");
  await expect($(".measure-plan")).toContainText("Completed orders (required by measure), East coast");
  await expect($(".measure-plan")).toContainText("zero denominator returns NULL");
  await expect($("[data-scope-toggle]")).toHaveCount(0);
  await expect($("#run")).toBeEnabled();
  await $("#run").click();
  await expect($("#results td").last()).toHaveText(String(10 / 92));
  await expect($("#result-status")).toContainText("Conversion · units per attempt · revision 4");
  const grouped = { ...model.explore, fields: [field(region)] };
  assert.deepEqual(executions[0].explore, { ...grouped, measure: { id: rate.id, modelRevision: 4 } });
  await $("#close-query").click();
  await capture(page, "weighted");
  await pick("Saved measure", "Relative conversion");
  await expect($(".measure-plan")).toContainText("all filtered rows, before the preview limit");
  await expect($("#run")).toBeEnabled();
  await expect($(".preview-output")).toHaveText("orders · region");
  assert(await $("#explore-pane").evaluate(node => node.scrollWidth <= node.clientWidth));
  assert.deepEqual(validations.at(-1), { expectedRevision: 4,
    explore: { ...grouped, measure: { id: share.id, modelRevision: 4 } } });
  await capture(page, "total");
  await $("#save-model").click();
  await expect($("#save-model")).toBeDisabled();
  await $("#reload-model").click();
  await expect($("#run")).toBeEnabled();
  await expect($("#measure-preview input")).toHaveValue("Relative conversion");
});
