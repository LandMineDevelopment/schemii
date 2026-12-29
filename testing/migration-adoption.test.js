import assert from "node:assert/strict";
import { after, before, test } from "node:test";
import { readFile } from "node:fs/promises";
import { fileURLToPath } from "node:url";
import { chromium, expect } from "@playwright/test";

const asset = path => fileURLToPath(new URL("../src/schemii/" + path, import.meta.url));
const capture = (page, name) => process.env.SCHEMII_SCREENSHOTS &&
  page.screenshot({ path: `${process.env.SCHEMII_SCREENSHOTS}/${name}.png` });
const desktop = { width: 1440, height: 900 };
const phone = { width: 390, height: 844 };
const target = { connectionId: "pg", database: "orders", namespace: "West Coast" };
const workspace = { id: "shop", revision: 2, ...target };
const path = "orders.status.default";
const change = { objectPath: path, before: null, after: "'pending'::text" };
const adoption = { ...target, designChanges: [change], baselineChanges: [{ ...change, before: "'draft'::text" }] };
const original = {
  status: "reviewable", complete: true, applyCapable: false, workspaceId: "shop", workspaceRevision: 2,
  designRevision: 3, baselineRevision: 1, steps: [], conflicts: [], blockingDifferences: [], columnOrderRebuilds: [],
  warnings: [{ code: "compatible_external_changes", message: "Preserved changes" }],
  driftStatus: "compatible", externalChanges: [{ operation: "changed", objectPath: path, summary: "Default changed" }],
  requiresExternalChangeAcknowledgement: true, adoption,
};

let browser;
before(async () => { browser = await chromium.launch(); });
after(async () => { await browser?.close(); });

