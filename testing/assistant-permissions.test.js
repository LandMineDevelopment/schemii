import assert from "node:assert/strict";
import { mkdirSync, readFileSync } from "node:fs";
import { test } from "node:test";
import { chromium, expect as check } from "@playwright/test";
import { renderPermissionSummary } from "#common/ai-permissions.js";

const expect = check.configure({ timeout: 1800 });
const assets = {
  "/assets/common/": "common/web/assets/", "/assets/": "schemii/web/assets/",
  "/schemoo-assets/": "schemoo/web/", "/schemer-assets/": "schemer/web/",
};
const labels = {
  schemii: ["Read workspace", "Inspect catalog", "Create table", "Add column", "Edit relationship", "Review migration", "Apply migration", "Drop table"],
  schemoo: ["List available sources", "List source schemas", "Inspect source catalog", "List semantic models", "Save model layout", "Save exploration", "Run model preview", "Delete model"],
  schemer: ["List available dashboards", "Read dashboard", "Plan saved tile", "Analyze tile rows", "Inspect contributing rows", "Browse exposed filter values", "Edit dashboard"],
};
const descriptions = {
  schemii: ["Read the saved workspace design and its revision.", "Inspect table and column metadata in the connected database.", "Add a table to the saved design for review."],
  schemoo: ["List visible source IDs, names and databases without credentials or network details.", "Share visible non-system schema names on the selected source. This does not read tables or rows.", "Inspect the selected source’s table and column metadata."],
  schemer: ["List dashboard IDs and names currently available to this user.", "Read the selected dashboard and, for its author, usable field metadata.", "Inspect a selected tile’s compiled read query without running it."],
};

function fixture(product) {
  const actions = labels[product].map((label, index) => ({
    id: String(index), label, group: index < 2 ? "Overview" : "Actions", description: descriptions[product][index],
  }));
  const modes = Object.fromEntries(actions.map(({ id }, i) => [id, i < 2 ? "automatic" : i === 7 ? "disabled" : "ask"]));
  const settings = product === "schemii"
    ? { permissionActions: actions, defaultCapabilities: { actionModes: modes } } : { actions, modes };
  const chat = {
    id: "saved", revision: 1, status: "idle", providerId: "openai", messages: [],
    ...product === "schemii" ? { workspaceId: "test", modelId: "analyst", capabilities: settings.defaultCapabilities }
      : { [product === "schemoo" ? "modelId" : "dashboardId"]: "test", aiModelId: "analyst", modes },
  };
  if (product === "schemer") chat.availableActions = actions.slice(0, -1).map(action => action.id);
  const state = { status: "setup", saved: false, writes: [], errors: [], modes };
  function response(path) {
    if (path.endsWith("/settings")) return settings;
    if (path.endsWith("/chats")) return { chats: state.saved ? [chat] : [] };
    if (path.endsWith("/chats/saved")) return chat;
    if (path.endsWith("/preferences")) return product === "schemii" ? { chat, settings } : chat;
    if (path.endsWith("/activity")) return { status: "idle", events: [], messages: [], operations: [], proposals: [], nextSequence: 1 };
    if (path.endsWith("/status")) {
      const connected = state.status !== "setup";
      return { healthy: state.status !== "offline", enabled: state.status !== "disabled", providers: [
        { id: "openai", name: "OpenAI", available: connected, authenticated: connected,
          privacy: "Only share approved data.", models: [{ id: state.status === "changed" ? "other" : "analyst", name: "Analyst", status: "active" }] },
        { id: "openai-codex", name: "Personal Codex" },
        { id: "instance-codex", name: "Shared Codex" },
        { id: "opencode", name: "OpenCode Zen" },
      ] };
    }
    return {};
  }
  return { state, response };
}

