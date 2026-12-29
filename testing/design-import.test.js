// Offline Chromium. Render the real picker and drive its HTTP client against routed responses.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { after, before, test } from "node:test";
import { chromium, expect as check } from "@playwright/test";

const expect = check.configure({ timeout: 1500 });
const template = readFileSync("src/schemii/schemii/web/index.html", "utf8")
  .replace(/<script type="module".*?<\/script>|<link rel="(?:module)?preload".*?>/g, "");
const root = "/api/v1/schemii/workspaces";
const content = '\uFEFF { "workspaceId": "original", "name": "Café 🚲" }\r\n';
const counts = { tables: 8, columns: 41, keys: 9, checks: 3, indexes: 5, relationships: 7, functions: 1, views: 2, triggers: 1, types: 1 };
const preview = {
  name: "Inventory draft", formatVersion: 2, designRevision: 12, dialect: { engine: "postgresql", version: 1 },
  counts, fingerprint: "snapshot", warnings: ["Review the generated columns before deployment."], reviewDigest: "original-digest",
};
const saved = { name: preview.name, id: "new-local", revision: 1, connectionId: null };
const desktop = { width: 1440, height: 900 };
let browser;
before(async () => { browser = await chromium.launch(); });
after(async () => { await browser?.close(); });

async function mount(t, viewport = desktop) {
  const page = await browser.newPage({ viewport });
  const errors = [], reviews = [], confirms = [];
  page.setDefaultTimeout(1800);
  page.on("pageerror", error => errors.push(error.message));
  t.after(async () => {
    await page.close();
    assert.deepEqual(errors, []);
  });
  const server = {
    review: (route, body) => route.fulfill({ json: body.name ? { ...preview, name: body.name, reviewDigest: "renamed" } : preview }),
    confirm: (route, body) => route.fulfill({ status: 201, json: { ...saved, name: body.name } }),
  };
  await page.route("**/*", route => {
    const request = route.request();
    const path = new URL(request.url()).pathname;
    if (path === "/") return route.fulfill({ contentType: "text/html", body: template });
    if (path === root && request.method() === "GET") return route.fulfill({ json: { workspaces: [saved] } });
    for (const [action, log] of [["review", reviews], ["confirm", confirms]]) {
      if (path !== root + "/design-import/" + action || request.method() !== "POST") continue;
      const body = request.postDataJSON();
      log.push(body);
      return server[action](route, body);
    }
    const asset = path.match(/^\/assets\/(common\/)?([\w-]+\.(?:js|css|svg))$/);
    if (asset) return route.fulfill({ path: `src/schemii/${asset[1] ? "common" : "schemii"}/web/assets/${asset[2]}` });
    if (path.startsWith("/api/")) errors.push(path);
    return route.abort();
  });
  await page.goto("https://component.invalid/");
  await page.evaluate(async () => {
    const { createWorkspacePicker } = await import("/assets/workspace-picker.js");
    const { initializeUi, createDialogFocusController } = await import("/assets/common/ui.js");
    const { api } = await import("/assets/api.js");
    initializeUi();
    const original = { id: "original", name: "Inventory", connectionId: "db", revision: 2 };
    const state = window.state = {
      workspaces: [original, { id: "other", name: "Shipping", revision: 1 }], activeWorkspace: original, design: { revision: 13 },
      connections: [{ id: "db", name: "Warehouse", host: "db.example", port: 5432, database: "inventory",
        mode: "server", backend: "postgresql", canInspect: true, available: true, revision: 1 }],
    };
    window.opened = [];
    const picker = window.picker = createWorkspacePicker({
      api, state, signal: new AbortController().signal, openDialog: createDialogFocusController().open,
      openConnections() {}, loadConnections() {}, snapshots: { refresh() {} }, working: { refresh() {} },
      navigationIssue: () => window.block,
      flushLayoutBeforeTransition: async () => {
        if (window.duringFlush) window.block = "Table draft pending";
        return !window.layoutConflict;
      },
      openWorkspace(workspace) {
        window.opened.push(workspace);
        return !window.keepEditing;
      },
    });
    picker.openWorkspaces({ create: true });
    picker.renderWorkspaceConnectionOptions({});
  });
  const trigger = page.getByRole("button", { name: /^Import design JSON/ });
  const dialog = page.getByRole("dialog", { name: "Import design JSON" });
  const file = dialog.getByLabel("Design JSON file");
  const choose = (text = content) => file.setInputFiles({ name: "inventory.json", mimeType: "application/json", buffer: Buffer.from(text) });
  const capture = async stage => {
    if (process.env.SCHEMII_SCREENSHOTS) await page.screenshot({
      path: `${process.env.SCHEMII_SCREENSHOTS}/import-${stage}-${viewport.width}.png`,
    });
  };
  const start = async () => {
    await trigger.press("Enter");
    await expect(file).toBeFocused();
  };
  return {
    page, server, reviews, confirms, trigger, dialog, file, choose, capture, start,
    name: dialog.getByLabel("New workspace name"), status: dialog.getByRole("status"),
    create: dialog.getByRole("button", { name: "Create local design" }),
    review: dialog.getByRole("button", { name: "Review again" }),
  };
}

