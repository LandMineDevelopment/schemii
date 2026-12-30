import assert from "node:assert/strict";
import { test } from "node:test";
import { desktop, editor, expect, phone, table } from "./model-editor-fixture.js";

test("manual and assisted creation, catalog reuse, reopen and delete", async t => {
  const { page, api, $, chooseSource, create } = await editor(t);
  await page.goto("https://model.invalid/schemoo");
  const setup = page.getByRole("button", { name: "Set up model assistant" });
  await expect(setup).toBeVisible();
  await setup.click();
  await expect($(".model-ai-empty h3")).toHaveText("No AI models available");
  await expect($(".ai-model-picker input")).toHaveAttribute("placeholder", "Choose an AI model");
  await expect($(".model-ai-composer textarea")).toHaveAttribute("placeholder", /Set up an AI provider/);
  await page.getByRole("button", { name: "Close assistant" }).click();
  await expect($("#add-table")).toBeDisabled();
  await expect($("#show-model")).toBeDisabled();
  await expect($("#graph-status")).toContainText("Open models");
  api.providers = [{ id: "p", name: "Provider", available: true, models: [{ id: "a", name: "Local", status: "active" }] }];
  await $("#open-models").click();
  await page.getByRole("button", { name: "Create with model assistant" }).click();
  await expect($(".model-ai-composer textarea")).toHaveAttribute("placeholder", /Describe the semantic model/);
  await page.getByRole("button", { name: "Close assistant" }).click();
  await $("#open-models").click();
  await chooseSource();
  const name = $("#model-library input[aria-label='Model name']");
  await name.fill("   ");
  await $(".model-create-form button[type=submit]").click();
  await expect(name).toBeFocused();
  assert.match(await name.evaluate(node => node.validationMessage), /non-space/);
  assert(!api.calls.includes("GET /catalog"));
  await create();
  assert.deepEqual(api.calls.filter(call => /catalog|POST .models$/.test(call)), ["GET /catalog", "POST /models"]);
  await expect($("#target")).toHaveText("Archive · sqlite · Snapshot · main");
  await expect($("#limitations")).toContainText("Snapshot");
  await expect($(".sc-node-detail")).toBeHidden();
  if (process.env.SCHEMII_SCREENSHOTS) await page.screenshot({ path: `${process.env.SCHEMII_SCREENSHOTS}/source.png` });
  await expect($(".sc-field-key")).toContainText("Expose to reports");
  await $("#model-name").focus();
  const gap = await page.evaluate(() => document.querySelector("#model-name").getBoundingClientRect().top -
    document.querySelector(".brand small").getBoundingClientRect().bottom);
  assert(gap >= 5);
  await page.setViewportSize(phone);
  await expect($("#target")).toBeVisible();
  if (process.env.SCHEMII_SCREENSHOTS) await page.screenshot({ path: `${process.env.SCHEMII_SCREENSHOTS}/source-phone.png` });
  await $("#close-inspector").click();
  await $("#draw-connection").click();
  await $(".sc-column").first().click();
  await expect($("#draw-connection")).toHaveText("Cancel");
  await $("#draw-connection").click();
  await expect($("#draw-connection")).toHaveText("Connect");
  await $("#open-models").click();
  await $(".model-option").click();
  await expect($("#model-library")).toBeHidden();
  assert.equal(api.calls.filter(call => call === "GET /catalog").length, 2);
  await $("#show-model").click();
  await $("#delete-model").click();
  await $(".model-deletion .ui-confirmation__submit").click();
  await expect($("#model-library")).toBeVisible();
  await page.keyboard.press("Escape");
  await expect($("#open-models")).toBeFocused();
  await expect($("#inspector")).toBeHidden();
  await expect($("#sources")).toBeEmpty();
  await expect($("#relationship-count")).toBeEmpty();
  await expect($("#add-table")).toBeDisabled();
  await expect($("#graph-status")).toContainText("Open models");
  await page.setViewportSize(desktop);
  await expect($("#target")).toBeEmpty();
  await expect($(".sc-node")).toHaveCount(0);
});

