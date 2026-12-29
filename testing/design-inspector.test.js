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

// Refs #573. Exercise the real inspector, impact tree, canvas, dialogs and
// revision command. Only the saved workspace and HTTP responses are fixtures.
async function mountImpact(design) {
  const { workspaceElements } = await import("/assets/workspace-elements.js");
  const { bindWorkspaceFeedback } = await import("/assets/workspace-feedback.js");
  const { createDesignImpactController } = await import("/assets/workspace-impact.js");
  const { createDesignAuthoring } = await import("/assets/design-authoring.js");
  const { createDesignCommands } = await import("/assets/design-commands.js");
  const { renderInspector } = await import("/assets/catalog-inspector.js");
  const { designToCatalog } = await import("/assets/design-projection.js");
  const { CatalogCanvas } = await import("/assets/canvas.js");
  const { hydrateIconControls } = await import("/assets/common/ui.js");
  const { api } = await import("/assets/api.js");
  const elements = workspaceElements();
  hydrateIconControls();
  elements.inspector.hidden = false;
  elements.runtimeDot.classList.remove("loading");
  elements.workspaceTitle.textContent = "Billing";
  elements.runtimeStatus.textContent = "Design";
  elements.inspectorEyebrow.textContent = "Edit designed table";
  const state = { activeWorkspace: { id: "billing", name: "Billing" } };
  const canvas = new CatalogCanvas({
    canvas: elements.canvas, stage: elements.canvasStage, layer: elements.tablesLayer, lines: elements.relationshipLines,
    zoomOutput: elements.zoomOutput, onRelationshipVisibilityChanged() {}, onSelect: select,
    onIndexColumnSelect: (table, column) => authoring.handleIndexColumnSelection(table, column),
  });
  const feedback = bindWorkspaceFeedback({ signal: new AbortController().signal, requestCloseDialog: () => false });
  const shared = { api, state, elements, canvas, ...feedback, updateDesignControls() {}, updateHeader() {} };
  const commands = createDesignCommands({
    ...shared, workspaceLayout: { flush: () => true, restore: () => [] },
    beginWorkspaceMutation: () => ({ isCurrent: () => true, finish() {} }),
    changes: { prepare: () => ({ finish() {}, restore() {} }) }, commitWorkspaceState: install,
  });
  const impact = createDesignImpactController({
    ...shared, ...commands, tableEditor: { syncDeletedObject() {} },
    setLayer() { window.layerChanges++; }, editConstraint: node => authoring.editConstraint(node),
  });
  const authoring = createDesignAuthoring({
    ...shared, ...commands, isDesignWorkspace: () => true, requestDesignObjectDeletion: impact.requestDesignObjectDeletion,
    selectedDesignTable: () => state.design.content.tables.find(table => table.id === state.selectedTableId),
  });
  function select(table) {
    state.selectedTableId = table.designId;
    renderInspector({
      table, catalog: state.catalog, inspector: elements.inspector, empty: elements.inspectorEmpty,
      content: elements.inspectorContent, title: elements.inspectorTitle, showTableDetails: false,
      onDeleteKey: authoring.confirmDeleteDesignKey, onEditRelationship: authoring.editDesignRelationship,
      onEditIndex: authoring.editDesignIndex,
    });
  }
  function install(patch) {
    Object.assign(state, patch);
    state.catalog = designToCatalog(state.activeWorkspace, state.design);
    canvas.setCatalog(state.catalog, [], state.selectedTableId);
    select(canvas.selectedTable());
  }
  elements.deleteTableButton.disabled = false;
  elements.deleteTableButton.onclick = () => impact.requestDesignObjectDeletion(state.selectedTableId);
  window.layerChanges = 0;
  install({ design, selectedTableId: "accounts" });
}