for (const viewport of [{ width: 390, height: 844 }, desktop]) {
  test(`keyboard import, cancellation, rejection and fresh named review at ${viewport.width}px`, async t => {
    const { page, server, reviews, confirms, trigger, dialog, file, choose, capture, start, name, status, create, review } = await mount(t, viewport);
    await page.locator("#workspace-local").press("Tab");
    await expect(trigger).toBeFocused();
    await expect(trigger).toBeInViewport({ ratio: 0.99 });
    await capture("picker");
    await start();
    await choose();
    await expect(name).toHaveValue(preview.name);
    await expect(name).toBeFocused();
    await expect(dialog).toContainText("postgresql dialect v1 · Revision 12 · JSON v2");
    await expect(dialog).toContainText(preview.warnings[0]);
    await expect(dialog.locator("dd")).toHaveText([8, 41, 7, 9, 3, 5, 1, 2, 1, 1].map(String));
    await expect(create).toBeInViewport({ ratio: 1 });
    assert.ok(await dialog.evaluate(node => [...node.querySelectorAll("article, .design-import-body, dl")]
      .every(el => el.scrollWidth <= el.clientWidth)));
    await capture("review");
    await page.keyboard.press("Escape");
    await expect(trigger).toBeFocused();
    await start();
    await expect(file).toHaveValue("");
    const valid = server.review;
    server.review = route => route.fulfill({ status: 422, json: { error: { message: "Format v1 lacks a dialect." } } });
    await choose('{"formatVersion":1}');
    await expect(status).toContainText(/Format v1.*re-export/);
    await expect(file).toBeFocused();
    await expect(create).toBeHidden();
    await capture("unsupported");
    server.review = valid;
    await choose();
    await expect(name).toBeFocused();
    await name.fill("   ");
    await name.press("Enter");
    assert.equal(await name.evaluate(node => node.validity.valid), false);
    await name.fill("x".repeat(129));
    await name.press("Enter");
    assert.equal(await name.evaluate(node => node.validity.valid), false);
    await name.fill("  Warehouse copy  ");
    await expect(create).toBeHidden();
    await expect(review).toBeVisible();
    await name.press("Enter");
    await expect(name).toHaveValue("Warehouse copy");
    await expect(name).toBeFocused();
    await name.press("Enter");
    assert.deepEqual(confirms, []);
    assert.deepEqual(reviews, [{ content }, { content: '{"formatVersion":1}' }, { content }, { content, name: "Warehouse copy" }]);
    await page.keyboard.press("Tab");
    await expect(dialog.getByRole("button", { name: "Cancel" })).toBeFocused();
    await page.keyboard.press("Tab");
    await expect(create).toBeFocused();
    await page.keyboard.press("Enter");
    await expect(page.locator("#workspaces-dialog")).toBeHidden();
    assert.deepEqual(confirms, [{ content, name: "Warehouse copy", reviewDigest: "renamed", confirm: true }]);
    const result = await page.evaluate(() => [window.opened, state.workspaces.map(w => w.id), state.activeWorkspace.id]);
    assert.deepEqual(result, [[{ ...saved, name: "Warehouse copy" }], ["new-local", "original", "other"], "original"]);
  });
}

