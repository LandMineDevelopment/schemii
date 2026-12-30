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
    workspaces: [],
    list: route => route.fulfill({ json: { workspaces: server.workspaces } }),
    review: (route, body) => route.fulfill({ json: body.name ? { ...preview, name: body.name, reviewDigest: "renamed" } : preview }),
    confirm(route, body) {
      const workspace = { ...saved, name: body.name };
      server.workspaces.push(workspace);
      return route.fulfill({ status: 201, json: workspace });
    },
  };
  await page.route("**/*", route => {
    const request = route.request();
    const path = new URL(request.url()).pathname;
    if (path === "/") return route.fulfill({ contentType: "text/html", body: template });
    if (path === root && request.method() === "GET") return server.list(route);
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
    const { bindWorkingData } = await import("/assets/working-data.js");
    const openDialog = createDialogFocusController().open;
    const working = window.working = bindWorkingData({ openDialog });
    const picker = window.picker = createWorkspacePicker({
      api, state, signal: new AbortController().signal, openDialog,
      openConnections() {}, loadConnections() {}, snapshots: { refresh() {} }, working,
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
  const limit = "Choose a smaller design. Portable files support 4 MiB and 5,000 objects including columns.";
  server.review = route => route.fulfill({ status: 413, json: { error: { code: "design_file_limit", message: limit } } });
  await choose(JSON.stringify({ content: { tables: Array(5005).fill({}) } }));
  await expect(status).toHaveText(limit);
  await expect(file).toHaveValue("");
  await expect(file).toBeFocused();
  await expect(create).toBeHidden();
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

test("draft and layout guards block creation, declined navigation finds only the confirmed ID", async t => {
  const { page, server, confirms, start, choose, create, status, dialog, capture } = await mount(t);
  server.workspaces.push({ ...saved, id: "previous-copy" });
  await start();
  await choose();
  const list = server.list;
  server.list = async route => {
    await page.evaluate(() => { state.activeWorkspace = { id: "changed" }; });
    return list(route);
  };
  await create.press("Enter");
  await expect(status).toContainText("Your workspace changed");
  server.list = list;
  await page.evaluate(() => { state.activeWorkspace = state.workspaces[0]; window.duringFlush = true; });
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
  server.workspaces.push({ ...saved, id: "another-copy" });
  await dialog.getByRole("button", { name: "Show saved designs" }).press("Enter");
  await expect(page.locator("#saved-workspaces")).toBeFocused();
  const open = page.getByRole("button", { name: "Open Inventory draft" });
  await expect(open).toBeVisible();
  await expect(page.locator("#workspaces-count")).toContainText("Saved import");
  await capture("confirmed");
  await page.evaluate(() => { window.keepEditing = false; });
  await open.press("Enter");
  assert.deepEqual(await page.evaluate(() => window.opened.map(item => item.id)), [saved.id, saved.id]);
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
  server.confirm = route => {
    server.workspaces.push(saved);
    return route.abort();
  };
  await review.press("Enter");
  await create.press("Enter");
  await expect(status).toContainText("Check Saved designs");
  await expect(create).toBeHidden();
  await expect(review).toBeHidden();
  await expect(dialog.getByRole("button", { name: "Show saved designs" })).toBeFocused();
  await page.keyboard.press("Enter");
  await expect(page.locator("#workspace-filter")).toHaveValue(preview.name);
  await expect(page.getByRole("button", { name: "Open Inventory draft" })).toBeVisible();
  await expect(page.locator("#workspaces-count")).toContainText("Import unconfirmed");
  assert.equal(reviews.length, 2);
  assert.equal(confirms.length, 2);
  assert.deepEqual(await page.evaluate(() => window.opened), []);
});

test("a limit at confirmation resets the file and a used review offers lookup only", async t => {
  const { server, start, choose, create, status, dialog, file, review, confirms } = await mount(t);
  const message = "Portable files support 4 MiB and 5,000 objects including columns.";
  server.confirm = route => route.fulfill({ status: 413, json: { error: { code: "design_file_limit", message } } });
  await start();
  await choose();
  await create.press("Enter");
  await expect(status).toHaveText(message);
  await expect(file).toHaveValue("");
  await expect(file).toBeFocused();
  server.confirm = route => route.fulfill({ status: 409, json: {
    error: { code: "design_already_imported", message: "This review has already been used." },
  } });
  await choose();
  await create.press("Enter");
  await expect(dialog.getByRole("button", { name: "Show saved designs" })).toBeFocused();
  await expect(review).toBeHidden();
  await expect(create).toBeHidden();
  assert.equal(confirms.length, 2);
});

test("a lost response excludes older namesakes, checks again without replay and leaves ordinary search intact", async t => {
  const { page, server, confirms, start, choose, create, status, dialog, capture } = await mount(t, { width: 390, height: 844 });
  const cached = { ...saved, id: "cached" };
  await page.evaluate(item => { state.workspaces.push(item); }, cached);
  server.workspaces.push({ ...saved, id: "missing-from-cache" });
  const list = server.list;
  server.list = route => route.fulfill({ json: {} });
  await start();
  await choose();
  await create.press("Enter");
  await expect(status).toContainText("Could not check saved designs");
  assert.deepEqual(confirms, []);
  server.list = list;
  server.confirm = route => {
    server.workspaces.push(cached, { ...saved, id: "similar", name: "Inventory draft 2" },
      { ...saved, id: "case", name: "inventory draft" }, { ...saved, id: "connected", connectionId: "db" },
      { ...saved, id: "source", name: "Customer", connectionId: "db", database: preview.name });
    server.list = request => request.abort();
    return route.abort();
  };
  await create.press("Enter");
  await dialog.getByRole("button", { name: "Show saved designs" }).press("Enter");
  const retry = page.locator("#workspaces-list").getByRole("button", { name: "Try again" });
  await expect(retry).toBeVisible();
  server.list = list;
  await retry.press("Enter");
  await expect(page.locator("#workspaces-list .workspace-empty")).toContainText("No new local match yet");
  const match = page.locator("#workspaces-list .workspace-row:visible");
  await expect(match).toHaveCount(0);
  await expect(page.locator("#workspaces-count")).toContainText("Import unconfirmed");
  await capture("no-new-copy");
  server.workspaces.push(saved);
  await page.locator("#reload-workspaces-button").press("Enter");
  await expect(match).toHaveCount(1);
  await expect(match).toContainText("Possible match");
  await capture("possible-copy");
  await page.locator("#workspace-filter").fill("Inventory");
  await expect(match).toHaveCount(server.workspaces.length);
  await expect(page.locator("#workspaces-count")).not.toContainText("Import");
  await expect(match.getByText("Possible match", { exact: false })).toHaveCount(0);
  assert.equal(confirms.length, 1);
  assert.deepEqual(await page.evaluate(() => window.opened), []);
});

test("an existing identity cannot replace the original, and navigation during confirmation wins", async t => {
  const { page, server, start, choose, create, status, dialog, confirms } = await mount(t);
  server.confirm = route => {
    server.workspaces.push(saved);
    return route.fulfill({ status: 201, json: { ...saved, id: "original" } });
  };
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

test("Connections and New workspace offer the same labeled repositories and row actions", async t => {
  const { page } = await mount(t);
  await page.evaluate(async () => {
    const { createConnectionManager } = await import("/assets/workspace-connections.js");
    const { workspaceElements } = await import("/assets/workspace-elements.js");
    const { stateCard } = await import("/assets/workspace-display.js");
    const { createDialogFocusController } = await import("/assets/common/ui.js");
    const { state, picker, working } = window;
    const login = { ...state.connections[0], ownership: "user", canTest: true, sslMode: "verify-full", credentialStored: true };
    const file = { name: login.name, revision: 1, canInspect: true, available: true, namespace: "main", actorId: "user" };
    state.connections = [login, { ...login, id: "west", host: "west.example" },
      { ...file, id: "snapshot", database: "file1", mode: "read_only", backend: "duckdb", generation: "2" },
      { ...file, id: "copy", database: "file2", mode: "read_write", backend: "sqlite", canBrowse: true },
    ];
    for (const connectionId of ["db", "west"]) {
      picker.remember({ id: connectionId, connectionId, name: "inventory.public", database: "inventory", namespace: "public", revision: 1 });
    }
    picker.renderWorkspaceConnectionOptions({});
    const elements = workspaceElements();
    createConnectionManager({
      state, elements, working, stateCard, openDialog: createDialogFocusController().open,
      renderWorkspaceConnectionOptions: picker.renderWorkspaceConnectionOptions, openWorkspaces: picker.openWorkspaces,
      api: { discoverConnections: async () => ({ connections: state.connections }) },
      renderSqlTarget() {}, connectionById: id => state.connections.find(item => item.id === id),
    }).loadConnections();
  });
  for (const manager of [false, true]) {
    if (manager) {
      await page.keyboard.press("Escape");
      await page.locator("#connections-button").press("Enter");
    }
    const list = page.locator(manager ? "#connections-list" : "#workspace-sources");
    await expect(list.locator(".workspace-engine")).toHaveText(["postgresql", "postgresql", "duckdb", "sqlite"]);
    await expect(list.getByRole("button", { name: /^Browse rows in Warehouse, sqlite/ })).toHaveCount(1);
    await expect(list.getByRole("button", { name: /^Test / })).toHaveCount(manager ? 2 : 0);
    for (const width of [390, 1440]) {
      await page.setViewportSize({ width, height: 844 });
      await list.locator(".workspace-source").nth(2).press("Tab");
      await expect(list.locator(".workspace-source").nth(3)).toBeFocused();
      assert(await list.evaluate(node => node.scrollWidth <= node.clientWidth));
      if (!process.env.SCHEMII_SCREENSHOTS) continue;
      const capture = async name => {
        const path = `${process.env.SCHEMII_SCREENSHOTS}/${name}-${width}.png`;
        const first = await page.screenshot({ path, animations: "disabled", caret: "hide" });
        assert(first.equals(await page.screenshot({ animations: "disabled", caret: "hide" })), name + " changed between captures");
      };
      await capture(manager ? "manager" : "workspaces");
      if (manager) continue;
      await page.locator("#workspaces-list").scrollIntoViewIfNeeded();
      await capture("saved");
    }
  }
});
