// Load the real workspace, import map, styles, and commands with offline HTTP fixtures.
import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import { after, before, test } from "node:test";
import { chromium, expect as check } from "@playwright/test";

const expect = check.configure({ timeout: 1500 });
const workspaceId = "ws_" + "a".repeat(32);
const other = "ws_" + "b".repeat(32);
const tableId = "table_" + "1".repeat(32);
const root = `/api/v1/schemii/workspaces/${workspaceId}/design`;
let browser;
before(async () => { browser = await chromium.launch(); });
after(async () => browser.close());

function design(revision, name, id = workspaceId) {
  const columns = [
    { id: "column_" + "1".repeat(32), name: "id", dataType: "integer", nullable: false },
    { id: "column_" + "2".repeat(32), name: "café", dataType: "text", nullable: true },
  ];
  const table = { id: tableId, name, columns, keys: [], indexes: [], checks: [] };
  return { workspaceId: id, revision, fingerprint: revision.toString(16).repeat(64),
    content: { tables: [table], types: [], relationships: [], functions: [], views: [], triggers: [] } };
}

function file(saved, format) {
  const { workspaceId, revision: designRevision, content, fingerprint } = saved;
  if (format === "schemii_handoff") return {
    workspaceId, designRevision, mediaType: "application/json", fileName: `schemii-handoff-r${designRevision}.json`,
    content: JSON.stringify({
      format, formatVersion: 1, designRevision, checksum: "a".repeat(64),
      dictionary: { tables: content.tables.map(({ name }) => ({ name })) },
      warnings: ["Schema names are visible."], blockers: [], creationOrder: [], operatorSteps: [], boundaries: [],
    }, null, 2) + "\n",
  };
  const extension = format === "postgresql_sql" ? "sql" : "json";
  const portable = format === "schemii_portable";
  return {
    workspaceId, designRevision, mediaType: `application/${extension}`,
    fileName: `schemii-${workspaceId}-r${designRevision}.${portable ? "schemii.json" : extension}`,
    content: extension === "json"
      ? JSON.stringify(portable
        ? { formatVersion: 2, name: "Billing", dialect: { engine: "postgresql", version: 1 },
            designRevision, content, fingerprint, warnings: [], checksum: "a".repeat(64) }
        : { formatVersion: 1, workspaceId, designRevision, content, fingerprint }, null, 2) + "\n"
      : `-- Design revision: ${designRevision}\nCREATE TABLE "${content.tables[0].name}" ("id" integer, "café" text);\n`,
  };
}