async function mount(t) {
  const template = await readFile(asset("schemii/web/index.html"), "utf8");
  const body = template.replace(/<script type="module".*?<\/script>|<link rel="(?:module)?preload".*?>/g, "");
  const page = await browser.newPage({ viewport: desktop });
  page.setDefaultTimeout(1500);
  const errors = [];
  page.on("pageerror", error => errors.push(error.message));
  t.after(async () => {
    await page.close();
    assert.deepEqual(errors, []);
  });
  const server = { plan: { ...original }, revision: 3, reviews: [], saves: [], snapshotError: false, workspace: { ...workspace } };
  await page.route("**/*", async route => {
    const request = route.request();
    const url = new URL(request.url()).pathname;
    if (url === "/") return route.fulfill({ body, contentType: "text/html" });
    const match = url.match(/^\/assets\/(common\/)?([\w.-]+)$/);
    if (match) return route.fulfill({ path: asset((match[1] ? "common" : "schemii") + "/web/assets/" + match[2]) });
    if (url === "/api/v1/schemii/workspaces/shop") return route.fulfill({ json: server.workspace });
    if (url === "/api/v1/schemii/workspaces/shop/migration-executions") return route.fulfill({ json: { executions: [] } });
    if (url === "/api/v1/schemii/workspaces/shop/migration-plans") {
      server.reviews.push(request.postDataJSON().expectedDesignRevision);
      if (request.postDataJSON().expectedWorkspaceRevision !== server.workspace.revision) {
        return route.fulfill({ status: 409, json: { error: { code: "workspace_changed", message: "The workspace changed." } } });
      }
      const id = "review" + server.reviews.length;
      return route.fulfill({ status: 201, json: { ...server.plan, id, reviewDigest: id + "-digest",
        designFingerprint: "design" + server.plan.designRevision, catalogFingerprint: "live",
        expiresAt: new Date(Date.now() + 60_000).toISOString() } });
    }
    if (url === "/api/v1/schemii/workspaces/shop/design/snapshot") {
      if (server.snapshotError) return route.fulfill({ status: 503, json: { error: { message: "Snapshot unavailable" } } });
      return route.fulfill({ json: { design: { workspaceId: workspace.id, revision: server.revision, fingerprint: "design" + server.revision } } });
    }
    if (url.endsWith("/adoptions")) {
      server.saves.push({ url, method: request.method(), body: request.postDataJSON() });
      return route.fulfill(await server.save());
    }
    errors.push(url);
    return route.abort();
  });
  await page.goto("https://migration.invalid/");
  const review = await page.evaluateHandle(async workspace => {
    const { initializeUi } = await import("/assets/common/ui.js");
    const { bindWorkspaceFeedback } = await import("/assets/workspace-feedback.js");
    const { api } = await import("/assets/api.js");
    const { createMigrationReviewController } = await import("/assets/migration-review.js");
    initializeUi();
    const feedback = bindWorkspaceFeedback({ signal: new AbortController().signal, requestCloseDialog: () => false });
    const byId = id => document.getElementById(id);
    const dialog = byId("migration-dialog");
    const { createWorkspaceSession } = await import("/assets/workspace-session.js");
    const context = { activeWorkspace: workspace, design: { workspaceId: workspace.id, revision: 3, fingerprint: "design3" }, connections: [{ id: "pg", name: "Store" }] };
    const session = createWorkspaceSession({
      tableEditor: { hasDraft: false },
      api, state: context, signal: new AbortController().signal, commitWorkspaceState: patch => Object.assign(context, patch),
      canvas: { setInteractive() {} }, display: { renderStatus() {} }, layout: { restore() {} }, picker: { remember() {} },
    });
    const review = createMigrationReviewController({
      api, getContext: () => ({ ...context, workspace: context.activeWorkspace }), confirm: feedback.askConfirmation,
      notify: feedback.showToast, notifyError: feedback.errorToast, reloadWorkspace: session.loadActiveDesign,
      elements: {
        dialog, body: byId("migration-review-body"), rebuildHelp: byId("migration-rebuild-help"), status: byId("migration-status"),
        apply: byId("apply-migration-button"), refresh: byId("refresh-migration-button"), resolve: byId("resolve-migration-button"),
      },
    });
    dialog.addEventListener("close", review.close);
    byId("review-migration-button").disabled = false;
    byId("review-migration-button").onclick = review.open;
    return review;
  }, workspace);
  const dialog = page.locator("#migration-dialog");
  const open = page.locator("#review-migration-button");
  const button = name => dialog.getByRole("button", { name, exact: true });
  return { page, dialog, open, server, button, review, ack: dialog.getByRole("checkbox"), adopt: button("Adopt live changes") };
}

test("the exact live changes are visible at both sizes and keyboard dismissal saves nothing", async t => {
  const { page, dialog, open, server, button, ack, adopt } = await mount(t);
  await open.click();
  await expect(adopt).toBeDisabled();
  await expect(dialog).toContainText('Store · orders."West Coast"');
  await expect(dialog).toContainText("No changes will be written to PostgreSQL");
  await expect(dialog).not.toContainText(/up to date|already matches|Preserved changes/);
  await expect(dialog.getByRole("heading", { level: 4 })).toHaveText([path, path]);
  await expect(dialog.locator("article dt")).toHaveText(["Before", "After", "Before", "After"]);
  await expect(dialog.locator("article dd code")).toHaveText([null, change.after, "'draft'::text", change.after].map(v => JSON.stringify(v)));
  await ack.press("Space");
  await expect(adopt).toBeEnabled();
  for (const viewport of [desktop, phone]) {
    await page.setViewportSize(viewport);
    await expect(adopt).toBeInViewport({ ratio: 1 });
    await expect(ack).toBeFocused();
    assert.equal(await dialog.locator(".migration-review-body").evaluate(el => el.scrollWidth > el.clientWidth), false);
    await capture(page, "adoption-" + viewport.width);
  }
  await page.keyboard.press("Escape");
  await expect(open).toBeFocused();
  await open.press("Enter");
  await expect(ack).not.toBeChecked();
  await ack.check();
  const long = { objectPath: "orders." + "a".repeat(90), before: null, after: "null" };
  const nested = { ...change, before: { expression: "<b>" + "x".repeat(240) + "</b>" }, after: false };
  server.plan.adoption = { ...target, designChanges: [], baselineChanges: [long, nested] };
  await button("Refresh review").click();
  await expect(dialog.locator(".migration-adoption dd")).toHaveText([
    "JSON null", '"null"', JSON.stringify(nested.before, null, 2), "false",
  ]);
  await expect(dialog.locator(".migration-adoption b")).toHaveCount(0);
  await expect(dialog).toContainText("No changes.");
  assert.equal(await dialog.locator(".migration-review-body").evaluate(el => el.scrollWidth > el.clientWidth), false);
  await expect(ack).not.toBeChecked();
  await expect(adopt).toBeDisabled();
  await button("Close").click();
  await expect(dialog).toBeHidden();
  await expect(dialog.locator("#migration-review-body")).toBeEmpty();
  assert.deepEqual(server.saves, []);
});