for (const viewport of [{ width: 390, height: 844 }, { width: 1440, height: 900 }]) {
  test(`dependency impact and direct edits preserve ordered definitions at ${viewport.width}px`, async t => {
    const { page, errors } = await component(t, viewport);
    const column = (id, name, dataType = "integer") => ({ id, name, dataType, nullable: false });
    const key = { id: "pk", kind: "primary", name: "accounts_pkey", columnIds: ["region", "account"] };
    const target = { id: "accounts", name: "accounts", checks: [], indexes: [],
      columns: [column("account", "id"), column("region", "region_id")],
      keys: [key, { ...key, id: "reverse", kind: "unique", name: "reverse_key", columnIds: ["account", "region"] }] };
    const relationship = { id: "fk", name: "billing_account_fk", sourceTableId: "orders", targetTableId: "accounts",
      sourceColumnIds: ["area", "customer"], targetColumnIds: key.columnIds,
      onUpdate: "CASCADE", onDelete: "RESTRICT", deferrable: true, initiallyDeferred: true };
    const plain = { id: "plain", name: "orders_by_account", method: "btree", unique: false,
      columnIds: ["area", "customer"], includeColumnIds: [], expression: null, expressionSourceColumnIds: [],
      predicate: null, predicateColumnIds: [] };
    const mixed = { ...plain, id: "mixed", name: "active_customer_search", unique: true,
      includeColumnIds: ["label", "backup"], expression: "  lower(label)  ", expressionSourceColumnIds: ["label"],
      predicate: "region_id > 0 AND\r\naccount_id > 0", predicateColumnIds: ["area", "customer"] };
    const expression = { ...plain, id: "expr", name: "order_labels", columnIds: [], method: "custom_search",
      expression: "upper(label)", expressionSourceColumnIds: ["label"] };
    const source = { id: "orders", name: "invoices", checks: [], keys: [], indexes: [plain, mixed, expression],
      columns: [column("customer", "account_id"), column("area", "region_id"),
        column("backup", "backup_id"), column("label", "label", "text")] };
    // A new table now has the previous name of the FK owner.
    const other = { ...source, id: "new", name: "purchases", indexes: [], columns: [column("new_id", "id")] };
    let design = { revision: 2, content: { tables: [target, source, other], relationships: [relationship], views: [], functions: [] } };
    const dependent = (item, kind) => ({ kind, objectId: item.id, tableId: source.id, name: item.name,
      tableName: other.name, context: kind === "relationship" ? "purchases → accounts" : other.name, children: [] });
    const fk = { ...dependent(relationship, "relationship"), name: "previous_fk" };
    let links = [fk];
    const writes = [];
    await page.route("**/design/deletion-impact/*", route => {
      const root = route.request().url().split("/").at(-1);
      if (root === plain.id) return route.fulfill({ json: { designRevision: design.revision, blocked: false,
        target: { ...dependent(plain, "index"), consequence: "Removes the access path." }, dependents: [] } });
      const item = root === key.id ? key : source;
      return route.fulfill({ json: { designRevision: design.revision, blocked: true,
        target: { objectId: root, name: item.name }, dependents: links } });
    });
    await page.route("**/billing/design", route => {
      const body = route.request().postDataJSON();
      writes.push(body);
      design = { revision: design.revision + 1, content: body.content };
      return route.fulfill({ json: design });
    });
    await page.route("**/design/snapshot", route => route.fulfill({ json: { design } }));
    await page.evaluate(mountImpact, design);
    const button = name => page.getByRole("button", { name, exact: true });
    const impact = page.locator("#dependency-impact-dialog:modal");
    const row = id => impact.locator(`[data-impact-object-id="${id}"] > .dependency-impact-row .dependency-impact-select`);
    const editor = page.locator("#design-relationship-dialog");
    const index = page.locator("#design-index-dialog");
    const owner = page.locator('.table-card[data-table-id="orders"]');
    const capture = async name => {
      const dialog = page.locator("dialog:modal");
      assert.ok(await dialog.evaluate(node => [node, node.querySelector('[class$="-body"]')].every(
        item => item.scrollWidth <= item.clientWidth)));
      if (process.env.SCHEMII_SCREENSHOTS) await page.screenshot({
        path: `${process.env.SCHEMII_SCREENSHOTS}/impact-${name}-${viewport.width}.png`,
      });
    };
    const mappings = editor.locator("[data-relationship-source-column]");
    const pairs = async () => mappings.evaluateAll(nodes => nodes.map(node => [node.value, node.parentElement.querySelector("code").textContent]));
    const original = [["area", "region_id · integer"], ["customer", "id · integer"]];
    const openForeignKey = async () => {
      await button("Delete accounts_pkey").press("Enter");
      await expect(button("Close dependency impact")).toBeFocused();
      await page.keyboard.press("Tab");
      await expect(row("fk")).toBeFocused();
      await page.keyboard.press("Enter");
    };
    for (const stale of [{ ...fk, objectId: "gone", name: relationship.name }, { ...fk, tableId: "new" }]) {
      links = [stale];
      await button("Delete accounts_pkey").press("Enter");
      await row(stale.objectId).press("Enter");
      await expect(impact.getByRole("alert")).toContainText("check dependencies again");
      await expect(row(stale.objectId)).toBeFocused();
      await expect(page.locator(".table-card.selected")).toHaveAttribute("data-table-id", target.id);
      assert.equal(await page.evaluate(() => window.layerChanges), 0);
      await capture(`stale-${stale.objectId}`);
      await page.keyboard.press("Escape");
      await expect(button("Delete accounts_pkey")).toBeFocused();
    }
    links = [fk];
    await openForeignKey();
    await expect(owner).toHaveAttribute("aria-pressed", "true");
    await expect(editor.getByLabel("Constraint name")).toBeFocused();
    await expect(editor.getByLabel("Constraint name")).toHaveValue(relationship.name);
    await expect(editor.getByLabel("Source table")).toHaveValue(source.id);
    assert.deepEqual(await pairs(), original);
    await capture("relationship");
    await mappings.first().selectOption("backup");
    await editor.getByRole("combobox", { name: "Target key" }).selectOption("reverse");
    assert.deepEqual(await pairs(), [original[1], ["backup", "region_id · integer"]]);
    await editor.getByRole("combobox", { name: "Target key" }).selectOption("pk");
    assert.equal(await mappings.first().inputValue(), "backup");
    await editor.getByLabel("Constraint name").fill("unsaved");
    await editor.getByRole("button", { name: "Cancel" }).press("Enter");
    await expect(owner).toBeFocused();
    assert.equal(writes.length, 0);
    await page.locator('.table-card[data-table-id="accounts"]').press("Enter");
    await openForeignKey();
    assert.deepEqual(await pairs(), original);
    await mappings.first().selectOption("customer");
    await button("Save relationship").press("Enter");
    await expect(editor.getByRole("alert")).toContainText("only once");
    await mappings.first().selectOption("backup");
    await expect(editor.getByRole("alert")).toHaveCount(0);
    await button("Save relationship").press("Enter");
    await expect(editor).toBeHidden();
    assert.deepEqual(writes[0].content.relationships, [{ ...relationship, sourceColumnIds: ["backup", "customer"] }]);
    await button("Edit billing_account_fk").press("Enter");
    assert.deepEqual(await pairs(), [["backup", "region_id · integer"], original[1]]);
    await page.keyboard.press("Escape");

    const ordered = index.locator(".design-key-column strong");
    const current = dependent(plain, "index");
    links = [{ ...current, objectId: "old" }, { ...current, tableId: "new" }];
    await button("Delete designed table").press("Enter");
    for (const stale of links) {
      await row(stale.objectId).press("Enter");
      await expect(impact.getByRole("alert")).toContainText("removed or moved");
      await expect(owner).toHaveAttribute("aria-pressed", "true");
      await expect(index).toBeHidden();
    }
    assert.equal(await page.evaluate(() => window.layerChanges), 2);
    await page.keyboard.press("Escape");
    links = source.indexes.map(item => dependent(item, "index"));
    await button("Delete designed table").press("Enter");
    const remove = button("Delete index orders_by_account");
    await remove.press("Enter");
    await expect(page.locator("#confirm-message")).toContainText("Removes the access path");
    await page.keyboard.press("Escape");
    await expect(remove).toBeFocused();
    await page.keyboard.press("Escape");
    assert.equal(writes.length, 1);
    const openIndex = async item => {
      await button("Delete designed table").press("Enter");
      await expect(button("Close dependency impact")).toBeFocused();
      await row(item.id).press("Enter");
      await expect(index.getByLabel("Index name")).toBeFocused();
      await expect(index.locator(".design-index-body")).toHaveJSProperty("scrollTop", 0);
      await expect(index.getByLabel("Access method")).toHaveValue(item.method);
      await expect(ordered).toHaveText(item.columnIds.length ? ["region_id", "account_id"] : []);
      await expect(index.getByLabel(/Index expression/)).toHaveValue(item.expression || "");
      await expect(index.getByLabel(/Partial predicate/)).toHaveValue((item.predicate || "").replace("\r", ""));
      await expect(index.locator(".design-index-included .design-dependency-chip")).toHaveText(item === mixed ? ["label", "backup_id"] : []);
    };
    for (const item of source.indexes) {
      await openIndex(item);
      await capture(item.id);
      if (item === mixed) {
        const predicate = index.getByLabel(/Partial predicate/);
        await index.getByLabel(/Index expression/).press("Tab");
        await expect(predicate).toBeFocused();
        await expect(predicate).toBeInViewport();
        await capture("predicate");
      }
      await button("Save index").press("Enter");
      await expect(index).toBeHidden();
      await expect(owner).toBeFocused();
      assert.deepEqual(writes.at(-1).content.tables[1], source);
      await openIndex(item);
      await page.keyboard.press("Escape");
    }
    await button("Edit orders_by_account").press("Enter");
    await button("Configure index (2)").press("Enter");
    await button("Save index").press("Enter");
    await expect(index).toBeHidden();
    assert.deepEqual(writes.at(-1).content.tables[1], source);
    await button("Edit active_customer_search").press("Enter");
    await expect(button("Configure index (2)")).toBeFocused();
    await page.keyboard.press("Enter");
    const handle = index.getByRole("button", { name: /Reorder region_id/ });
    await handle.press("ArrowDown");
    await expect(handle).toBeFocused();
    await expect(ordered).toHaveText(["account_id", "region_id"]);
    await index.getByLabel(/Index expression/).fill("lower(label) || backup_id");
    await button("Save index").press("Enter");
    await expect(index).toBeHidden();
    assert.deepEqual(writes.at(-1).content.tables[1].indexes[1], {
      ...mixed, columnIds: ["customer", "area"], expression: "lower(label) || backup_id", expressionSourceColumnIds: ["backup", "label"],
    });
    await button("Edit active_customer_search").press("Enter");
    for (const name of ["region_id", "account_id"]) await button(`Remove invoices.${name} from the index`).press("Enter");
    await button("Configure expression index").press("Enter");
    await expect(ordered).toHaveCount(0);
    await button("Save index").press("Enter");
    await expect(index).toBeHidden();
    assert.deepEqual(writes.at(-1).content.tables[1].indexes[1].columnIds, []);
    assert.deepEqual(writes.map(body => body.expectedDesignRevision), [2, 3, 4, 5, 6, 7, 8]);
    assert.deepEqual(errors, []);
  });
}