async function editor(t, width, binding = {}) {
  const page = await browser.newPage({ viewport: { width, height: width === 390 ? 844 : 900 } });
  page.setDefaultTimeout(1800);
  const errors = [], downloads = [], exports = [], writes = [];
  page.on("pageerror", error => errors.push(error));
  page.on("download", download => downloads.push(download));
  t.after(async () => { await page.close(); assert.deepEqual(errors, []); });
  const server = { saved: design(7, "orders") };
  const workspaces = [{ id: workspaceId, name: "Billing", ...binding }, { id: other, name: "Inventory" }].map(item => ({
    ...item, revision: 1, updatedAt: "2026-01-01T12:00:00Z",
  }));
  const consoleRoot = `/api/v1/schemii/workspaces/${workspaceId}/console`;
  const bootstrap = {
    "/api/v1/auth/me": { user: { username: "tester" }, capabilities: ["schemii:access"] },
    "/api/v1/session": {}, "/api/v1/readiness": { ready: true, persistence: "local" },
    "/api/v1/connections/discovery": { connections: [] }, "/api/v1/schemii/workspaces": { workspaces },
    "/api/v1/schemii/snapshot-workspaces": { workspaces: [] },
    [`${consoleRoot}/sessions`]: { sessionIds: [] },
    [`${consoleRoot}/history`]: { queries: [] },
    [`${consoleRoot}/saved-queries`]: { queries: [] },
    [`${root}/history`]: { designRevision: server.saved.revision, baseline: { kind: "postgresql", fingerprint: server.saved.fingerprint } },
  };
  await page.route("**/*", route => {
    const request = route.request();
    const path = new URL(request.url()).pathname;
    if (path === "/") return route.fulfill({ path: "src/schemii/schemii/web/index.html" });
    const asset = path.match(/^\/assets\/(common\/)?([\w-]+\.(?:js|css|svg))$/);
    if (asset) return route.fulfill({ path: `src/schemii/${asset[1] ? "common" : "schemii"}/web/assets/${asset[2]}` });
    if (bootstrap[path]) return route.fulfill({ json: bootstrap[path] });
    if (path === "/api/v1/activity") return route.fulfill({ status: 204 });
    const conflict = () => route.fulfill({ status: 409, json: {
      error: { code: "design_conflict", message: "The saved design changed in another request" },
    } });
    if (path === root && request.method() === "PUT") {
      const body = request.postDataJSON();
      writes.push(body);
      if (server.refuse || body.expectedDesignRevision !== server.saved.revision) return conflict();
      const saved = design(server.saved.revision + 1, body.content.tables[0].name);
      saved.content.tables[0].columns = server.saved.content.tables[0].columns;
      server.saved = server.competing ? design(saved.revision + 1, "competing") : saved;
      return route.fulfill({ json: saved });
    }
    if (path.endsWith("/design/snapshot")) {
      if (server.offline) return route.abort();
      const current = path === root + "/snapshot" ? server.saved : design(server.saved.revision, "stock", other);
      return route.fulfill({ json: { design: current, layout: { revision: 1, content: { objects: [] } }, history: {} } });
    }
    if (path === root + "/layout") return route.fulfill({ status: 503, json: { error: { message: "Layout unavailable" } } });
    if (path.endsWith("/design/exports")) {
      const body = request.postDataJSON();
      exports.push({ path, ...body });
      if (server.unportable && body.format === "schemii_portable") return route.fulfill({
        status: 422, json: { error: { code: "invalid_design_file", message: "Duplicate index pk" } },
      });
      if (server.hold) { server.held = route; return; }
      if (body.expectedDesignRevision !== server.saved.revision || server.conflict) return conflict();
      return route.fulfill({ json: { ...file(server.saved, body.format), ...server.mismatch } });
    }
    return route.fulfill({ status: 404, json: {} });
  });
  await page.goto(`https://design.invalid/?workspace=${workspaceId}&tableId=${tableId}`);
  const name = page.locator("#inspector-table-name");
  await expect(name).toHaveValue("orders");
  const menu = page.locator("#workspace-file-actions");
  const trigger = page.getByLabel(width === 390 ? "Workspace actions" : "Download", { exact: true });
  const status = page.locator("#inspector-table-status");
  const toast = page.locator("#toast");
  async function choose(label) {
    await trigger.press("Enter");
    await menu.getByRole("button", { name: label, exact: true }).press("Enter");
  }
  async function confirmHandoff(label) {
    await choose(label);
    await page.keyboard.press("Tab");
    await expect(page.getByRole("button", { name: "Download handoff" })).toBeFocused();
    await page.keyboard.press("Enter");
  }
  async function capture(state) {
    if (process.env.SCHEMII_SCREENSHOTS) await page.screenshot({
      path: `${process.env.SCHEMII_SCREENSHOTS}/export-${state}-${width}.png`, animations: "disabled",
    });
  }
  async function download(label, saved, format) {
    const start = format === "schemii_handoff" ? confirmHandoff : choose;
    const [result] = await Promise.all([page.waitForEvent("download"), start(label)]);
    const expected = file(saved, format);
    assert.equal(result.suggestedFilename(), expected.fileName);
    assert.deepEqual(await readFile(await result.path()), Buffer.from(expected.content));
    assert.deepEqual(exports.at(-1), { path: root + "/exports", format, expectedDesignRevision: saved.revision });
  }
  return { page, name, menu, trigger, status, toast, choose, confirmHandoff, capture, download, server, downloads, exports, writes };
}

