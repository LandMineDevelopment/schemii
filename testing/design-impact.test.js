import assert from "node:assert/strict";
import { test } from "node:test";
import { component, expect } from "./design-browser.js";

// Refs #573. Exercise the real inspector, impact tree, canvas, dialogs and
// revision command. Only the saved workspace and HTTP responses are fixtures.
async function mountImpact(design) {
  const { workspaceElements } = await import("/assets/workspace-elements.js");
  const { bindWorkspaceFeedback } = await import("/assets/workspace-feedback.js");
  const { createDesignImpactController } = await import("/assets/workspace-impact.js");
  const { createDesignAuthoring } = await import("/assets/design-authoring.js");
  const { createDesignCommands } = await import("/assets/design-commands.js");
  const { createTableEditor } = await import("/assets/table-editor.js");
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
    onRelationshipColumnSelect: (table, column) => authoring.handleRelationshipColumnSelection(table, column),
  });
  const feedback = bindWorkspaceFeedback({ signal: new AbortController().signal, requestCloseDialog: () => false });
  const tableEditor = createTableEditor({
    elements, getContext: () => ({ ...state, editable: true, layoutConflict: false }),
    onDraftChange() {}, setSubmitting() {}, onSettled() {},
    requestDesignObjectDeletion: (...args) => impact.requestDesignObjectDeletion(...args),
  });
  const shared = { api, state, elements, canvas, tableEditor, ...feedback,
    updateDesignControls() {}, updateHeader: tableEditor.updateActions };
  const commands = createDesignCommands({
    ...shared, workspaceLayout: { flush: () => true, restore: () => [] },
    beginWorkspaceMutation: () => ({ isCurrent: () => true, finish() {} }),
    changes: { prepare: () => ({ finish() {}, restore() {} }) }, commitWorkspaceState: install,
  });
  const impact = createDesignImpactController({
    ...shared, ...commands,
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
    tableEditor.render(table);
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
    const relationship = { id: "fk", name: " billing_account_fk ", sourceTableId: "orders", targetTableId: "accounts",
      sourceColumnIds: ["area", "customer"], targetColumnIds: key.columnIds,
      onUpdate: "CASCADE", onDelete: "RESTRICT", deferrable: true, initiallyDeferred: true };
    const plain = { id: "plain", name: "orders_by_account", method: "btree", unique: false,
      columnIds: ["area", "customer"], includeColumnIds: [], expression: null, expressionSourceColumnIds: [],
      predicate: null, predicateColumnIds: [] };
    const mixed = { ...plain, id: "mixed", name: "active_customer_search", unique: true,
      includeColumnIds: ["label", "backup"], expression: "  lower(label)  ", expressionSourceColumnIds: ["label"],
      predicate: "region_id > 0 AND\r\naccount_id > 0", predicateColumnIds: ["area", "customer"] };
    const expression = { ...plain, id: "expr", name: "order\r\nlabels", columnIds: [], method: "custom_search",
      expression: "upper(label)", expressionSourceColumnIds: ["label"] };
    const source = { id: "orders", name: "invoices", checks: [], keys: [], indexes: [plain, mixed, expression],
      columns: [column("customer", "account_id"), column("area", "region_id"),
        column("backup", "backup_id"), column("label", "label", "text")] };
    // A new table now has the previous name of the FK owner.
    const other = { ...source, id: "new", name: "purchases", indexes: [],
      columns: [column("new_id", "id"), column("new_region", "region_id")] };
    const saved = (revision, content) => ({
      workspaceId: "billing", revision, fingerprint: revision.toString(16).padStart(64, "0"), content,
    });
    let design = saved(2, { tables: [target, source, other], relationships: [relationship], views: [], functions: [] });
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
      design = saved(design.revision + 1, body.content);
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
      await expect(index.getByLabel("Index name")).toHaveJSProperty("readOnly", item === expression);
      await expect(index.getByLabel("Index name")).toHaveValue(item === expression ? JSON.stringify(item.name) : item.name);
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
    links = [fk];
    const draft = page.locator("#inspector-table-name");
    await draft.fill("renamed_draft");
    await button("Remove backup_id").press("Enter");
    await row("fk").press("Enter");
    await button("Reselect on canvas").press("Enter");
    await page.locator('[data-table-name="purchases"][data-column-name="id"]').press("Enter");
    await page.locator('[data-table-name="accounts"][data-column-name="id"]').press("Enter");
    await button("Save relationship").press("Enter");
    await expect(editor).toBeHidden();
    assert.equal(writes.at(-1).content.relationships[0].sourceTableId, other.id);
    assert.equal(await draft.inputValue(), "renamed_draft");
    await expect(owner).toHaveAttribute("aria-pressed", "true");
    assert.deepEqual(errors, []);
  });
}
