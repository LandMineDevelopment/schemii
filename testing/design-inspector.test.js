// Offline component regression. Use the Chromium build installed with Playwright.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";
import { chromium, expect as check } from "@playwright/test";

const expect = check.configure({ timeout: 1800 });
const index = readFileSync("src/schemii/schemii/web/index.html", "utf8");

async function component(t, viewport) {
  const browser = await chromium.launch();
  t.after(() => browser.close());
  const page = await browser.newPage({ viewport });
  page.setDefaultTimeout(2500);
  const errors = [];
  page.on("pageerror", error => errors.push(error));
  await page.route("**/*", route => {
    const { pathname } = new URL(route.request().url());
    if (pathname === "/") return route.fulfill({
      contentType: "text/html",
      body: viewport ? index.replace(/<script type="module".*?<\/script>/g, "")
        : '<script type="importmap">{"imports":{"#common/":"/assets/common/"}}</script>',
    });
    const asset = pathname.match(/^\/assets\/(common\/)?([\w-]+\.(?:js|css|svg))$/);
    if (!asset) return route.abort();
    const product = asset[1] ? "common" : "schemii";
    return route.fulfill({ path: `src/schemii/${product}/web/assets/${asset[2]}` });
  });
  await page.goto("https://component.invalid/");
  return { page, errors };
}

test("draft corrections update field labels and clear only local table and relationship errors", async t => {
  const { page, errors } = await component(t);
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
  }, index);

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

async function mountInspector() {
  const { createTableEditor } = await import("/assets/table-editor.js");
  const { workspaceElements } = await import("/assets/workspace-elements.js");
  const { CatalogCanvas } = await import("/assets/canvas.js");
  const { hydrateIconControls } = await import("/assets/common/ui.js");
  const { api } = await import("/assets/api.js");
  const elements = workspaceElements();
  hydrateIconControls();
  const source = { id: "s", name: "invoice_lines", keys: [], checks: [], indexes: [], columns: [
    { id: "a", name: "amount", dataType: "integer", nullable: false },
    { id: "b", name: "quantity", dataType: "integer", nullable: true },
    { id: "c", name: "invoice_id", dataType: "uuid", nullable: false },
    { id: "d", name: "label", dataType: "text", nullable: true },
  ] };
  const design = { revision: 7, fingerprint: "edited", content: { tables: [source], relationships: [] } };
  const activeWorkspace = { id: "w", connectionId: "billing" };
  const canvas = new CatalogCanvas({
    canvas: elements.canvas, stage: elements.canvasStage, layer: elements.tablesLayer, lines: elements.relationshipLines,
    zoomOutput: elements.zoomOutput, onRelationshipVisibilityChanged() {},
  });
  canvas.setCatalog({ tables: [{ ...source, designId: source.id }], relationships: [] }, [], source.id);
  elements.inspector.hidden = false;
  elements.runtimeDot.classList.remove("loading");
  elements.workspaceTitle.textContent = "Billing";
  elements.runtimeStatus.textContent = "PostgreSQL";
  elements.inspectorEmpty.hidden = true;
  elements.inspectorTitle.textContent = source.name;
  elements.inspectorEyebrow.textContent = "Edit designed table";
  const context = { design, activeWorkspace, editable: true, designSubmitting: false, catalogLoading: false, layoutConflict: false };
  const table = createTableEditor({
    elements, getContext: () => context, analyzeColumnType: api.analyzeColumnType,
    onDraftChange() {}, setSubmitting() {}, onSettled() {},
    saveTable: async draft => { window.savedDraft = draft; },
    changeTransitions: { async prepare() {}, reflow() {} },
    requestDesignObjectDeletion: (_, { onConfirmed }) => onConfirmed(),
  });
  table.render({ designId: source.id });
  window.replaceRevision = () => {
    context.design = { ...design, revision: 8 };
    table.render({ designId: source.id });
  };
  window.switchWorkspace = () => {
    table.render(null);
    context.activeWorkspace = { id: "other", connectionId: "warehouse" };
    context.design = { ...design, content: { tables: [{ ...source, columns: source.columns.slice(0, 1) }] } };
    table.render({ designId: source.id });
  };
}

