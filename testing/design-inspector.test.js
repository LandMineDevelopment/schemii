// Offline component regression. Use the Chromium build installed with Playwright.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";
import { chromium } from "@playwright/test";

test("draft corrections update field labels and clear only local table and relationship errors", async t => {
  const browser = await chromium.launch();
  t.after(() => browser.close());
  const page = await browser.newPage();
  page.setDefaultTimeout(2500);
  const errors = [];
  page.on("pageerror", error => errors.push(error));
  await page.route("**/*", route => {
    const { pathname } = new URL(route.request().url());
    if (pathname === "/") return route.fulfill({
      contentType: "text/html",
      body: '<script type="importmap">{"imports":{"#common/":"/assets/common/"}}</script>',
    });
    const asset = pathname.match(/^\/assets\/(common\/)?([\w-]+\.js)$/);
    if (!asset) return route.abort();
    const product = asset[1] ? "common" : "schemii";
    return route.fulfill({ path: `src/schemii/${product}/web/assets/${asset[2]}`, contentType: "text/javascript" });
  });
  await page.goto("https://component.invalid/");
  await page.evaluate(async html => {
    const { createTableEditor } = await import("/assets/table-editor.js");
    const { createDesignAuthoring } = await import("/assets/design-authoring.js");
    const markup = new DOMParser().parseFromString(html, "text/html");
    const elements = Object.fromEntries([...markup.querySelectorAll("[id]")].map(node => [
      node.id.replace(/-(\w)/g, (_, letter) => letter.toUpperCase()), node,
    ]));
    document.body.append(elements.inspectorTableForm, elements.designTableForm, elements.designRelationshipDialog);
    const source = { id: "s", name: "items", keys: [], columns: [
      { id: "a", name: "invoice_id", dataType: "integer" }, { id: "b", name: "label", dataType: "text" },
    ] };
    const target = { id: "t", name: "invoices", columns: [
      { id: "x", name: "id", dataType: "integer" }, { id: "y", name: "label", dataType: "text" },
    ], keys: [
      { id: "pk", name: "invoices_pkey", kind: "primary", columnIds: ["x"] },
      { id: "pair", name: "invoices_pair_key", kind: "unique", columnIds: ["x", "y"] },
    ] };
    const relationship = { id: "r", name: "invoice_from_lines", sourceTableId: "s", sourceColumnIds: ["a"],
      targetTableId: "t", targetColumnIds: ["x"] };
    const design = { content: { tables: [source, target], relationships: [relationship] } };
    const table = createTableEditor({
      elements, onDraftChange() {},
      getContext: () => ({ design, editable: true, designSubmitting: false, catalogLoading: false, layoutConflict: false }),
    });
    table.render({ designId: "s" });
    const authoring = createDesignAuthoring({
      state: { design }, elements, isDesignWorkspace: () => true, openDialog() {},
    });
    authoring.editDesignRelationship({ designId: "r" });
  }, readFileSync("src/schemii/schemii/web/index.html", "utf8"));

  const names = page.locator("#inspector-design-columns [data-design-column-name]");
  await names.last().fill("invoice_id");
  assert.deepEqual(errors, []);
  assert.equal(await page.locator("#save-inspector-table-button").isEnabled(), true);
  await page.locator("#save-inspector-table-button").click();
  assert.match(await page.locator("#inspector-table-status").textContent(), /Check the table draft.*unique/);
  await names.last().fill("quantity");
  assert.equal(await page.getByLabel("Value behavior for quantity", { exact: true }).count(), 1);
  assert.equal(await page.locator("#inspector-table-status .error-panel").count(), 0);

  await page.locator("#design-relationship-dialog").evaluate(dialog => dialog.showModal());
  const key = page.locator("#design-relationship-key");
  await key.selectOption("pair");
  await page.getByLabel("Source column for label").selectOption("a");
  await page.locator("#save-design-relationship-button").click();
  const status = page.locator("#design-relationship-status");
  assert.match(await status.textContent(), /Check the relationship draft.*only once/);
  await key.selectOption("pk");
  assert.equal(await status.textContent(), "");
  await status.evaluate(node => { node.textContent = "Server conflict"; });
  await page.locator("#design-relationship-name").fill("changed");
  assert.equal(await status.textContent(), "Server conflict");
  assert.deepEqual(errors, []);
});
