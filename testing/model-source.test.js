import assert from "node:assert/strict";
import { test } from "node:test";
import { labeledSources, sourceLabel } from "../src/schemii/common/web/assets/model-source.js";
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
  await expect($(".model-option")).toContainText("Archive · postgresql · sales · reader · offline · books · revision 1 · Unavailable");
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

test("saved models and confirmation retain source identity after schema selection", async t => {
  const { page, api, $ } = await editor(t);
  const connections = ["east", "west"].map(id => ({
    ...api.connection, mode: "server", namespace: null, database: "sales",
    profile: { ...api.connection.profile, id, name: "Warehouse", backend: "postgresql", host: id + ".example", port: 5432 },
    actions: ["model_read", "inspect_readable", "list_namespaces"],
  }));
  api.models.push(...connections.map(({ profile }, i) => ({
    id: i ? "other" : "current", name: "Revenue", connectionId: profile.id, database: "sales", namespace: "books", revision: 1,
  })));
  await page.route("**/connections/discovery?product=schemoo", route => route.fulfill({ json: { connections } }));
  await page.goto("https://model.invalid/schemoo");
  for (const [i, host] of ["east", "west"].entries()) {
    const row = $(".model-list-row").nth(i);
    const label = `Warehouse · postgresql · ${host}.example:5432 · sales · books`;
    await expect(row.locator(".model-option small")).toHaveText(label + " · revision 1");
    await expect(row.locator(".model-option-copy")).toHaveAccessibleName("Duplicate model Revenue, " + label);
    await expect(row.locator(".model-option-delete")).toHaveAccessibleName("Delete model Revenue, " + label);
  }
  for (const viewport of [desktop, phone]) {
    await page.setViewportSize(viewport);
    await $(".model-option-delete").first().click();
    const prompt = $(".model-deletion");
    await expect(prompt).toContainText("Warehouse · postgresql · east.example:5432 · sales · books");
    await expect(prompt.locator(".ui-confirmation__submit")).toBeEnabled();
    assert(await prompt.evaluate(node => node.scrollWidth <= node.clientWidth));
    if (process.env.SCHEMII_SCREENSHOTS) {
      const path = `${process.env.SCHEMII_SCREENSHOTS}/confirm-model-${viewport.width}.png`;
      const first = await page.screenshot({ path, animations: "disabled" });
      assert(first.equals(await page.screenshot({ animations: "disabled" })));
    }
    await prompt.getByRole("button", { name: "Cancel" }).click();
    await expect(prompt).toHaveCount(0);
  }
  assert(!api.calls.some(call => call.startsWith("DELETE")));
  const masked = connections.map(s => ({ ...s, profile: { ...s.profile, host: "db://secret@private" } }));
  assert.deepEqual(labeledSources(masked).map(s => sourceLabel(s, api.models[0])), [
    "Warehouse · postgresql · sales · east · books", "Warehouse · postgresql · sales · west · books",
  ]);
});

test("assisted creation uses the same labeled choices within its own grants", async t => {
  const { page, api, $ } = await editor(t);
  const base = api.connection;
  const actions = [...base.actions, "ai_read"];
  const allowed = id => ({ ...base, actions, profile: { ...base.profile, id, backend: "sample_engine" } });
  const connections = [base, allowed("east"), allowed("west"), { ...allowed("offline"), available: false }];
  await page.route("**/connections/discovery?product=schemoo", route => route.fulfill({ json: { connections } }));
  api.providers = [{ id: "p", name: "Provider", available: true, models: [{ id: "a", name: "Local", status: "active" }] }];
  await page.goto("https://model.invalid/schemoo");
  await page.getByRole("button", { name: "Create with model assistant" }).click();
  const source = page.getByLabel("Source connection for the first model");
  await expect(source.locator("option")).toHaveText([
    "Choose connection", "Archive · sample_engine · Snapshot · main · east",
    "Archive · sample_engine · Snapshot · main · west",
  ]);
  await source.selectOption("west");
  await expect(source).toHaveValue("west");
  await page.getByRole("button", { name: "Close assistant" }).click();
  await $("#open-models").click();
  connections.splice(1);
  await page.getByRole("button", { name: "Create with model assistant" }).click();
  await expect(source.locator("option")).toHaveText(["No connections with model and AI access"]);
  await expect(source).toHaveValue("");
});