test("a queued close leaves an immediately reopened review intact with fresh consent", async t => {
  const { dialog, open, server, review, ack, adopt } = await mount(t);
  await open.click();
  await ack.check();
  await expect(adopt).toBeEnabled();
  const openAtClose = await dialog.evaluate(node => new Promise(resolve => {
    node.addEventListener("close", () => resolve(node.open), { once: true });
    node.close();
    document.getElementById("review-migration-button").click();
  }));
  assert.equal(openAtClose, true);
  await expect(ack).toBeVisible();
  await expect(ack).not.toBeChecked();
  await expect(adopt).toBeDisabled();
  assert.deepEqual(server.reviews, [3, 3]);
  assert.deepEqual(server.saves, []);

  // Page teardown calls the controller directly while the dialog is still open.
  await review.evaluate(controller => controller.close());
  await expect(dialog.locator("#migration-review-body")).toBeEmpty();
});

test("a concurrent workspace rename requires a fresh review and new consent without replay", async t => {
  const { server, open, button, ack, adopt } = await mount(t);
  await open.click();
  await ack.check();
  server.workspace.name = "Renamed";
  server.plan.workspaceRevision = ++server.workspace.revision;
  server.save = () => ({ status: 409, json: { error: { code: "workspace_changed", message: "The workspace changed." } } });
  await adopt.click();
  await button("Reload design and review").click();
  await expect(ack).toBeVisible();
  await expect(ack).not.toBeChecked();
  await expect(adopt).toBeDisabled();
  assert.equal(server.saves.length, 1);
  assert.equal(server.reviews.length, 2);
});