for (const viewport of [{ width: 390, height: 844 }, { width: 1440, height: 900 }]) {
  test(`connected inspector stops and resumes checks by keyboard at ${viewport.width}px`, async t => {
    const { page, errors } = await component(t, viewport);
    const checks = [];
    let history = 0, delayed, lookup;
    await page.route("**/design/history", route => {
      history++;
      if (history === 2) { lookup = route; return; }
      const fingerprint = route.request().url().includes("/other/") ? "edited" : "live";
      return route.fulfill({ json: { designRevision: 7, baseline: { kind: "postgresql", fingerprint } } });
    });
    await page.route("**/design/column-type-analysis", route => {
      checks.push(route.request().postDataJSON());
      if (checks.length === 1) return route.fulfill({
        json: { requiresConversion: true, sourceType: "text", reason: "Existing values need an explicit cast" },
      });
      if (checks.length === 2 || checks.length === 7) { delayed = route; return; }
      if (checks.length === 3) return route.fulfill({ status: 403, json: { error: { code: "permission_denied" } } });
      return route.fulfill({ json: { requiresConversion: false, sourceType: "integer" } });
    });
    const capture = async state => {
      const panel = page.locator(".design-type-progress");
      await expect(panel).toBeInViewport({ ratio: 0.99 });
      assert.ok(await panel.evaluate(element => element.scrollWidth <= element.clientWidth));
      if (process.env.SCHEMII_SCREENSHOTS) await page.screenshot({
        path: `${process.env.SCHEMII_SCREENSHOTS}/inspector-${state}-${viewport.width}.png`,
      });
    };
    await page.evaluate(mountInspector);
    const form = page.locator("#inspector-table-form");
    const message = form.getByRole("status");
    const stop = form.getByRole("button", { name: "Stop conversion checks" });
    const retry = form.getByRole("button", { name: "Retry conversion checks" });
    const save = form.getByRole("button", { name: "Save changes" });
    const warning = form.locator(".design-column-row .design-type-warning:visible");
    await expect.poll(() => checks.length).toBe(2);
    await expect(message).toHaveText("Checking conversions · 3 left");
    await expect(warning).toContainText("explicit cast");
    await expect(save).toBeDisabled();
    await form.getByRole("button", { name: "Add column" }).focus();
    await page.keyboard.press("Tab");
    await expect(stop).toBeFocused();
    await capture("running");
    await page.keyboard.press("Enter");
    await expect(retry).toBeFocused();
    await expect(message).toContainText("stopped");
    if (viewport.width === 390) await warning.evaluate(node => node.scrollIntoView({ block: "center" }));
    await capture("stopped");
    await delayed.fulfill({ json: { requiresConversion: true, reason: "Superseded" } });
    const type = form.getByRole("combobox", { name: "PostgreSQL type for quantity" });
    await type.fill("bigint");
    await type.press("Tab");
    await expect(save).toBeEnabled();
    await save.press("Enter");
    assert.equal(await page.evaluate(() => window.savedDraft.columns[1].dataType), "bigint");
    await expect(warning).toHaveCount(1);
    assert.equal(checks.length, 2);
    await retry.press("Enter");
    await expect(stop).toBeFocused();
    await expect(message).toContainText("HTTP 403 · permission_denied");
    await expect(message).toContainText("administrator");
    await expect(retry).toBeFocused();
    await expect(save).toBeEnabled();
    await capture("denied");
    await page.keyboard.press("Space");
    await expect(stop).toBeFocused();
    await expect(form.getByLabel("Table name")).toBeFocused();
    await expect(message).toBeEmpty();
    await expect(warning).toContainText("explicit cast");
    await expect(type).toHaveValue("bigint");
    assert.equal(history, 1);
    assert.deepEqual(checks.map(check => check.columnId), ["a", "b", "b", "b", "c", "d"]);
    assert.equal(checks[2].targetType, "bigint");

    await page.evaluate(() => window.replaceRevision());
    await expect(type).toHaveValue("bigint");
    await expect.poll(() => history).toBe(2);
    await expect(message).toContainText("baseline");
    await stop.press("Enter");
    await expect(message).toContainText("Baseline lookup stopped");
    await page.evaluate(() => window.switchWorkspace());
    await lookup.fulfill({ status: 403, json: { error: { code: "stale_draft" } } });
    await expect(message).toBeEmpty();
    await expect(save).toBeDisabled();
    await expect(warning).toHaveCount(0);
    assert.equal(history, 3);
    assert.equal(checks.length, 6);

    // Remove the last saved column while an unsaved one stays in the draft.
    await form.getByRole("button", { name: "Add column" }).press("Enter");
    const amount = form.getByRole("combobox", { name: "PostgreSQL type for amount" });
    await amount.fill("uuid");
    await amount.press("Tab");
    await expect.poll(() => checks.length).toBe(7);
    await expect(message).toContainText("1 left");
    await form.getByRole("button", { name: "Remove amount" }).press("Enter");
    await delayed.fulfill({ status: 403, json: { error: { code: "stale_column" } } });
    await expect(message).toBeEmpty();
    await expect(stop).toHaveCount(0);
    await expect(retry).toHaveCount(0);
    await expect(form.locator(".design-column-row")).toHaveCount(1);
    assert.equal(checks.length, 7);
    assert.deepEqual(errors, []);
  });
}
