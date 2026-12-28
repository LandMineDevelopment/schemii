import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";
import { chromium, expect as check } from "@playwright/test";

const expect = check.configure({ timeout: 1500 });
const phone = { width: 390, height: 844 }, desktop = { width: 1440, height: 900 };
const assets = {
  "/assets/common/": "common/web/assets/", "/assets/": "schemii/web/assets/",
  "/schemoo-assets/": "schemoo/web/", "/schemer-assets/": "schemer/web/",
};

// Load the real product markup, styles and assistant modules without starting
// application services. Keep every request inside this empty-provider fixture.
async function mount(page, product) {
  const html = readFileSync(`src/schemii/${product}/web/index.html`, "utf8")
    .replace(/<script type="module"[^>]*><\/script>|<link rel="(?:module)?preload"[^>]*>/g, "");
  await page.route("**/*", route => {
    const path = new URL(route.request().url()).pathname;
    if (path === "/") return route.fulfill({ contentType: "text/html", body: html });
    if (path.startsWith("/api/")) return route.fulfill({ json: { providers: [], chats: [] } });
    const prefix = Object.keys(assets).find(key => path.startsWith(key));
    if (!prefix) return route.abort();
    return route.fulfill({ path: "src/schemii/" + assets[prefix] + path.slice(prefix.length) });
  });
  await page.goto("https://assistant.invalid/?workspace=test");
  await page.evaluate(async product => {
    const byId = id => document.getElementById(id);
    const { initializeUi, createIconButton } = await import("/assets/common/ui.js");
    const { installProductNavigation } = await import("/assets/common/product-navigation.js");
    initializeUi();
    installProductNavigation(byId("product-navigation"), {
      account: { user: { username: "test" }, capabilities: [] },
    });
    if (product === "schemii") {
      await import("/assets/ai-assistant.js");
      const views = document.querySelector('[data-layer="views"]');
      views.onclick = () => views.setAttribute("aria-pressed", "true");
      const { bindToolScrolling } = await import("/assets/workspace-toolbar.js");
      bindToolScrolling(byId("tool-rail"), byId("previous-tools"), byId("next-tools"));
      const { createTableBrowser } = await import("/assets/workspace-browser.js");
      createTableBrowser({
        root: byId("table-browser"), panel: byId("tables-workspace"),
        toggle: byId("toggle-table-browser"), summary: document.createElement("span"),
      }).setCatalog({ tables: [{ name: "books", columns: [] }], relationships: [] }, "test");
      return;
    }
    const { createProductAssistant, createModelAssistant } = await import("/assets/common/model-assistant.js");
    if (product === "schemoo") {
      const { helpButton } = await import("/schemoo-assets/help.js");
      document.querySelector(".top-actions").prepend(helpButton("overview"));
      byId("model-name").disabled = false;
      byId("model-name").value = "People";
      const trigger = createIconButton({ icon: "assistant", label: "Open model assistant" });
      trigger.id = "ai-assistant-button";
      document.querySelector(".toolbar .tools").append(trigger);
      createModelAssistant({ trigger, getModelId: () => "test" });
    } else {
      const trigger = byId("ai-assistant-button");
      trigger.disabled = false;
      createProductAssistant({ trigger, getSubjectId: () => "test", api: "/api/v1/schemer/ai",
        title: "Dashboard assistant", productLabel: "Schemer", subjectLabel: "dashboard",
        subjectKey: "dashboardId", subjectQueryKey: "dashboard_id" });
    }
  }, product);
}

test("full-width assistants own the keyboard and release it on resize or close", async t => {
  const browser = await chromium.launch();
  t.after(() => browser.close());
  for (const product of ["schemii", "schemoo", "schemer"]) await t.test(product, async t => {
    const page = await browser.newPage({ viewport: phone });
    t.after(() => page.close());
    page.setDefaultTimeout(1500);
    await mount(page, product);
    const panel = page.locator("#ai-assistant, #model-ai");
    const trigger = page.locator("#ai-assistant-button");
    const setup = panel.getByRole("button", { name: "Open settings" });
    const apps = page.locator(".ui-product-navigation");
    const settings = page.locator(".ai-settings-dialog:modal, .model-ai-dialog:modal");
    const press = key => page.keyboard.press(key);
    await trigger.click();
    await expect(setup).toBeFocused();
    const model = panel.getByRole("combobox", { name: /model/i });
    await model.focus();
    await expect(model).toHaveAttribute("aria-expanded", "true");
    await press("Escape");
    await expect(model).toHaveAttribute("aria-expanded", "false");
    await setup.click();
    await settings.waitFor();
    await press("Escape");
    await expect(setup).toBeFocused();
    await press("/");
    await expect(setup).toBeFocused();
    for (const key of ["Tab", "Shift+Tab"]) {
      for (let step = 0; step < 12; step++) {
        await press(key);
        assert.ok(await panel.evaluate(node => node.contains(document.activeElement)), `${key} ${step + 1}`);
      }
    }
    await setup.focus();
    for (let i = 0; i < (product === "schemer" ? 4 : 3); i++) await press("Tab");
    if (product === "schemoo") {
      await press("End");
      await page.keyboard.type(" Z");
      await expect(page.locator("#model-name")).toHaveValue("People");
      await expect(page.locator(".ui-tooltip.visible", { hasText: "Building and exploring a model" })).toHaveCount(0);
    } else {
      await press("Enter");
      assert.equal(await apps.evaluate(node => node.open), false);
      if (product === "schemii") await expect(page.locator('[data-layer="views"]')).toHaveAttribute("aria-pressed", "false");
    }
    if (product === "schemer") {
      await expect(trigger).toBeFocused();
      await trigger.click();
      await expect(setup).toBeFocused();
      await setup.click();
    }
    await settings.waitFor();
    await page.setViewportSize(desktop);
    await expect(settings.locator(":focus")).toHaveCount(1);
    await press("Escape");
    await page.locator("dialog[open]:not(:modal)").waitFor();
    if (product === "schemii") {
      await page.locator('[data-layer="tables"]').focus();
      await press("/");
      await expect(page.locator("#table-search")).toBeFocused();
    }
    await apps.locator("summary").focus();
    await expect(apps.locator("summary")).toBeFocused();
    await press("Enter");
    await expect(apps).toHaveJSProperty("open", true);
    await page.setViewportSize(phone);
    await expect(apps).toHaveJSProperty("open", false);
    await expect(panel.locator(":focus")).toHaveCount(1);
    await page.setViewportSize(desktop);
    await setup.click();
    await settings.waitFor();
    await press("Escape");
    await expect(setup).toBeFocused();
    await page.setViewportSize(phone);
    if (product === "schemii") {
      await page.locator("#tool-rail").evaluate(node => node.scrollLeft = 0);
      await expect(trigger).not.toBeInViewport();
    }
    await panel.getByRole("button", { name: "Close assistant", exact: true }).click();
    await expect(trigger).toBeFocused();
    await expect(trigger).toBeInViewport({ ratio: 1 });
    await press("Enter");
    await expect(setup).toBeFocused();
    await press("Escape");
    await expect(trigger).toBeFocused();
    await expect(trigger).toHaveAttribute("aria-expanded", "false");
  });
});