test("refuses unsafe reads before review, clears the file and distinguishes an empty design", async t => {
  const { page, server, reviews, confirms, trigger, dialog, file, choose, start, name, status, create } = await mount(t);
  await start();
  for (const [text, message] of [[" \n", "empty"], [Buffer.from([0xc3, 0x28]), "UTF-8"]]) {
    await choose(text);
    await expect(status).toContainText(message);
    await expect(file).toHaveValue("");
  }
  await file.evaluate(node => {
    const files = new DataTransfer();
    files.items.add(new File([new Uint8Array(4 * 1024 * 1024 + 1)], "large.json"));
    node.files = files.files;
    node.files[0].arrayBuffer = () => { throw new Error("must not read"); };
    node.dispatchEvent(new Event("change"));
  });
  await expect(status).toContainText("too large");
  await page.evaluate(() => {
    const read = File.prototype.arrayBuffer;
    File.prototype.arrayBuffer = () => {
      File.prototype.arrayBuffer = read;
      throw new Error("read failed");
    };
  });
  await choose();
  await expect(status).toContainText("Could not read");
  assert.deepEqual(reviews, []);
  const unsafe = '<img src=x onerror="alert(0)">';
  server.review = route => route.fulfill({ json: {
    ...preview, name: unsafe, warnings: [unsafe], counts: Object.fromEntries(Object.keys(counts).map(key => [key, 0])),
  } });
  await choose("{}");
  await expect(name).toHaveValue(unsafe);
  await expect(dialog).toContainText("Empty design");
  await expect(dialog).toContainText(unsafe);
  await expect(dialog.locator("img")).toHaveCount(0);
  await expect(create).toBeEnabled();
  await dialog.getByRole("button", { name: "Clear file" }).press("Enter");
  await expect(file).toHaveValue("");
  await expect(file).toBeFocused();
  await expect(create).toBeHidden();
  await dialog.getByRole("button", { name: "Cancel" }).press("Enter");
  await expect(trigger).toBeFocused();
  assert.deepEqual(confirms, []);
});

test("denied and incomplete reviews cannot create a workspace or silently reuse a prior review", async t => {
  const { page, server, confirms, start, choose, review, create, status, name } = await mount(t);
  await start();
  await choose();
  await expect(name).toHaveValue(preview.name);
  server.review = route => route.fulfill({ status: 403, json: { error: { message: "Ask an administrator for access." } } });
  await choose("different");
  await expect(status).toContainText("administrator");
  await expect(create).toBeHidden();
  await expect(name).toBeHidden();
  server.review = route => route.fulfill({ json: { ...preview, reviewDigest: "" } });
  await review.press("Enter");
  await expect(status).toContainText("incomplete");
  await expect(create).toBeHidden();
  await page.keyboard.press("Escape");
  assert.deepEqual(confirms, []);
});

test("draft and layout guards block creation, declined navigation finds the saved copy", async t => {
  const { page, confirms, start, choose, create, status, dialog } = await mount(t);
  await start();
  await choose();
  await page.evaluate(() => { window.duringFlush = true; });
  await create.press("Enter");
  await expect(status).toHaveText("Table draft pending");
  await page.evaluate(() => { window.block = null; window.duringFlush = false; window.layoutConflict = true; });
  await create.press("Enter");
  await expect(status).toContainText("layout");
  assert.deepEqual(confirms, []);
  await page.evaluate(() => { window.layoutConflict = false; window.keepEditing = true; });
  await create.press("Enter");
  await expect(status).toContainText("Saved “Inventory draft”");
  await expect(create).toBeHidden();
  await dialog.getByRole("button", { name: "Show saved designs" }).press("Enter");
  await expect(page.locator("#saved-workspaces")).toBeFocused();
  await expect(page.getByRole("button", { name: "Open Inventory draft" })).toBeVisible();
  assert.equal(confirms.length, 1);
});

