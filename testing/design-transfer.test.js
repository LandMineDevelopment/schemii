// Run the real workspace and migration controllers against offline HTTP fixtures.
import assert from "node:assert/strict";
import { after, before, test } from "node:test";
import { chromium, expect as check } from "@playwright/test";

const expect = check.configure({ timeout: 1600 });
const source = { id: "ws_" + "a".repeat(32), name: "Orders draft", revision: 1 };
const destination = { connectionId: "store", database: "sales", namespace: "West Coast" };
const target = { ...destination, id: "ws_" + "b".repeat(32), name: "Regional orders", revision: 3 };
const tableId = "table_" + "1".repeat(32);
const root = "/api/v1/schemii/workspaces";
const transfer = `${root}/${source.id}/design-transfer`;
const change = { objectPath: "customers.status.default", before: null, after: "'pending'" };
const addition = { objectPath: "tables.orders", before: null, after: { name: "orders", columns: ["id", "status"] } };
const drift = { operation: "added", objectPath: "orders.region", summary: "A region column was added." };
const profile = { id: "store", revision: 2, database: "sales", backend: "postgresql", host: "db.example", name: "Store" };
const eligible = { profile, database: "sales", mode: "server", available: true, actions: ["list_namespaces", "inspect_catalog"] };
const expected = { expectedDesignRevision: 7, targetWorkspaceId: target.id,
  expectedTargetWorkspaceRevision: 3, expectedTargetDesignRevision: 4 };
const views = [{ width: 1440, height: 900 }, { width: 390, height: 844 }];
let browser;
before(async () => { browser = await chromium.launch(); });
after(async () => { await browser?.close(); });

function design(workspaceId, revision) {
  const columns = [{ id: "column_" + "1".repeat(32), name: "id", dataType: "integer", nullable: false },
    { id: "column_" + "2".repeat(32), name: "status", dataType: "text", nullable: true }];
  const table = { id: tableId, name: workspaceId === source.id ? "orders" : "customers", columns, keys: [], checks: [], indexes: [] };
  return { workspaceId, revision, fingerprint: String(revision).repeat(64),
    content: { tables: [table], types: [], relationships: [], functions: [], views: [], triggers: [] } };
}

function error(status, message, details = {}) {
  return { status, json: { error: { code: "review_failed", message, details } } };
}

