import assert from "node:assert/strict";
import { writeFile } from "node:fs/promises";
import { test } from "node:test";
import { desktop, editor, expect, phone, table } from "./model-editor-fixture.js";

async function capture(page, state) {
  if (!process.env.SCHEMII_SCREENSHOTS) return;
  const path = `${process.env.SCHEMII_SCREENSHOTS}/${state}-${page.viewportSize().width}`;
  const shot = suffix => page.screenshot({ path: `${path}-${suffix}.png`, animations: "disabled" });
  assert((await shot("a")).equals(await shot("b")), `Unstable capture of ${state}`);
  await writeFile(`${path}.aria.yml`, await page.locator("dialog[open]").ariaSnapshot());
}

const button = (page, name) => page.getByRole("button", { name, exact: true });
const combo = (page, name) => page.getByRole("combobox", { name, exact: true });
async function choose(control, value) {
  await control.fill(value);
  await control.press("Enter");
}

for (const viewport of [desktop, phone]) {
  test(`Back retains empty and partial selections and creates from the latest inspection at ${viewport.width}px`, async t => {
    const tables = [table("orders", ["id", "customer", "amount", "status"]), table("customers", ["id", "name", "region"]),
      table("products", ["id", "name", "price", "sku"]), table("items", ["id", "order", "product", "quantity"])];
    const { page, api, $, chooseSource, inspect } = await editor(t, { tables });
    await page.setViewportSize(viewport);
    await page.goto("https://model.invalid/schemoo");
    await chooseSource();
    await inspect();
    const total = $(".source-selection strong");
    const back = button(page, "Back"), review = button(page, "Choose tables and fields");
    const create = button(page, "Create model"), orders = button(page, "Choose fields in orders");
    await expect(total).toHaveText("4 tables · 15 fields · 0 connections");
    await button(page, "Clear all").click();
    await back.click();
    await expect(review).toBeFocused();
    await review.press("Enter");
    await expect(total).toHaveText("0 tables · 0 fields · 0 connections");
    await expect(create).toBeDisabled();
    await capture(page, "empty");
    await orders.click();
    const amount = page.getByRole("checkbox", { name: "amount", exact: true });
    await amount.check();
    await back.click();
    await expect(orders).toBeFocused();
    await back.click();
    await $("#model-library").getByLabel("Model name", { exact: true }).fill("Order amounts");
    api.catalog.positions = [{ name: "orders", x: 34, y: 87 }];
    await review.click();
    await expect(total).toHaveText("1 table · 1 field · 0 connections");
    await expect(page.getByLabel("All fields in orders")).toHaveJSProperty("indeterminate", true);
    await expect(create).toBeInViewport({ ratio: 1 });
    await capture(page, "subset");
    await orders.click();
    await expect(amount).toBeChecked();
    await expect($(".source-choice input:checked")).toHaveCount(1);
    const posted = page.waitForRequest("**/schemoo/models");
    await create.click();
    const body = (await posted).postDataJSON();
    await expect($("#model-library")).toBeHidden();
    assert.equal(body.name, "Order amounts");
    assert.equal(body.sourceToken, api.catalog.sourceToken);
    assert.equal(body.catalogFingerprint, api.catalog.fingerprint);
    assert.deepEqual(body.layout.positions, [{ id: "orders", x: 34, y: 87 }]);
    assert.deepEqual(body.definition.nodes.map(node => node.table), ["orders"]);
    assert.deepEqual(body.definition.exposedFields, [{ table: "orders", column: "amount", aggregate: "none" }]);
    assert.deepEqual(body.explore.fields, body.definition.exposedFields);
  });

  test(`a changed catalog, token, schema or connection requires a new selection at ${viewport.width}px`, async t => {
    const { page, api, $, inspect } = await editor(t);
    const connections = ["east", "west"].map(id => ({
      ...api.connection, mode: "server", namespace: null, database: "sales",
      profile: { ...api.connection.profile, id, name: id, backend: "postgresql" },
      actions: ["model_read", "inspect_readable", "list_namespaces"],
    }));
    await page.route("**/connections/discovery?product=schemoo", route => route.fulfill({ json: { connections } }));
    await page.route("**/connections/*/namespaces?product=schemoo", route => route.fulfill({ json: {
      connectionId: api.catalog.connectionId, connectionRevision: 2, namespaces: [{ name: "main" }, { name: "archive" }],
    } }));
    await page.setViewportSize(viewport);
    await page.goto("https://model.invalid/schemoo");
    const connection = combo(page, "Source connection"), schema = combo(page, "Source schema");
    Object.assign(api.catalog, { connectionId: "east", database: "sales" });
    await choose(connection, "east");
    await choose(schema, "main");
    await inspect();
    await button(page, "Choose fields in notes").click();
    await page.getByLabel("title", { exact: true }).uncheck();
    await button(page, "Back").click();
    const back = button(page, "Back"), review = button(page, "Choose tables and fields");
    const create = button(page, "Create model");
    async function requireSelection() {
      await review.click();
      await expect($("#library-content [role=alert]")).toContainText("source or schema changed");
      await expect($(".source-selection strong")).toHaveText("0 tables · 0 fields · 0 connections");
      await expect(create).toBeDisabled();
      await expect($(".source-choice input:checked")).toHaveCount(0);
    }
    await back.click();
    api.catalog.fingerprint = "changed";
    api.catalog.tables.push(table("new_data", ["id"]));
    await requireSelection();
    await capture(page, "catalog-change");
    const notes = page.getByLabel("All fields in notes");
    await notes.check();
    // The inspected projection can also change while the picker is open.
    await page.route("**/schemoo/models", route => route.fulfill({ status: 409, json: {
      error: { code: "model_source_changed", message: "Inspect the source again." },
    } }), { times: 1 });
    await create.click();
    await expect($("#library-content [role=alert]")).toHaveText("Inspect the source again.");
    api.catalog.sourceToken = "different-projection";
    await requireSelection();
    await notes.check();
    await back.click();
    api.catalog.namespace = "archive";
    await choose(schema, "archive");
    await requireSelection();
    await notes.check();
    await back.click();
    api.catalog.connectionId = "west";
    await choose(connection, "west");
    await choose(schema, "archive");
    await requireSelection();
    assert.equal(api.models.length, 0);
    await notes.check();
    await create.click();
    await expect($("#model-library")).toBeHidden();
    assert.equal(api.models[0].connectionId, "west");
    assert.equal(api.models[0].namespace, "archive");
    assert.equal(api.models[0].catalogFingerprint, "changed");
    assert.deepEqual(api.models[0].definition.nodes.map(node => node.table), ["notes"]);
  });

  test(`new and existing filter inputs have distinct names and retain their bindings at ${viewport.width}px`, async t => {
    const { page, $, chooseSource, create } = await editor(t);
    await page.setViewportSize(viewport);
    await page.goto("https://model.invalid/schemoo");
    await chooseSource();
    await create();
    await $("#show-filters").click();
    await button(page, "Add model filter scope").click();
    await page.getByRole("button", { name: /^Report parameter/ }).click();
    const dialog = $(".mf-dialog");
    const name = dialog.getByRole("textbox", { name: "Model filter name", exact: true });
    const input = n => dialog.getByRole("textbox", { name: `Input name ${n}`, exact: true });
    await expect(name).toBeFocused();
    await name.fill("Note details");
    await capture(page, "filter-name");
    await button(page, "Add parameter input to Model filter").click();
    const validationKeys = () => Promise.all([name, input(1), input(2)].map(field => field.getAttribute("data-validation-key")));
    const keys = await validationKeys();
    assert(keys.every(Boolean));
    assert.equal(new Set(keys).size, 3);
    for (const n of [1, 2]) {
      await expect(input(n)).toHaveValue("Parameter");
      await expect(combo(page, `Type for input ${n}`)).toHaveValue("Text");
      await expect(dialog.getByRole("textbox", { name: `Default for input ${n}` })).toHaveValue("");
      await expect(button(page, `Bind source to input ${n}`)).toBeVisible();
    }
    const generatedId = /[a-f\d]{8}-(?:[a-f\d]{4}-){3}[a-f\d]{12}/i;
    assert.doesNotMatch(await dialog.ariaSnapshot(), generatedId);
    await input(1).fill("Note ID");
    await input(2).fill("Title");
    await capture(page, "new-input");
    await choose(combo(page, "Model filter condition 1 field"), "notes · id");
    await button(page, "Bind source to input 2").press("Enter");
    const second = combo(page, "Model filter condition 2 field");
    await expect(second).toBeFocused();
    await choose(second, "notes · title");
    await page.getByRole("checkbox", { name: "Use searchable domain values for input 2" }).click();
    await expect(combo(page, "Domain value column for input 2")).toHaveValue("notes · title");
    await expect(combo(page, "Display label for input 2")).toHaveValue("Show the value");
    await expect(combo(page, "Default for input 2")).toBeVisible();
    await button(page, "Apply to model").click();
    await button(page, "Edit filter Note details").click();
    await expect(input(1)).toHaveValue("Note ID");
    await expect(input(2)).toHaveValue("Title");
    await expect(combo(page, "Model filter condition 2 value source")).toHaveValue("Title");
    assert.deepEqual(await validationKeys(), keys);
    assert.doesNotMatch(await dialog.ariaSnapshot(), generatedId);
    await input(2).fill("");
    await button(page, "Apply to model").click();
    await expect(input(2)).toBeFocused();
    await expect(input(2)).toHaveAccessibleDescription("Give this report input a name.");
    await input(2).fill("Note title");
    await capture(page, "existing-input");
    await button(page, "Apply to model").click();
    await expect($(".mf-filter-card")).toContainText("notes.title equals [Note title]");
  });
}