// Route the real product shells and assistant modules locally. No account,
// application stack or AI provider is used.
async function mount(page, product) {
  const { state, response } = fixture(product);
  const html = readFileSync(`src/schemii/${product}/web/index.html`, "utf8")
    .replace(/<script type="module"[^>]*><\/script>|<link rel="(?:module)?preload"[^>]*>/g, "");
  page.on("pageerror", error => state.errors.push(error.message));
  await page.route("**/*", route => {
    const request = route.request(), path = new URL(request.url()).pathname;
    if (request.method() !== "GET") state.writes.push({ method: request.method(), path, body: request.postDataJSON() });
    if (path === "/") return route.fulfill({ contentType: "text/html", body: html });
    if (path.startsWith("/api/")) return route.fulfill({ json: response(path) });
    const prefix = Object.keys(assets).find(key => path.startsWith(key));
    if (!prefix) return route.abort();
    return route.fulfill({ path: "src/schemii/" + assets[prefix] + path.slice(prefix.length) });
  });
  await page.goto("https://assistant.invalid/?workspace=test");
  await page.evaluate(async product => {
    const { initializeUi, createIconButton } = await import("/assets/common/ui.js");
    initializeUi();
    if (product === "schemii") {
      (await import("/assets/ai-assistant.js")).mountAssistant();
      return;
    }
    const { createProductAssistant, createModelAssistant } = await import("/assets/common/model-assistant.js");
    if (product === "schemoo") {
      const trigger = createIconButton({ icon: "assistant", label: "Open model assistant" });
      trigger.id = "ai-assistant-button";
      document.querySelector(".toolbar .tools").append(trigger);
      createModelAssistant({ trigger, getModelId: () => "test" });
    } else {
      const trigger = document.getElementById("ai-assistant-button");
      trigger.disabled = false;
      createProductAssistant({ trigger, getSubjectId: () => "test", api: "/api/v1/schemer/ai",
        title: "Dashboard assistant", productLabel: "Schemer", subjectLabel: "dashboard",
        subjectKey: "dashboardId", subjectQueryKey: "dashboard_id", emptyTitle: "Explore this dashboard",
        emptyDescription: "Use chat for a fresh query or a dashboard change.",
        examplePrompts: ["Explain this dashboard and its tiles.", "Run a fresh query and explain the current results."],
        getAvailableActions: actions => actions.map(action => action.id),
        permissionScopeNote: "Your dashboard access determines which actions appear here. Assistant settings cannot grant author, export, or drill rights.",
      });
    }
  }, product);
  return state;
}

async function exercise(page, product, width) {
  page.setDefaultTimeout(1800);
  const state = await mount(page, product);
  const trigger = page.locator("#ai-assistant-button");
  const panel = page.locator("#ai-assistant, #model-ai");
  const permissions = panel.locator(".ai-permissions-summary, .model-ai-permissions-summary");
  const settings = panel.getByRole("button", { name: "Assistant settings", exact: true });
  const status = panel.locator(".ai-status-pill, .model-ai-status");
  const disclosure = panel.locator("#ai-assistant-disclosure, .model-ai-disclosure");
  const send = panel.locator("button[type=submit]");
  const dialog = page.locator(".ai-settings-dialog:modal, .model-ai-dialog:modal");
  const body = dialog.locator(".ai-settings-body, .model-ai-settings");
  const heading = dialog.getByRole("heading", { name: "Action permissions" });
  const first = dialog.locator(".permission-row select").first();
  const count = product === "schemer" ? "7 of 7 actions configured" : "7 of 8 actions configured";
  const capture = async name => {
    const directory = process.env.SCHEMII_SCREENSHOTS;
    if (!directory) return;
    mkdirSync(directory, { recursive: true, mode: 0o700 });
    await page.evaluate(async () => {
      await document.fonts.ready;
      await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));
    });
    await page.waitForFunction(() => !document.getAnimations().some(motion =>
      motion.playState === "running" && motion.playbackRate && Number.isFinite(motion.effect?.getComputedTiming().endTime)));
    const path = `${directory}/${product}-${width}-${name}`;
    const first = await page.screenshot({ path: `${path}.png`, animations: "allow", caret: "initial" });
    const second = await page.screenshot({ path: `${path}-second.png`, animations: "allow", caret: "initial" });
    assert.ok(first.equals(second), `Unstable ${name} at ${width}px in ${product}`);
  };
  async function openPermissions(pointer = false) {
    if (pointer) await permissions.click();
    else await permissions.press("Enter");
    await expect(heading).toBeFocused();
    await expect(heading).toBeInViewport({ ratio: 1 });
    await expect(first).toBeInViewport({ ratio: 1 });
    await expect(first).toHaveValue("automatic");
    assert.ok(await body.evaluate(node => node.scrollWidth <= node.clientWidth && node.scrollTop > 0));
  }
  async function closeSettings(opener) {
    await page.keyboard.press("Escape");
    await expect(opener).toBeFocused();
  }

  await trigger.press("Enter");
  await expect(status).toHaveText("Setup needed");
  await expect(permissions).toContainText(count);
  await expect(disclosure).toContainText("No AI models available");
  await expect(disclosure).not.toContainText(/automatic/i);
  await expect(send).toBeDisabled();
  await capture("setup");
  await openPermissions();
  await capture("permissions");
  await page.keyboard.press("Tab");
  await expect(dialog.getByRole("checkbox", { name: "Select all actions" })).toBeFocused();
  await first.selectOption("disabled");
  // A short policy can fit entirely below the heading on desktop. Move
  // toward whichever end is farther away and check the exact return offset.
  const [target, moved] = await body.evaluate(node => {
    const start = node.scrollTop, end = node.scrollHeight - node.clientHeight;
    node.scrollTop = start < end / 2 ? end : 0;
    return [start, node.scrollTop];
  });
  assert.notEqual(target, moved);
  await closeSettings(permissions);
  await openPermissions(true);
  await expect(body).toHaveJSProperty("scrollTop", target);
  await closeSettings(permissions);
  await settings.press("Enter");
  await first.waitFor();
  await expect(body).toHaveJSProperty("scrollTop", 0);
  await expect(dialog.getByRole("heading", { name: /Providers/i })).toBeInViewport({ ratio: 1 });
  await capture("settings");
  await closeSettings(settings);

  // A status change can remove the original setup button while settings opens.
  state.status = "disabled";
  await panel.getByRole("button", { name: "Open settings" }).press("Enter");
  await first.waitFor();
  await closeSettings(settings);
  await expect(disclosure).toContainText("Assistant disabled");
  await panel.getByRole("button", { name: "Close assistant", exact: true }).press("Enter");
  state.saved = true;
  state.status = "ready";
  await trigger.press("Enter");
  await expect(status).toHaveText("Ready");
  await panel.locator("textarea").fill("Explain this selection");
  const scoped = product === "schemer";
  const savedCount = scoped ? "6 of 6 actions configured" : count;
  const policy = scoped ? "2 automatic · 4 require approval." : "2 automatic · 5 require approval.";
  await expect(send).toBeEnabled();
  await expect(disclosure).toContainText(policy);
  await expect(disclosure).toContainText("Only share approved data.");
  await expect(permissions).toContainText(savedCount);
  await capture("ready");

  for (const [next, label, notice] of [
    ["offline", "Unavailable", "Assistant unavailable"],
    ["disabled", "Unavailable", "Assistant disabled"],
    ["changed", "Choose model", "Choose an available AI model"],
    ["ready", "Ready", policy],
  ]) {
    state.status = next;
    await openPermissions();
    if (scoped) await expect(dialog.locator(".permission-row")).toHaveCount(6);
    await closeSettings(permissions);
    await expect(status).toHaveText(label);
    await expect(permissions).toContainText(savedCount);
    await expect(disclosure).toContainText(notice);
    await expect(panel.locator("textarea")).toHaveValue("Explain this selection");
    if (next === "ready") {
      await expect(send).toBeEnabled();
      await expect(panel.locator(".ai-empty-state .ai-prompt").first()).toBeVisible();
    } else {
      await expect(disclosure).not.toContainText(/automatic/i);
      await expect(send).toBeDisabled();
      await expect(panel.locator(".ai-empty-state h3")).toHaveText(notice);
    }
  }
  assert.deepEqual(state.writes, []);
  await openPermissions();
  await dialog.getByRole("button", { name: "Save settings" }).click();
  await expect(permissions).toBeFocused();
  assert.deepEqual(state.writes.map(write => write.path.split("/").at(-1)),
    product === "schemii" ? ["preferences"] : ["preferences", "settings"]);
  for (const { method, body } of state.writes) {
    assert.equal(method, "PUT");
    assert.deepEqual(body.capabilities?.actionModes ?? body.modes, state.modes);
  }
  assert.deepEqual(state.errors, []);
}