async function editor(t) {
  const page = await browser.newPage({ viewport: views[0] });
  const errors = [], posts = [], reads = [];
  page.setDefaultTimeout(1750);
  page.on("pageerror", error => errors.push(error.message));
  t.after(async () => {
    await page.close();
    assert.deepEqual(errors, []);
  });
  const server = {
    profiles: [eligible, { ...eligible, profile: { ...profile, id: "other", host: "other.example" } },
      { ...eligible, profile: { ...profile, id: "denied", name: "Restricted" }, actions: ["list_namespaces"] }],
    connectionRevision: 2, targetDesign: design(target.id, 4), workspace: { ...target },
    plan: {
      ...destination, sourceWorkspaceId: source.id, sourceDesignRevision: 7, targetWorkspaceId: target.id,
      targetWorkspaceRevision: 3, targetDesignRevision: 4, permissions: [
        "Migration review allowed via a granted connection.",
        "PostgreSQL write privileges are unverified. A separate migration review is required to apply SQL.",
      ],
      sourceWarnings: [], existingChanges: [change],
      copyChanges: [addition], externalChanges: [],
      driftStatus: "none", conflicts: [], blockingDifferences: [], warnings: [], canConfirm: true,
      steps: [{ index: 1, operation: "create_table", objectPath: addition.objectPath, requiresLock: true }],
      reviewDigest: "digest", expiresAt: new Date(Date.now() + 60_000).toISOString(),
    },
    save(route) {
      server.targetDesign = design(target.id, 5);
      return route.fulfill({ json: { workspaceId: target.id, designRevision: 5, designFingerprint: server.targetDesign.fingerprint } });
    },
  };
  const bootstrap = {
    "/api/v1/auth/me": { user: { username: "analyst" }, capabilities: ["schemii:access"] },
    "/api/v1/session": {}, "/api/v1/readiness": { ready: true, persistence: "local" },
    "/api/v1/schemii/snapshot-workspaces": { workspaces: [] }, [root]: { workspaces: [source] },
  };
  await page.route("**/*", route => {
    const request = route.request();
    const path = new URL(request.url()).pathname;
    if (path === "/") return route.fulfill({ path: "src/schemii/schemii/web/index.html" });
    const asset = path.match(/^\/assets\/(common\/)?([\w-]+\.(?:js|css|svg))$/);
    if (asset) return route.fulfill({ path: `src/schemii/${asset[1] ? "common" : "schemii"}/web/assets/${asset[2]}` });
    if (bootstrap[path]) return route.fulfill({ json: bootstrap[path] });
    if (path === "/api/v1/activity") return route.fulfill({ status: 204 });
    if (request.method() === "GET") reads.push(path);
    else {
      if (request.method() !== "POST") errors.push(request.method() + " " + path);
      posts.push({ path, body: request.postDataJSON() });
    }
    if (path === "/api/v1/connections/discovery") return route.fulfill({ json: { connections: server.profiles } });
    if (path === "/api/v1/connections/store/namespaces") return route.fulfill({ json: {
      connectionId: profile.id, connectionRevision: server.connectionRevision,
      namespaces: [{ name: "west coast" }, { name: "West Coast" }],
    } });
    if (path === root + "/postgres") return route.fulfill({ json: {
      workspace: server.workspace, design: server.targetDesign, created: server.created ?? false,
    } });
    if (path === transfer + "/preview") {
      if (server.hold) { server.pending = route; return; }
      return route.fulfill(server.denial || { json: server.plan });
    }
    if (path === transfer + "/confirm") return server.save(route);
    if (path === root + "/" + target.id) return route.fulfill({ json: server.workspace });
    if (path === root + "/" + target.id + "/design") return route.fulfill(server.unavailable || { json: server.targetDesign });
    if (path.endsWith("/design/snapshot")) {
      const saved = path.includes(source.id) ? design(source.id, 7) : server.targetDesign;
      return route.fulfill({ json: { design: saved, layout: { revision: 1, content: { objects: [] } }, history: {} } });
    }
    if (path === root + "/" + target.id + "/migration-executions") return route.fulfill({ json: { executions: [] } });
    if (path === root + "/" + target.id + "/migration-plans") return route.fulfill(error(403, "Review permission changed."));
    if (request.method() !== "GET") errors.push(path);
    return route.fulfill({ status: 404, json: {} });
  });
  await page.goto(`https://transfer.invalid/?workspace=${source.id}&tableId=${tableId}`);
  const name = page.locator("#inspector-table-name");
  await expect(name).toHaveValue("orders");
  const trigger = page.getByRole("button", { name: "Copy to target" });
  const dialog = page.locator(".design-transfer");
  const button = name => dialog.getByRole("button", { name, exact: true });
  const connection = dialog.getByRole("combobox", { name: "Connection" });
  const namespace = dialog.getByRole("combobox", { name: "Namespace" });
  const choose = async () => {
    await connection.selectOption("store");
    await namespace.selectOption(destination.namespace);
    await button("Review copy").press("Enter");
  };
  const start = async () => { await trigger.press("Enter"); await choose(); };
  const capture = async stage => {
    if (process.env.SCHEMII_SCREENSHOTS) await page.screenshot({
      path: `${process.env.SCHEMII_SCREENSHOTS}/transfer-${stage}-${page.viewportSize().width}.png`, animations: "disabled",
    });
  };
  const saves = () => posts.filter(item => item.path === transfer + "/confirm");
  return { page, server, name, dialog, button, trigger, choose, start, posts, reads, saves, capture,
    connection, namespace, ack: dialog.getByRole("checkbox"), copy: button("Copy design") };
}