test("rejected confirmation requires review, uncertain confirmation only offers lookup", async t => {
  const { page, server, confirms, reviews, start, choose, create, review, status, dialog } = await mount(t);
  server.confirm = route => route.fulfill({ status: 409, json: { error: { message: "Review changed." } } });
  await start();
  await choose();
  await create.press("Enter");
  await expect(status).toContainText("Review changed");
  await expect(review).toBeFocused();
  await expect(create).toBeHidden();
  server.confirm = route => route.abort();
  await review.press("Enter");
  await create.press("Enter");
  await expect(status).toContainText("Check Saved designs");
  await expect(create).toBeHidden();
  await expect(review).toBeHidden();
  await expect(dialog.getByRole("button", { name: "Show saved designs" })).toBeFocused();
  await page.keyboard.press("Enter");
  await expect(page.locator("#workspace-filter")).toHaveValue(preview.name);
  await expect(page.getByRole("button", { name: "Open Inventory draft" })).toBeVisible();
  assert.equal(reviews.length, 2);
  assert.equal(confirms.length, 2);
  assert.deepEqual(await page.evaluate(() => window.opened), []);
});

test("an existing identity cannot replace the original, and navigation during confirmation wins", async t => {
  const { page, server, start, choose, create, status, dialog, confirms } = await mount(t);
  server.confirm = route => route.fulfill({ status: 201, json: { ...saved, id: "original" } });
  await start();
  await choose();
  await create.press("Enter");
  await expect(status).toContainText("Could not verify a new local design");
  assert.equal(await page.evaluate(() => state.workspaces[0].name), "Inventory");
  await dialog.getByRole("button", { name: "Show saved designs" }).press("Enter");
  await expect(page.getByRole("button", { name: "Open Inventory draft" })).toBeVisible();
  let pending;
  server.confirm = route => { pending = route; };
  await start();
  await choose();
  await create.press("Enter");
  await expect.poll(() => Boolean(pending)).toBe(true);
  await page.evaluate(() => window.dispatchEvent(new PopStateEvent("popstate")));
  await pending.fulfill({ status: 201, json: { ...saved, id: "other-copy" } });
  await expect(status).toContainText("Saved “Inventory draft”");
  assert.deepEqual(await page.evaluate(() => window.opened), []);
  assert.equal(confirms.length, 2);
});

test("a pre-import list arriving late cannot erase the new local workspace", async t => {
  const { page, start, choose, create } = await mount(t);
  let stale;
  await page.route("**" + root, route => { stale = route; }, { times: 1 });
  await page.locator("#reload-workspaces-button").press("Enter");
  await expect.poll(() => Boolean(stale)).toBe(true);
  await start();
  await choose();
  await create.press("Enter");
  await expect(page.locator("#workspaces-dialog")).toBeHidden();
  await stale.fulfill({ json: { workspaces: [] } });
  await page.evaluate(() => window.picker.openWorkspaces());
  await expect(page.getByRole("button", { name: "Open Inventory draft" })).toBeVisible();
});

test("replacing or closing during review and retiring a pending write ignore stale results", async t => {
  const { page, server, confirms, start, choose, create, name, file, status, trigger } = await mount(t);
  const normal = server.review;
  let pending;
  server.review = route => { pending = route; };
  await start();
  await choose();
  await expect.poll(() => Boolean(pending)).toBe(true);
  server.review = normal;
  await choose('{"next":true}');
  await expect(name).toBeFocused();
  await pending.fulfill({ json: { ...preview, name: "stale" } });
  await expect(name).toHaveValue(preview.name);
  pending = null;
  server.review = route => { pending = route; };
  await choose();
  await expect.poll(() => Boolean(pending)).toBe(true);
  await page.keyboard.press("Escape");
  await expect(trigger).toBeFocused();
  await start();
  await pending.fulfill({ json: preview });
  await expect(file).toHaveValue("");
  await expect(create).toBeHidden();
  server.review = normal;
  server.confirm = route => { pending = route; };
  await choose();
  await create.press("Enter");
  await expect.poll(() => confirms.length).toBe(1);
  await page.keyboard.press("Escape");
  await expect(status).toHaveText("Creating local design…");
  await expect(create).toBeDisabled();
  await page.evaluate(() => window.picker.openWorkspaces());
  await pending.fulfill({ status: 201, json: saved });
  await expect(trigger).toBeVisible();
  assert.deepEqual(await page.evaluate(() => [window.opened, state.workspaces.map(w => w.id)]), [[], ["original", "other"]]);
});