test("a rejected portable export offers a separate, explicit recovery copy", async t => {
  const { page, server, choose, capture, downloads, exports } = await editor(t, 390);
  server.unportable = true;
  const offer = page.getByRole("dialog", { name: "Portable export unavailable" });
  await choose("JSON · saved revision 7");
  await expect(offer).toContainText("Duplicate index pk");
  await expect(offer).toContainText("cannot be imported");
  await capture("recovery");
  await page.keyboard.press("Escape");
  await expect(offer).toHaveCount(0);
  assert.equal(downloads.length, 0);
  assert.equal(exports.length, 1);
  await choose("JSON · saved revision 7");
  const next = page.waitForEvent("download");
  await offer.getByRole("button", { name: "Download recovery JSON" }).click();
  assert.deepEqual(await readFile(await (await next).path()), Buffer.from(file(server.saved, "schemii_json").content));
  assert.deepEqual(exports.map(item => item.format), ["schemii_portable", "schemii_portable", "schemii_json"]);
});

for (const width of [390, 1440]) {
  test(`keyboard handoff shares only the saved revision and keeps the draft at ${width}px`, async t => {
    const binding = width === 1440 ? { connectionId: "db", database: "billing", namespace: "archive" } : {};
    const { page, name, menu, trigger, status, toast, download, capture, downloads, exports, writes } = await editor(t, width, binding);
    const label = "Schema handoff · saved revision 7 only";
    await name.fill("invoices");
    await expect(page.locator(".design-type-progress [role=status]")).toHaveText("");
    await expect(toast).toBeHidden();
    await trigger.press("ArrowUp");
    await page.keyboard.press("ArrowUp");
    await page.keyboard.press("ArrowUp");
    await expect(menu.getByRole("button", { name: label })).toBeFocused();
    await capture("handoff-menu");
    await page.keyboard.press("Enter");
    const dialog = page.getByRole("dialog", { name: "Schema handoff · saved revision 7" });
    await expect(dialog.getByRole("button", { name: "Cancel" })).toBeFocused();
    await expect(dialog).toContainText("Unsaved edits are excluded");
    await expect(dialog).toContainText("Schema names remain visible");
    await expect(dialog).toContainText("grants no access");
    await expect(dialog).toContainText("fresh review and separate approval");
    await expect(dialog).toBeInViewport({ ratio: 0.99 });
    await capture("handoff-review");
    await page.keyboard.press("Escape");
    await expect(dialog).toHaveCount(0);
    await expect(trigger).toBeFocused();
    assert.deepEqual([exports, downloads], [[], []]);
    await download(label, design(7, "orders"), "schemii_handoff");
    await expect(toast).toHaveText("Schema handoff for design revision 7 downloaded.");
    await expect(trigger).toBeFocused();
    await expect(name).toHaveValue("invoices");
    await expect(status).toContainText("Unsaved changes");
    assert.deepEqual([writes.length, exports.length, downloads.length], [0, 1, 1]);
    await capture("handoff-saved");
  });

  test(`saved and edited downloads use the selected revision and exact file bytes at ${width}px`, async t => {
    const { page, name, menu, trigger, status, download, capture, downloads, exports, writes } = await editor(t, width);
    const json = page.locator("#download-catalog-button");
    await trigger.press("Enter");
    await expect(json).toHaveText("JSON · saved revision 7");
    await expect(menu.getByRole("button", { name: /Save then export/ })).toHaveCount(0);
    await page.keyboard.press("Escape");
    await name.fill("invoices");
    await trigger.press("ArrowUp");
    await expect(menu.getByText("Save then export SQL")).toBeFocused();
    await page.keyboard.press("ArrowUp");
    await expect(menu.getByText("Save then export JSON")).toBeFocused();
    await expect(menu).toBeInViewport({ ratio: 0.99 });
    assert.ok(await menu.evaluate(node => node.scrollWidth <= node.clientWidth && node.scrollHeight <= node.clientHeight));
    await capture("choices");
    await page.keyboard.press("Escape");
    await expect(trigger).toBeFocused();
    assert.deepEqual([writes, exports], [[], []]);

    await download("JSON · saved revision 7 only", design(7, "orders"), "schemii_portable");
    await expect(name).toHaveValue("invoices");
    await expect(status).toContainText("Unsaved changes");
    assert.equal(writes.length, 0);
    const format = width === 390 ? "postgresql_sql" : "schemii_portable";
    await download(width === 390 ? "Save then export SQL" : "Save then export JSON", design(8, "invoices"), format);
    assert.equal(writes.length, 1);
    assert.equal(writes[0].expectedDesignRevision, 7);
    assert.equal(writes[0].content.tables[0].name, "invoices");
    await expect(status).toContainText("Saved in design revision 8");
    await expect(trigger).toBeFocused();
    await capture("saved");
    await download("SQL · saved revision 8", design(8, "invoices"), "postgresql_sql");
    assert.equal(downloads.length, 3);
    assert.equal(exports.length, 3);
  });
}