test("a rejected adoption and a lost snapshot recover through reads without replaying either save", async t => {
  const { page, dialog, server, open, button, ack, adopt } = await mount(t);
  await page.setViewportSize(phone);
  let refuse;
  const failed = new Promise(resolve => { refuse = resolve; });
  server.save = () => failed;
  await open.click();
  await ack.check();
  await adopt.press("Enter");
  await expect(button("Adopting…")).toBeDisabled();
  await expect(button("Refresh review")).toBeDisabled();
  await page.keyboard.press("Escape");
  await expect(dialog).toBeVisible();
  refuse({ status: 409, json: { error: { code: "catalog_changed", message: "The live catalog changed." } } });
  const retry = button("Reload design and review");
  await expect(retry).toBeFocused();
  await expect(dialog.getByRole("alert")).toContainText("The live catalog changed.");
  await expect(adopt).toHaveCount(0);
  await capture(page, "adoption-stale");
  server.revision = server.plan.designRevision = 4;
  await retry.press("Enter");
  await expect(adopt).toBeDisabled();
  await expect(ack).not.toBeChecked();
  server.save = () => {
    server.revision = 5;
    server.snapshotError = true;
    return { status: 201, json: { workspaceId: "shop", planId: "review2", designRevision: 5, baselineRevision: 2,
      catalogFingerprint: "live", designFingerprint: "design5", incorporatedExternalChanges: original.externalChanges } };
  };
  await ack.check();
  await adopt.click();
  await expect(retry).toBeFocused();
  await expect(dialog).toContainText("Live changes adopted");
  await expect(dialog).toContainText("Snapshot unavailable");
  server.snapshotError = false;
  Object.assign(server.plan, { designRevision: 5, baselineRevision: 2, driftStatus: "none", externalChanges: [],
    adoption: null, warnings: [], requiresExternalChangeAcknowledgement: false });
  await retry.click();
  await expect(dialog).toContainText("PostgreSQL is up to date");
  await capture(page, "adoption-saved");
  await expect(button("Apply migration")).toBeDisabled();
  await expect(ack).toHaveCount(0);
  assert.deepEqual(server.reviews, [3, 4, 5]);
  assert.deepEqual(server.saves, [1, 2].map(i => ({
    url: `/api/v1/schemii/migration-plans/review${i}/adoptions`, method: "POST",
    body: { expectedDesignRevision: i + 2, reviewDigest: `review${i}-digest`, confirmExternalChanges: true },
  })));
});

test("access changing after commit clears the review and only retries the read", async t => {
  const { page, server, dialog, open, button, ack, adopt } = await mount(t);
  await page.setViewportSize(phone);
  server.save = () => {
    server.snapshotError = true;
    return { status: 409, json: { error: {
      code: "migration_adoption_committed_reload_required", details: { committed: true },
    } } };
  };
  await open.click();
  await ack.check();
  await adopt.click();
  const reload = button("Reload design and review");
  await expect(reload).toBeFocused();
  await expect(dialog).toContainText("Live changes adopted. Access changed");
  await expect(dialog.getByRole("alert")).toContainText("Could not reload the review");
  await expect(dialog).toContainText("Snapshot unavailable");
  await expect(dialog.locator(".migration-adoption")).toHaveCount(0);
  await expect(adopt).toHaveCount(0);
  await capture(page, "adoption-access");
  server.snapshotError = false;
  server.revision = server.plan.designRevision = 4;
  await reload.press("Enter");
  await expect(adopt).toBeDisabled();
  await expect(ack).not.toBeChecked();
  assert.deepEqual(server.reviews, [3, 4]);
  assert.equal(server.saves.length, 1);
});

test("expiry retires consent and SQL and conflict reviews retain their own actions", async t => {
  const { page, server, dialog, open, button, ack, adopt } = await mount(t);
  await page.clock.install();
  await open.click();
  await ack.check();
  await page.clock.fastForward(61_000);
  await expect(dialog).toContainText("review expired");
  await expect(adopt).toHaveCount(0);
  Object.assign(server.plan, { applyCapable: true, steps: [{ index: 1, operation: "create", objectKind: "table",
    objectPath: "orders", sql: "CREATE TABLE orders (id int);" }] });
  await button("Reload design and review").click();
  const apply = button("Apply migration");
  await expect(ack).toHaveAccessibleName(/Acknowledge compatible external changes/);
  await expect(apply).toBeDisabled();
  await ack.check();
  await apply.click();
  await expect(page.locator("#confirm-message")).toContainText("exact displayed SQL");
  await page.keyboard.press("Escape");
  await expect(apply).toBeFocused();
  Object.assign(server.plan, { status: "blocked", applyCapable: false, steps: [], complete: false,
    conflicts: [{ id: "one", allowedResolutions: ["pull_live", "keep_design"], objectPath: path }] });
  await button("Refresh review").click();
  await dialog.getByRole("radio", { name: /Pull live/ }).check();
  await expect(button("Resolve conflicts")).toBeEnabled();
  await expect(adopt).toHaveCount(0);
  assert.deepEqual(server.saves, []);
});