test("Fit keeps cycle paths and labels clear, and a card restores full-size field actions", async t => {
  const tables = ["customers", "orders", "inventory", "publishers", "books", "order_items", "reviews", "stock"].map(
    name => table(name, ["id", "other", "field", "name", "updated"]));
  const columns = tables[1].columns;
  columns[1].dataType = "timestamp with time zone";
  columns[2].dataType = "timestamp without time zone";
  const positions = [[0,342],[0,684],[382,342],[382,684],[764,0],[764,342],[764,684],[1074,0]]
    .map(([x, y], index) => ({ name: tables[index].name, x, y }));
  const relationships = [[1,0], [5,1], [5,4], [6,4], [6,0], [2,4], [4,3]].map(([a,b], index) => ({
    sourceTable: tables[a].name, targetTable: tables[b].name, sourceColumn: index % 2 ? "id" : "other",
    targetColumn: "id", id: "relation-" + index,
  }));
  const { page, api, $, chooseSource, create } = await editor(t, { tables, relationships, positions, mode: "read_write" });
  api.validate = () => ({ status: 422, json: { error: {
    message: "Cycle", details: { cycleEdges: relationships.slice(0, 5).map(edge => edge.id) },
  } } });
  await page.goto("https://model.invalid/schemoo");
  await chooseSource();
  await create();
  await expect($("#target")).toContainText("Working copy");
  await expect($(".legend")).toContainText("Enabled");
  await $("#close-inspector").click();
  for (const viewport of [desktop, phone]) {
    await page.setViewportSize(viewport);
    await $("#fit").click();
    await expect($(".sc-cycle .sc-edge-label")).toHaveCount(5);
    if (process.env.SCHEMII_SCREENSHOTS) await page.screenshot({ path: `${process.env.SCHEMII_SCREENSHOTS}/fit-${viewport.width}.png` });
    const obscured = await page.evaluate(() => {
      const cards = [...document.querySelectorAll(".sc-node")].map(n => n.getBoundingClientRect());
      const visible = [];
      for (const caption of document.querySelectorAll(".sc-cycle .sc-edge-label")) {
        const box = caption.getBoundingClientRect();
        if ([...cards, ...visible].some(other => other.left < box.right && other.right > box.left &&
            other.top < box.bottom && other.bottom > box.top)) return caption.parentNode.getAttribute("aria-label");
        visible.push(box);
      }
      return null;
    });
    assert.equal(obscured, null);
    await expect($(".overview-help")).toBeVisible();
    const card = $('[data-node-id="orders"]');
    await expect(card.locator(".sc-node-fields")).toHaveAttribute("inert", "");
    await card.click();
    await expect($("#zoom-level")).toHaveText("100%");
    await expect(card.locator(".sc-node-fields")).not.toHaveAttribute("inert", "");
    await expect(card.locator(".sc-column-type").nth(1)).toHaveText("timestamptz");
    await expect(card.locator(".sc-column-type").nth(2)).toHaveText("timestamp");
    await expect(card.locator("input").first()).toBeChecked();
  }
});

test("a declined replacement keeps focus and an accepted replacement starts at the visible inspector heading", async t => {
  const names = ["personnel_dim", "org_hier", "org_dim", "certification_dim", "job_slot_fact", "slate_fact",
    "slate_status", "personnel_certification_fact", "personnel_pay_band_class_fact", "pay", "job", "fields"];
  const tables = names.map(name => table(name, ["id", "name"]));
  const { page, $, chooseSource, create } = await editor(t, { tables });
  await page.goto("https://model.invalid/schemoo");
  await chooseSource();
  await create();
  await $("#example").focus();
  page.once("dialog", dialog => dialog.dismiss());
  await page.keyboard.press("Enter");
  await expect($("#example")).toBeFocused();
  page.once("dialog", dialog => dialog.accept());
  await page.keyboard.press("Enter");
  await expect($("#source-count")).toHaveText("15");
  await expect($("#inspector-title")).toBeFocused();
  await expect($("#inspector-title")).toBeInViewport({ ratio: 1 });
});

