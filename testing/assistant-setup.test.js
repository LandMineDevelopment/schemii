import assert from "node:assert/strict";
import { test } from "node:test";
import { chromium, expect } from "@playwright/test";

const assets = "src/schemii/common/web/assets/", prefix = "/assets/common/";
// Discovery can return usable model sources even with no runnable AI provider.
const connections = [
  ["archive", "Archive", "sqlite", "read_only", "snapshot_a"],
  ["notes", "Notes", "sqlite", "read_write", "writable_b"],
  ["books", "Mercury Books", "postgresql", "server", "bookstore"],
].map(([id, name, backend, mode, database]) => ({
  profile: { id, name, backend, ownership: "schemii", revision: 1 },
  mode, database, namespace: mode === "server" ? null : "main", available: true,
  actions: ["inspect_readable", "model_read", "ai_read", ...(mode === "server" ? ["list_namespaces"] : [])],
}));

test("personal Codex setup and first-model source choices", async t => {
  const browser = await chromium.launch();
  t.after(() => browser.close());
  for (const width of [390, 1440]) await t.test(`${width}px`, async t => {
    const page = await browser.newPage({ viewport: { width, height: width === 390 ? 844 : 900 } });
    t.after(() => page.close());
    const calls = [];
    await page.route("**/*", route => {
      const request = route.request();
      const { pathname } = new URL(request.url());
      if (pathname === "/admin") return route.fulfill({ contentType: "text/html", body: `
        <link rel="stylesheet" href="/assets/common/ui.css">
        <link rel="stylesheet" href="/assets/common/model-assistant.css">
        <button id="assistant">Open model assistant</button>` });
      if (pathname === "/ai-prototype") return route.fulfill({ path: assets + "pi-prototype.html" });
      if (pathname.startsWith(prefix)) return route.fulfill({ path: assets + pathname.slice(prefix.length) });
      if (pathname.startsWith("/api/v1/ai/prototype/")) {
        calls.push([request.method(), pathname]);
        if (calls.length === 1) {
          const error = { message: "Connection check unavailable. Try again." };
          return route.fulfill({ status: 503, json: width === 390 ? error : { error } });
        }
        const credentials = width === 390 ? [] : [{ provider_id: "openai", credential_id: "openai", connected: true }];
        if (calls.length === 3) credentials.push({ provider_id: "openai-codex", credential_id: "codex-prototype", connected: true });
        return route.fulfill({ json: { credentials } });
      }
      if (pathname.endsWith("/ai/settings")) return route.fulfill({ json: {
        actions: [{ id: "tables", label: "Tables" }], modes: { tables: "automatic" },
      } });
      if (pathname.startsWith("/api/")) return route.fulfill({ json: { connections, providers: [], chats: [] } });
      return route.abort();
    });

    await page.goto("https://assistant.invalid/admin#ai");
    await page.evaluate(async () => {
      const { providerPanels } = await import("/assets/common/admin-providers.js");
      document.body.append(providerPanels(new AbortController().signal, { pending() {}, async read() { return {}; } }));
    });
    await page.getByRole("link", { name: "Set up personal Codex" }).click();
    const status = page.locator("#status"), retry = page.locator("#retry"), connect = page.locator("#connect");
    await expect(status).toContainText("Couldn’t confirm your Codex connection");
    await expect(status).toContainText("Connection check unavailable");
    await expect(status).toHaveCSS("border-left-style", "solid");
    await expect(page.locator("#back")).toHaveAttribute("href", "/admin#ai");
    await expect(page.locator("main")).toContainText("Pi runs the chat assistants");
    await expect(connect).toBeHidden();
    await expect(retry).toBeInViewport({ ratio: 1 });
    assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth));
    await retry.click();
    await expect(status).toHaveText("No personal Codex account connected.");
    await expect(status).toHaveCSS("border-left-style", "none");
    await expect(page.locator("#disconnect")).toBeHidden();
    await expect(connect).toBeFocused();
    await expect(retry).toBeHidden();
    await page.reload();
    await expect(status).toContainText("Personal Codex connected.");
    await expect(page.locator("#disconnect")).toBeVisible();
    assert.deepEqual(calls, Array(3).fill(["GET", "/api/v1/ai/prototype/credentials"]));

    await page.locator("#back").click();
    await page.evaluate(async () => {
      const { createModelAssistant } = await import("/assets/common/model-assistant.js");
      createModelAssistant({ trigger: document.getElementById("assistant"), getModelId: () => null });
    });
    await page.locator("#assistant").click();
    const source = page.getByRole("combobox", { name: /source connection/i });
    for (const [id, label] of [
      ["archive", "Archive · sqlite · Snapshot · main"],
      ["notes", "Notes · sqlite · Working copy · main"],
      ["books", "Mercury Books · postgresql · bookstore"],
    ]) {
      await source.selectOption(id);
      await expect(source.locator("option:checked")).toHaveText(label);
      await expect(source).toBeInViewport();
      await expect(page.locator(".model-ai-status")).toHaveText("Setup needed");
      await expect(page.locator(".model-ai-disclosure")).toContainText("No AI models available");
      await expect(page.locator(".model-ai-disclosure")).not.toContainText(/automatic/i);
      await expect(page.getByRole("button", { name: "Send", exact: true })).toBeDisabled();
    }
  });
});