test("a handoff rejects full design JSON and a cancelled response, then allows retry", async t => {
  const { page, menu, trigger, toast, confirmHandoff, server, download, downloads, exports, writes } = await editor(t, 390);
  const label = "Schema handoff · saved revision 7";
  const portable = file(server.saved, "schemii_portable");
  for (const mismatch of [
    { content: portable.content }, { fileName: portable.fileName },
    { content: file(design(8, "other"), "schemii_handoff").content },
  ]) {
    server.mismatch = mismatch;
    await confirmHandoff(label);
    await expect(toast).toContainText("did not match");
    await expect(trigger).toBeFocused();
  }
  server.mismatch = null;
  server.hold = true;
  await confirmHandoff(label);
  await expect.poll(() => Boolean(server.held)).toBe(true);
  await trigger.press("ArrowUp");
  await expect(menu.getByRole("button", { name: label })).toBeDisabled();
  await expect(menu.getByRole("button", { name: "Cancel download" })).toBeFocused();
  await page.keyboard.press("Enter");
  await expect(trigger).toBeFocused();
  await expect(toast).toHaveText("Download cancelled.");
  await server.held.fulfill({ json: file(server.saved, "schemii_handoff") });
  server.hold = false;
  await download(label, server.saved, "schemii_handoff");
  assert.deepEqual([writes.length, exports.length, downloads.length], [0, 5, 1]);
});

test("invalid edits, conflicting saves and failed reloads keep the draft without exporting", async t => {
  const { page, name, status, choose, server, exports, writes, downloads, capture, download } = await editor(t, 1440);
  const save = () => choose("Save then export JSON");
  await name.fill("");
  await save();
  await expect(name).toBeFocused();
  await name.fill("   ");
  await save();
  await expect(status).toContainText("Check the table draft");
  await expect(status.getByRole("alert")).toBeFocused();
  assert.equal(writes.length, 0);
  await name.fill("invoices");
  server.refuse = true;
  await save();
  await expect(status).toContainText("changed in another request");
  server.refuse = false;
  server.offline = true;
  await save();
  await expect(status).toContainText("Revision 8 was saved but could not be reloaded");
  await expect(name).toHaveValue("invoices");
  server.offline = false;
  await status.getByText("Reload design").click();
  await page.locator("#confirm-action").click();
  await expect(status).toContainText("Saved in design revision 8");
  await name.fill("receipts");
  server.competing = true;
  await save();
  await expect(status).toContainText("Revision 9 was saved, but the design changed");
  await expect(name).toHaveValue("receipts");
  await capture("conflict");
  server.saved.content.tables[0].columns.push({
    id: "column_" + "3".repeat(32), name: "amount", dataType: "integer", nullable: true,
  });
  await status.getByText("Reload design").click();
  const dialog = page.locator("#confirm-dialog");
  await expect(dialog).toContainText("revision 10");
  await capture("draft-reload");
  await dialog.press("Escape");
  await expect(name).toHaveValue("receipts");
  await expect(page.locator("#download-catalog-label")).toHaveText("JSON · saved revision 8 only");
  assert.deepEqual(writes.map(body => body.expectedDesignRevision), [7, 7, 8]);
  assert.deepEqual([exports, downloads], [[], []]);
  await status.getByText("Reload design").click();
  await dialog.getByRole("button", { name: "Discard draft and reload" }).click();
  await expect(name).toHaveValue("competing");
  await expect(page.locator("#inspector-design-columns .design-column-row")).toHaveCount(3);
  await name.fill("receipts");
  server.competing = false;
  const recovered = design(11, "receipts");
  recovered.content.tables[0].columns = server.saved.content.tables[0].columns;
  await download("Save then export JSON", recovered, "schemii_portable");
  assert.equal(writes[3].expectedDesignRevision, 10);
  assert.equal(writes[3].content.tables[0].columns[2].name, "amount");
});