test("choose one field in a wide source before creating, then reopen without importing additions", async t => {
  const tables = Array.from({ length: 100 }, (_, i) => table(`history_${i}`, ["id"]));
  tables.push(table("line_items", ["id", ...Array.from({ length: 1000 }, (_, i) => "amount_" + i), "sale_total"]));
  const { page, api, $, chooseSource, inspect } = await editor(t, { tables });
  const create = page.getByRole("button", { name: "Create model", exact: true });
  const capture = async (step, width) => {
    if (process.env.SCHEMII_SCREENSHOTS) await page.screenshot({ path: `${process.env.SCHEMII_SCREENSHOTS}/${step}-${width}.png` });
    assert(await $("#model-library").evaluate(el => el.scrollWidth <= el.clientWidth));
    await expect(create).toBeInViewport({ ratio: 1 });
  };
  await page.goto("https://model.invalid/schemoo");
  await chooseSource();
  await inspect();
  await expect(create).toBeDisabled();
  const search = $(".source-selection input[type=search]");
  const open = page.getByRole("button", { name: "Choose fields in line_items" });
  await expect(search).toBeFocused();
  await search.fill("not present");
  await expect($(".source-choices")).toHaveText(/No matching tables/);
  await search.fill("Line");
  await page.getByLabel("All fields in line_items").check();
  await expect($(".source-selection .warning")).toContainText("1,000");
  await expect(create).toBeDisabled();
  await page.getByRole("button", { name: "Clear all" }).click();
  await open.click();
  await search.fill("sale");
  await page.getByLabel("sale_total", { exact: true }).check();
  await expect(create).toBeEnabled();
  for (const viewport of [desktop, phone]) {
    await page.setViewportSize(viewport);
    await capture("fields", viewport.width);
    await page.getByRole("button", { name: "Back", exact: true }).click();
    await expect(open).toBeFocused();
    await expect(search).toHaveValue(/line/i);
    await expect($(".source-selection strong")).toHaveText("1 table · 1 field · 0 connections");
    await search.fill("");
    await expect(open).toBeInViewport({ ratio: 1 });
    await capture("tables", viewport.width);
    await search.fill("line");
    await open.click();
    await search.fill("sale");
    await expect(page.getByLabel("sale_total", { exact: true })).toBeChecked();
  }
  assert(!api.calls.includes("POST /models"));
  const deliver = Promise.withResolvers();
  await page.route("**/schemoo/models", async route => {
    await deliver.promise;
    await route.fallback();
  }, { times: 1 });
  await create.click();
  await expect($("#library-content")).toContainText("Creating model…");
  await page.keyboard.press("Escape");
  await expect($("#model-library")).toBeVisible();
  await expect($("#close-model-library")).toBeDisabled();
  deliver.resolve();
  await expect($("#model-library")).toBeHidden();
  const { definition, explore } = api.models[0];
  assert.deepEqual(definition.nodes.map(n => n.table), ["line_items"]);
  assert.deepEqual(definition.exposedFields, [{ table: "line_items", column: "sale_total", aggregate: "none" }]);
  assert.deepEqual(explore.fields, definition.exposedFields);
  assert.equal(definition.sourceContract, undefined);
  definition.sourceContract = { scope: "model", tables: [{ name: "line_items", columns: [{ name: "id" }, { name: "sale_total" }] }], relationships: [] };
  api.catalog.fingerprint = "another";
  api.catalog.tables.push(table("late", ["id"]));
  await $("#reload-model").click();
  await expect($("#graph-status")).toHaveText("1 object · cycle-free model");
  await expect($("#error")).toBeHidden();
  await expect($("#save-model")).toBeDisabled();
  await expect($(".sc-node")).toHaveCount(1);
  await expect($(".sc-column input:checked")).toHaveCount(1);
  assert.equal(api.calls.filter(key => key === "GET /catalog").length, 2);
});

