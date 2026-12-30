import assert from "node:assert/strict";
import { test } from "node:test";
import { desktop, editor, expect, phone } from "./model-editor-fixture.js";

test("one model source picker identifies engines, filters unsupported sources and opens the exact server revision", async t => {
  const { page, api, $ } = await editor(t);
  const server = id => ({
    ...api.connection, mode: "server", namespace: null, database: "sales",
    profile: { ...api.connection.profile, backend: "postgresql", id, database: "sales", username: "reader" },
    actions: ["model_read", "inspect_readable", "list_namespaces"],
  });
  const copy = { ...api.connection, mode: "read_write", profile: { ...api.connection.profile, id: "copy" } };
  const extra = { ...api.connection, generation: "9223372036854775807", namespace: "warehouse",
    profile: { ...api.connection.profile, id: "other", backend: "sample_engine" } };
  const denied = { ...server("denied"), actions: ["list_namespaces"] };
  const offline = { ...server("offline"), available: false };
  api.models.push({ id: "saved", name: "Saved model", connectionId: "offline", database: "sales", namespace: "books", revision: 1 });
  const connections = [api.connection, server("east"), server("west"), copy, extra, denied, offline];
  await page.route("**/connections/discovery?product=schemoo", route => route.fulfill({ json: { connections } }));
  await page.route("**/connections/west/namespaces?product=schemoo", route => route.fulfill({ json: {
    connectionId: "west", connectionRevision: 2, namespaces: [{ name: "books", system: false }],
  } }));
  await page.goto("https://model.invalid/schemoo");
  await expect($(".model-option")).toContainText("Archive · postgresql · sales · books · revision 1 · Unavailable");
  const select = page.getByRole("combobox", { name: "Source connection" });
  await select.focus();
  const choices = page.getByRole("option");
  await expect(choices.locator("strong")).toHaveText([
    "Choose connection", "Archive · sqlite · Snapshot · main",
    "Archive · postgresql · sales · reader · east", "Archive · postgresql · sales · reader · west",
    "Archive · sqlite · Working copy · main", "Archive · sample_engine · Snapshot · warehouse · Generation 9223372036854775807",
  ]);
  for (const viewport of [desktop, phone]) {
    await page.setViewportSize(viewport);
    const menu = page.getByRole("listbox", { name: "Source connection options" });
    await expect(menu).toBeInViewport({ ratio: 1 });
    assert(await menu.evaluate(el => el.scrollWidth <= el.clientWidth));
    if (process.env.SCHEMII_SCREENSHOTS) await page.screenshot({ path: `${process.env.SCHEMII_SCREENSHOTS}/model-sources-${viewport.width}.png` });
  }
  await select.fill("west");
  await select.press("Enter");
  await expect(page.getByRole("combobox", { name: "Source schema" })).toBeVisible();
  await select.fill("sample_engine");
  await select.press("Enter");
  await expect($(".model-create-form")).toContainText("Schema · warehouse");
  await expect(page.getByRole("combobox", { name: "Source schema" })).toHaveCount(0);
});