test("only advertised actions with valid permission modes count toward policy", () => {
  const permissionsCopy = {}, disclosure = {};
  const actions = [{ id: "read" }, { id: "write" }];
  for (const [mode, count, notice] of [
    ["unknown", 0, "No actions permitted."],
    ["ask", 1, "All configured actions require approval."],
    ["automatic", 1, "All configured actions are automatic."],
  ]) {
    const modes = Object.freeze({ read: mode, hidden: "automatic" });
    renderPermissionSummary({ permissionsCopy, disclosure }, { actions, modes });
    assert.equal(permissionsCopy.textContent, `${count} of 2 actions configured`);
    assert.equal(disclosure.textContent, notice);
  }
});

test("assistant permissions, settings and model readiness", { concurrency: 3 }, async t => {
  const browser = await chromium.launch();
  t.after(() => browser.close());
  const cases = ["schemii", "schemoo", "schemer"].flatMap(product => [390, 1440].map(width => ({ product, width })));
  await Promise.all(cases.map(({ product, width }) => t.test(`${product} at ${width}px`, async t => {
    const page = await browser.newPage({ viewport: { width, height: width === 390 ? 844 : 900 }, reducedMotion: "reduce" });
    t.after(() => page.close());
    // Match Artisan: suppress caret blinking once so each capture is a passive read.
    if (process.env.SCHEMII_SCREENSHOTS) await page.addInitScript(() => {
      const caret = new CSSStyleSheet();
      caret.replaceSync("input, textarea, [contenteditable] { caret-color: transparent !important }");
      document.adoptedStyleSheets.push(caret);
    });
    await exercise(page, product, width);
  })));
});