test("idle, missing sources, denied access, pending and cancelled model opens stay distinct", async t => {
  const { page, api, $, chooseSource, inspect } = await editor(t);
  const graph = $("#graph-status");
  const idle = "Use Open models to choose or create a model.";
  api.catalog.tables = [];
  await page.goto("https://model.invalid/schemoo");
  await expect($("#model-library")).toBeVisible();
  await page.keyboard.press("Escape");
  await expect($("#open-models")).toBeFocused();
  await expect(graph).toHaveText(idle);
  await $("#open-models").click();
  await chooseSource();
  await inspect();
  await expect($("#library-content [role=alert]")).toContainText("No readable tables");
  assert(!api.calls.includes("POST /models"));
  api.connection.actions = [];
  api.models = [{ id: "current", name: "Saved", connectionId: "source", database: "storage-id", namespace: "main", revision: 1 }];
  await page.getByRole("button", { name: "Refresh models" }).click();
  await expect($("#library-content")).toContainText("current access");
  const denied = { status: 403, json: { error: { message: "Access denied" } } };
  const path = "**/api/v1/schemoo/models/current";
  const pending = Promise.withResolvers();
  await page.route(path, async route => {
    await pending.promise;
    await route.fulfill(denied);
  }, { times: 1 });
  await $(".model-option").click();
  await expect(graph).toHaveText("Opening model…");
  await expect($("#library-content")).toContainText("Opening Saved");
  await page.keyboard.press("Escape");
  pending.resolve();
  await expect(graph).toHaveText(idle);
  await expect($("#open-models")).toBeFocused();
  api.connection.actions = ["model_read", "inspect_readable"];
  const release = Promise.withResolvers();
  await page.route(path, async route => {
    await release.promise;
    await route.fulfill(denied);
  });
  await $("#open-models").click();
  await chooseSource();
  const inspectButton = $(".model-create-form button[type=submit]");
  await expect(inspectButton).toBeEnabled();
  await $(".model-option").click();
  await expect(graph).toHaveText("Opening model…");
  await expect(inspectButton).toBeDisabled();
  release.resolve();
  await expect(graph).toContainText("access denied");
  await expect(inspectButton).toBeEnabled();
  await expect($("#library-content [role=alert]")).toHaveText("Access denied");
  await page.keyboard.press("Escape");
  await expect($("#open-models")).toBeFocused();
  await expect($("#save-model")).toBeDisabled();
});

test("replacing a missing source keeps matching fields and saves without obsolete outputs", async t => {
  const { page, api, $, chooseSource, create } = await editor(t, { tables: [table("old", ["price", "id"])] });
  await page.goto("https://model.invalid/schemoo");
  await chooseSource();
  await create();
  api.catalog.tables = [table("new", ["id", "total"])];
  await $("#reload-model").click();
  await expect($("#sources button small")).toHaveText("2 / 0");
  await $(".sc-node-name").click();
  const replacement = page.getByRole("combobox", { name: "Replacement source table" });
  await replacement.click();
  await page.getByRole("option", { name: "new", exact: true }).click();
  await expect($("#error")).toContainText("price");
  const model = api.models[0];
  const path = "**/schemoo/models/current";
  for (const [suffix, key, revision] of [["", "definition", "revision"], ["/explore", "explore", "exploreRevision"]]) {
    await page.route(path + suffix, async route => {
      model[key] = route.request().postDataJSON()[key];
      model[revision]++;
      await route.fulfill({ json: model });
    });
  }
  await $("#save-model").click();
  await expect($("#draft-status")).toContainText("Saved");
  assert.equal(model.definition.nodes[0].table, "new");
  assert.deepEqual(model.definition.exposedFields.map(f => f.column), ["id"]);
  assert.deepEqual(model.explore.fields, []);
});
