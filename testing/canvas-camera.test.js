import assert from "node:assert/strict";
import { test } from "node:test";
import { component, expect } from "./design-browser.js";
import { readWorkspacePreferences } from "../src/schemii/schemii/web/assets/workspace-navigation.js";

const desktop = { width: 1440, height: 900 };
const phone = { width: 390, height: 844 };
const workspace = { id: "ws_" + "a".repeat(32), name: "Bookstore", revision: 1 };

async function workspacePage(t) {
  const { page, errors } = await component(t, desktop);
  const fields = {
    customers: ["id", "name"],
    orders: ["id", "customer_id", "status", "ordered_at", "shipped_at"],
    inventory: Array.from({ length: 40 }, (_, i) => "stock_" + i),
  };
  const tables = Object.entries(fields).map(([name, columns], i) => ({
    name, id: "t" + i, keys: [], checks: [], indexes: [],
    columns: columns.map(column => ({ id: name + column, name: column, dataType: "integer", nullable: true })),
  }));
  const objects = tables.map(({ id }, i) => ({ layer: "tables", objectId: id, x: 100 + i * 380, y: i ? 780 : 100 }));
  const responses = {
    "/session": {},
    "/readiness": { ready: true, persistence: "local" },
    "/connections/discovery": { connections: [] },
    "/schemii/workspaces": { workspaces: [workspace] },
    [`/schemii/workspaces/${workspace.id}/design/snapshot`]: {
      design: { workspaceId: workspace.id, revision: 1, content: { tables, relationships: [], views: [], functions: [] } },
      layout: { revision: 1, content: { objects } }, history: {},
    },
  };
  const writes = [];
  await page.route("**/api/v1/**", route => {
    const request = route.request();
    const path = new URL(request.url()).pathname.slice("/api/v1".length);
    if (request.method() !== "GET") writes.push(path);
    return responses[path] ? route.fulfill({ json: responses[path] }) : route.abort();
  });
  await page.evaluate(id => history.replaceState(null, "", "?workspace=" + id), workspace.id);
  const start = async () => {
    await page.evaluate(async () => { await import("/assets/app.js"); });
    await expect(page.locator("#fit-button")).toBeEnabled();
    const positions = await page.locator("#tables-layer .table-card").evaluateAll(cards =>
      cards.map(card => [card.dataset.tableId, card.offsetLeft, card.offsetTop]));
    assert.deepEqual(positions, objects.map(({ objectId, x, y }) => [objectId, x, y]));
    assert.deepEqual(errors, []);
    assert.deepEqual(writes, []);
  };
  await start();
  // Resize between documents to test a saved camera independently of live resize.
  async function reopen(viewport, clear = false) {
    await page.reload();
    if (viewport) await page.setViewportSize(viewport);
    if (clear) await page.evaluate(() => localStorage.clear());
    await start();
  }
  return { page, reopen };
}

async function capture(page, phase) {
  await page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))));
  const bounds = await page.locator("#tables-layer .table-card.selected").evaluate(card => {
    const rect = card.getBoundingClientRect();
    const host = document.getElementById("canvas").getBoundingClientRect();
    const inspector = document.getElementById("inspector");
    const expanded = inspector.dataset.uiDockState === "expanded";
    const mobile = matchMedia("(max-width: 680px)").matches;
    return {
      name: card.dataset.tableName, left: rect.left - host.left, top: rect.top - host.top,
      right: host.right - rect.right - (expanded && !mobile ? inspector.offsetWidth : 0),
      bottom: host.bottom - rect.bottom - (expanded && mobile ? inspector.offsetHeight : 0),
      view: document.getElementById("canvas-stage").style.transform,
    };
  });
  if (process.env.SCHEMII_SCREENSHOTS) {
    console.log(phase, bounds);
    await page.screenshot({
      path: `${process.env.SCHEMII_SCREENSHOTS}/${phase}-${page.viewportSize().width}.png`, animations: "disabled",
    });
  }
  return bounds;
}

function inView(bounds) {
  assert.equal(bounds.name, "orders");
  const { left, top, right, bottom } = bounds;
  assert.ok(Math.min(left, top, right, bottom) >= 0, JSON.stringify(bounds));
}

test("Locate orders, dismiss the inspector and reopen across desktop and phone sizes", async t => {
  const { page, reopen } = await workspacePage(t);
  await page.getByRole("button", { name: "Locate orders" }).click();
  await page.locator("#table-inspector-close").click();
  inView(await capture(page, "located"));
  await page.setViewportSize(phone);
  const narrow = await capture(page, "narrow");
  await reopen();
  await expect(page.locator("#inspector")).toHaveAttribute("data-ui-dock-state", "dismissed");
  inView(await capture(page, "reopened"));
  inView(narrow);
  await reopen(desktop);
  inView(await capture(page, "returned"));
  await expect(page.locator("#zoom-output")).toHaveText("100%");
});