test("a concurrent table deletion requires explicit draft discard on reload", async t => {
  const { page, name, status, choose, server, exports, writes, downloads, capture } = await editor(t, 390);
  await name.fill("receipts");
  server.saved = design(8, "orders");
  server.saved.content.tables = [];
  await choose("Save then export JSON");
  const reload = status.getByText("Reload design");
  await reload.click();
  const dialog = page.locator("#confirm-dialog");
  await expect(dialog).toContainText("revision 8");
  await capture("draft-deleted");
  await dialog.locator("footer [data-confirm-cancel]").click();
  await expect(name).toHaveValue("receipts");
  await expect(page.locator("#download-catalog-label")).toHaveText("JSON · saved revision 7 only");
  await reload.click();
  await page.locator("#confirm-action").click();
  await expect(page.locator("#inspector-table-form")).toBeHidden();
  assert.deepEqual(writes.map(body => body.expectedDesignRevision), [7]);
  assert.deepEqual([exports, downloads], [[], []]);
});

test("failed layout flush blocks the write and leaves the editor ready for recovery", async t => {
  const { page, name, status, choose, writes, exports, downloads } = await editor(t, 1440);
  await name.fill("invoices");
  await page.locator("#save-layout-button").click();
  await expect(page.getByText("Retry layout save")).toBeVisible();
  await choose("Save then export JSON");
  await expect(status).toContainText("resolve the layout save");
  assert.equal(writes.length, 0);
  await page.getByText("Reload saved design and layout").click();
  await expect(page.getByText("Retry layout save")).toBeHidden();
  await expect(name).toHaveValue("invoices");
  assert.deepEqual([exports, downloads], [[], []]);
  await page.locator("#save-inspector-table-button").click();
  await expect(status).toContainText("Saved in design revision 8");
  await expect(page.locator(".table-card")).toBeFocused();
  assert.equal(writes.length, 1);
  assert.deepEqual(exports, []);
});

test("a stale reply, cancellation or workspace switch cannot deliver a file", async t => {
  const { page, server, name, choose, toast, downloads, exports } = await editor(t, 390);
  const saved = () => choose("SQL · saved revision 7");
  for (const mismatch of [{ workspaceId: other }, { designRevision: 8 }]) {
    server.mismatch = mismatch;
    await saved();
    await expect(toast).toContainText("did not match");
  }
  server.conflict = true;
  await saved();
  await expect(toast).toContainText("Refresh the design");
  server.hold = true;
  await saved();
  await expect.poll(() => Boolean(server.held)).toBe(true);
  await choose("Cancel download");
  await expect(toast).toHaveText("Download cancelled.");
  await server.held.fulfill({ json: file(server.saved, "postgresql_sql") });
  server.held = null;
  await name.fill("invoices");
  await choose("Save then export SQL");
  await expect.poll(() => Boolean(server.held)).toBe(true);
  await page.locator("#workspaces-button").click();
  await page.getByRole("button", { name: "Open Inventory" }).click();
  await expect(page.locator("#workspace-title")).toHaveText("Inventory");
  await server.held.fulfill({ json: file(server.saved, "postgresql_sql") });
  await expect(page.locator("#download-catalog-label")).toHaveText("JSON · saved revision 8");
  assert.equal(exports.length, 5);
  assert.deepEqual(downloads, []);
});

test("cancelling during the save leaves the confirmed edit and no queued download", async t => {
  const { page, name, choose, status, server, downloads, exports, download } = await editor(t, 390);
  let pendingSave;
  await page.route("**/workspaces/*/design", route => { pendingSave = route; });
  await name.fill("invoices");
  await choose("Save then export JSON");
  await expect.poll(() => Boolean(pendingSave)).toBe(true);
  await choose("Cancel download");
  server.saved = design(8, "invoices");
  await pendingSave.fulfill({ json: server.saved });
  await expect(status).toContainText("Saved in design revision 8");
  assert.deepEqual([exports, downloads], [[], []]);
  await download("JSON · saved revision 8", server.saved, "schemii_portable");
  assert.equal(exports.length, 1);
});