test("the local revision stays open through selection, cancellation, and copy until a new migration review", async t => {
  const { page, server, name, dialog, button, trigger, choose, posts, reads, capture, connection, namespace, ack, copy } = await editor(t);
  await expect(page.locator("#export-design-sql-button")).toBeEnabled();
  await trigger.press("Enter");
  await expect(connection).toBeFocused();
  await expect(connection.locator("option")).toHaveCount(3);
  await expect(connection.locator("option").last()).toContainText("other.example");
  await expect(namespace).toBeDisabled();
  await connection.selectOption("store");
  await expect(namespace).toBeEnabled();
  await expect(button("Review copy")).toBeDisabled();
  await namespace.selectOption(destination.namespace);
  for (const view of views) {
    await page.setViewportSize(view);
    await expect(button("Review copy")).toBeInViewport({ ratio: 1 });
    await capture("selected");
  }
  await button("Review copy").press("Enter");
  const reviewed = 'Store · postgresql · db.example · sales."West Coast"';
  await expect(dialog.locator(".migration-overview h3")).toHaveText(reviewed);
  await expect(dialog.locator(".migration-confirmation")).toContainText(reviewed);
  await expect(dialog).toContainText("Migration review");
  await expect(dialog).toContainText("write privileges are unverified");
  await expect(dialog).toContainText("None");
  await expect(dialog).toContainText("Create table");
  await expect(dialog.locator(".migration-adoption dd code")).toHaveText([null, change.after, null, addition.after].map(v => JSON.stringify(v, null, 2)));
  await expect(copy).toBeDisabled();
  for (const view of views) {
    await page.setViewportSize(view);
    await expect(copy).toBeInViewport({ ratio: 1 });
    assert.ok(await dialog.locator(".migration-review-body").evaluate(node => node.scrollWidth <= node.clientWidth));
    await capture("review");
  }
  await ack.press("Space");
  await expect(copy).toBeEnabled();
  for (const view of views) {
    await page.setViewportSize(view);
    await button("Cancel").press("Shift+Tab");
    await expect(ack).toBeFocused();
    await expect(dialog.locator(".migration-confirmation")).toBeInViewport({ ratio: 1 });
    await capture("consent");
  }
  await page.keyboard.press("Escape");
  await expect(trigger).toBeFocused();
  await expect(page.locator("#workspace-title")).toHaveText(source.name);
  assert.deepEqual(posts, [
    { path: root + "/postgres", body: { connectionId: profile.id, namespace: destination.namespace } },
    { path: transfer + "/preview", body: expected },
  ]);
  await trigger.press("Enter");
  await choose();
  await expect(ack).not.toBeChecked();
  await ack.check();
  await copy.press("Enter");
  await expect(button("Review migration")).toBeFocused();
  await expect(page.locator("#workspace-title")).toHaveText(source.name);
  assert.deepEqual(posts.slice(4), [{ path: transfer + "/confirm", body: {
    ...expected, reviewDigest: server.plan.reviewDigest, expiresAt: server.plan.expiresAt, confirmCopy: true,
  } }]);
  assert.ok(reads.includes(root + "/" + target.id + "/design"));
  await button("Review migration").press("Enter");
  await expect(page.locator("#migration-dialog")).toContainText("Review permission changed.");
  await expect(page.locator("#workspace-title")).toHaveText(target.name);
  await expect(trigger).toHaveCount(0);
  assert.ok(reads.includes(root + "/" + target.id + "/design/snapshot"));
  assert.equal(posts.length, 6);
  assert.equal(posts.at(-1).path, root + "/" + target.id + "/migration-plans");
  assert.equal(posts.at(-1).body.expectedDesignRevision, 5);
  assert.equal(posts.at(-1).body.allowDestructive, false);
  await page.keyboard.press("Escape");
  await page.goBack();
  await expect(page.locator("#workspace-title")).toHaveText(source.name);
  await expect(name).toHaveValue("orders");
  await page.setViewportSize(views[0]);
  await name.fill("unsaved");
  await trigger.press("Enter");
  await expect(page.locator("#toast")).toContainText("current table changes");
  await expect(name).toHaveValue("unsaved");
  await expect(dialog).toHaveCount(0);
});

test("a server change after namespace selection invalidates even a first-time target", async t => {
  const { server, trigger, dialog, connection, namespace, button, ack, saves } = await editor(t);
  server.created = true;
  await trigger.click();
  await connection.selectOption("store");
  await namespace.selectOption(destination.namespace);
  server.profiles = [{ ...eligible, profile: { ...profile, revision: 3, host: "replacement.example" } }];
  await button("Review copy").click();
  await expect(dialog).toContainText("Connection changed");
  await expect(ack).toHaveCount(0);
  await expect(button("Copy design")).toHaveCount(0);
  assert.equal(saves().length, 0);
  await button("Change target").click();
  await expect(connection.locator("option").last()).toContainText("replacement.example");
});