test("Retry catalog restores the selected table when reopening on a phone", async t => {
  const { page } = await workspacePage(t);
  await page.getByRole("button", { name: "Locate orders" }).click();
  await page.locator("#table-inspector-close").click();
  await page.reload();
  await page.setViewportSize(phone);
  await page.route("**/design/snapshot", route => route.fulfill({
    status: 503, json: { error: { message: "Temporary failure" } },
  }), { times: 1 });
  await page.evaluate(async () => { await import("/assets/app.js"); });
  await page.getByRole("button", { name: "Retry catalog" }).click();
  await expect(page.locator("#fit-button")).toBeEnabled();
  inView(await capture(page, "retried"));
});

test("widening the viewport preserves an intentional bottom crop", async t => {
  const { page } = await workspacePage(t);
  await page.getByRole("button", { name: "Locate orders" }).click();
  await page.locator("#table-inspector-close").click();
  await page.setViewportSize(phone);
  inView(await capture(page, "before-pan"));
  for (let step = 0; step < 4; step++) await page.locator("#canvas").press("ArrowUp");
  const cropped = await capture(page, "bottom-crop");
  assert.ok(cropped.top > 0 && cropped.bottom < 0);
  await page.setViewportSize({ ...phone, width: 410 });
  assert.equal((await capture(page, "wider")).view, cropped.view);
});

test("a deliberate crop behind the inspector survives resize and reopen", async t => {
  const { page, reopen } = await workspacePage(t);
  await page.getByRole("button", { name: "Locate orders" }).click();
  await reopen(phone);
  inView(await capture(page, "open-inspector"));
  await page.locator("#canvas").press("ArrowUp");
  const cropped = await capture(page, "behind-inspector");
  assert.ok(cropped.top > 0 && cropped.bottom < 0);
  await page.setViewportSize({ ...phone, width: 410 });
  assert.equal((await capture(page, "wider-inspector")).view, cropped.view);
  await reopen(phone);
  assert.equal((await capture(page, "restored-inspector")).view, cropped.view);
});

test("same-size reopening preserves a deliberate pan and zoom, even with a cropped selection", async t => {
  const { page, reopen } = await workspacePage(t);
  await page.getByRole("button", { name: "Locate orders" }).click();
  await page.locator("#table-inspector-close").click();
  await reopen(phone);
  inView(await capture(page, "cold"));
  await page.locator("#zoom-in-button").click();
  await page.locator("#canvas").press("ArrowLeft");
  const panned = await capture(page, "manual");
  assert.ok(panned.right < 0);
  await reopen();
  assert.deepEqual(await capture(page, "preserved"), panned);
  await expect(page.locator("#zoom-output")).toHaveText("110%");
  await expect(page.locator(".table-card.selected")).not.toBeFocused();
  await page.setViewportSize({ ...phone, height: 800 });
  assert.equal((await capture(page, "shorter")).view, panned.view);
});

test("a linked selection respects the restored inspector and works without a stored camera", async t => {
  const { page, reopen } = await workspacePage(t);
  await page.getByRole("button", { name: "Locate orders" }).click();
  await reopen(phone);
  inView(await capture(page, "expanded"));
  await reopen(desktop, true);
  inView(await capture(page, "no-camera"));
  await expect(page.locator(".table-card.selected")).not.toBeFocused();
});

test("a magnified card loses only the zoom needed to fit its width", async t => {
  const { page, reopen } = await workspacePage(t);
  await page.getByRole("button", { name: "Locate orders" }).click();
  await page.locator("#table-inspector-close").click();
  await page.locator("#zoom-in-button").click({ clickCount: 3 });
  await expect(page.locator("#zoom-output")).toHaveText("130%");
  await reopen(phone);
  inView(await capture(page, "magnified"));
  await expect(page.locator("#zoom-output")).toHaveText("121%");
});

test("an oversized table keeps a readable header on resize and stays put after navigating away", async t => {
  const { page, reopen } = await workspacePage(t);
  await page.getByRole("button", { name: "Locate inventory" }).click();
  await page.locator("#table-inspector-close").click();
  await reopen(phone);
  const { left, top, right, bottom } = await capture(page, "tall");
  assert.ok(left >= 0 && right >= 0 && top >= 0 && top <= 16 && bottom < 0);
  await expect(page.locator("#zoom-output")).toHaveText("100%");
  await page.locator("#canvas").press("ArrowDown");
  const scrolled = await capture(page, "scrolled");
  assert.ok(scrolled.top < 0);
  await page.setViewportSize(desktop);
  assert.equal((await capture(page, "still-scrolled")).view, scrolled.view);
});

test("optional camera dimensions are validated as a pair without losing legacy pan and zoom", () => {
  const camera = { x: 23, y: -120, zoom: 1.4 };
  for (const dimensions of [{}, { width: 0, height: 600 }, { width: "390", height: 500 }, { width: 900, height: -1 }]) {
    const storage = { getItem: () => JSON.stringify({ camera: { ...camera, ...dimensions } }) };
    assert.deepEqual(readWorkspacePreferences(storage, workspace.id), { camera });
  }
});