test("a denied, conflicting, mismatched or expired review never grants consent", async t => {
  const { page, server, dialog, button, trigger, connection, choose, ack, copy, saves, capture } = await editor(t);
  await page.clock.install();
  await page.setViewportSize(views[1]);
  server.profiles = [];
  await trigger.press("Enter");
  await expect(dialog).toContainText("ask for access");
  server.profiles = [eligible];
  server.connectionRevision = 7;
  await button("Reload connections").click();
  await connection.selectOption("store");
  await expect(dialog).toContainText("connection changed");
  await expect(button("Review copy")).toBeDisabled();
  server.connectionRevision = 2;
  server.denial = error(403, "Inspection denied.");
  await button("Reload connections").click();
  await choose();
  await expect(dialog).toContainText("Inspection denied.");
  server.denial = null;
  const plan = server.plan;
  server.plan = { ...plan, canConfirm: false, driftStatus: "compatible", externalChanges: [drift],
    sourceWarnings: ["Check expressions against the target schema."],
    blockingDifferences: [{ message: "Resolve changes in the destination migration review before copying." }] };
  await button("Review again").click();
  await expect(dialog).toContainText("Check expressions");
  await expect(dialog).toContainText("Compatible");
  await expect(dialog).toContainText(drift.summary);
  await expect(copy).toHaveCount(0);
  await expect(ack).toHaveCount(0);
  server.plan = { ...plan, canConfirm: false, driftStatus: "conflicting", externalChanges: [], steps: [],
    conflicts: [{ objectPath: "orders.status", summary: "The live column type changed.",
      baselineValue: "text", designValue: "varchar(12)", liveValue: "varchar(40)" }],
    blockingDifferences: [{ message: "Cannot convert a live value." }] };
  await button("Review again").click();
  await expect(dialog).toContainText("The live column type changed.");
  await expect(dialog).toContainText("Cannot convert a live value.");
  await expect(copy).toHaveCount(0);
  await expect(ack).toHaveCount(0);
  await dialog.getByText("Live schema", { exact: true }).click();
  await expect(dialog.locator(".migration-conflict-value[open] pre")).toHaveText('"varchar(40)"');
  for (const view of views) {
    await page.setViewportSize(view);
    await capture("blocked");
  }
  server.plan = { ...plan, targetWorkspaceId: source.id };
  await button("Review again").click();
  await expect(dialog).toContainText("destination changed");
  server.plan = plan;
  await button("Review again").click();
  await ack.check();
  await page.clock.fastForward(61_000);
  await expect(dialog).toContainText("review expired");
  await expect(ack).toHaveCount(0);
  server.plan = { ...plan, expiresAt: new Date(Date.now() + 130_000).toISOString() };
  await button("Review again").click();
  await expect(ack).not.toBeChecked();
  await ack.check();
  await button("Change target").click();
  await choose();
  await expect(copy).toBeDisabled();
  await expect(ack).not.toBeChecked();
  await button("Cancel").click();
  assert.deepEqual(saves(), []);
});

test("stale writes require a new review and a late committed response permits only read recovery", async t => {
  const { page, server, start, dialog, ack, button, copy, saves } = await editor(t);
  server.created = true;
  await start();
  await expect(dialog).toContainText("New workspace");
  server.save = route => route.fulfill(error(409, "Target changed."));
  await ack.check();
  await copy.click();
  await expect(dialog).toContainText("Target changed.");
  server.workspace.revision = server.plan.targetWorkspaceRevision = 6;
  server.plan.reviewDigest = "replacement";
  await button("Review again").click();
  await expect(ack).not.toBeChecked();
  await expect(copy).toBeDisabled();
  server.save = route => { server.pending = route; };
  await ack.check();
  await copy.press("Enter");
  await expect(button("Cancel")).toBeDisabled();
  await page.keyboard.press("Escape");
  await expect(dialog).toBeVisible();
  server.unavailable = error(403, "Access changed.");
  await server.pending.fulfill(error(409, "Saved.", { committed: true }));
  await expect(dialog).toContainText("Design copied");
  await expect(dialog).toContainText("Access changed.");
  await expect(copy).toHaveCount(0);
  server.unavailable = null;
  server.targetDesign = design(target.id, 5);
  await button("Reload target").click();
  await expect(button("Open target")).toBeVisible();
  await expect(dialog).toContainText("revision 5");
  assert.equal(saves().length, 2);
  assert.equal(saves()[1].body.expectedTargetWorkspaceRevision, 6);
  assert.equal(saves()[1].body.reviewDigest, "replacement");
});

test("cancelling a pending review retires it and a lost response never repeats the copy", async t => {
  const { page, start, server, dialog, button, trigger, ack, copy, saves } = await editor(t);
  server.hold = true;
  await start();
  await expect.poll(() => Boolean(server.pending)).toBe(true);
  await button("Cancel").click();
  await expect(trigger).toBeFocused();
  server.hold = false;
  await server.pending.fulfill({ json: server.plan });
  server.save = route => route.abort();
  await start();
  await expect(ack).not.toBeChecked();
  await ack.check();
  await copy.click();
  await expect(dialog).toContainText("Copy unconfirmed");
  await expect(copy).toHaveCount(0);
  await button("Open target").click();
  await expect(page.locator("#workspace-title")).toHaveText(target.name);
  await expect(page.locator("#migration-dialog")).toBeHidden();
  assert.equal(saves().length, 1);
});

test("an intervening edit between receipt and navigation never opens a migration for the wrong revision", async t => {
  const { page, start, server, button, ack, copy, saves, posts } = await editor(t);
  await start();
  await ack.check();
  await copy.click();
  await expect(button("Review migration")).toBeVisible();
  server.targetDesign = design(target.id, 6);
  await button("Review migration").click();
  await expect(page.locator("#toast")).toContainText("target has changed");
  await expect(page.locator("#migration-dialog")).toBeHidden();
  assert.equal(saves().length, 1);
  assert.equal(posts.length, 3);
});
