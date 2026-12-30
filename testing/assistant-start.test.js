import assert from "node:assert/strict";
import { after, before, test } from "node:test";
import { chromium, expect as check } from "@playwright/test";

const expect = check.configure({ timeout: 1800 });
const desktop = { width: 1440, height: 900 }, phone = { width: 390, height: 844 };
const workspace = { id: "ws_" + "a".repeat(32), name: "Orders", revision: 1 };
const root = "/api/v1/schemii", workspaces = root + "/workspaces", ai = root + "/ai";
const designPath = workspaces + "/" + workspace.id + "/design";
const createPath = workspaces + "/" + workspace.id + "/ai/chats";
const chatPath = ai + "/chats/chat_1";
const capabilities = { liveCatalog: false, structuredDataRead: false, monitorQueries: false,
  actionModes: { "table.create": "ask", "table.drop": "disabled" } };
let browser;
before(async () => { browser = await chromium.launch(); });
after(async () => { await browser?.close(); });

// Run the application, workspace picker and assistant against a closed set of
// local routes. No live account, provider or deployment is involved.
async function editor(t, viewport, selected = true) {
  const page = await browser.newPage({ viewport });
  const errors = [], calls = [], writes = [], chats = [];
  page.setDefaultTimeout(2000);
  page.on("pageerror", error => errors.push(error.message));
  t.after(async () => {
    await page.close();
    assert.deepEqual(errors, []);
  });
  const design = {
    workspaceId: workspace.id, revision: 4, fingerprint: "a".repeat(64),
    content: { tables: [], types: [], relationships: [], functions: [], views: [], triggers: [] },
  };
  const bootstrap = {
    "/api/v1/auth/me": { user: { username: "analyst" }, capabilities: ["schemii:access"] },
    "/api/v1/session": {}, "/api/v1/readiness": { ready: true, persistence: "local" },
    "/api/v1/connections/discovery": { connections: [] },
    [root + "/snapshot-workspaces"]: { workspaces: [] }, [workspaces]: { workspaces: [workspace] },
    [designPath + "/snapshot"]: { design, layout: { revision: 1, content: { objects: [] } }, history: {} },
  };
  const server = {
    design, chats, calls, writes,
    settings: {
      enabled: true, revision: 3, defaultProviderId: "openai", defaultModelId: "basic", defaultCapabilities: capabilities,
      permissionActions: [{ id: "table.create", label: "Create table", group: "Design" },
        { id: "table.drop", label: "Drop table", group: "Design", destructive: true }],
    },
    providers: [{
      id: "openai", name: "Personal", available: true, authenticated: true, models: [
        { id: "basic", name: "Basic", status: "active" },
        { id: "analyst", name: "Analyst", status: "active", reasoningLevels: ["low", "high"] },
      ],
    }],
  };
  await page.route("**/*", route => {
    const request = route.request(), method = request.method();
    const { pathname: path, searchParams } = new URL(request.url());
    if (path === "/") return route.fulfill({ path: "src/schemii/schemii/web/index.html" });
    const asset = path.match(/^\/assets\/(common\/)?([\w-]+\.(?:js|css|svg))$/);
    if (asset) return route.fulfill({ path: `src/schemii/${asset[1] ? "common" : "schemii"}/web/assets/${asset[2]}` });
    const reply = (json, status = 200) => route.fulfill({ json, status });
    if (bootstrap[path]) return reply(bootstrap[path]);
    if (path === "/api/v1/activity") return route.fulfill({ status: 204 });
    if (!path.includes("/ai/") && path !== designPath) return route.abort();
    calls.push([method, path]);
    const body = request.postDataJSON();
    if (method !== "GET") writes.push([method, path, body]);
    if (path === designPath) return reply(design);
    if (path === ai + "/settings") {
      if (method === "PUT") Object.assign(server.settings, body, { revision: 4 });
      if (server.failSettings) return reply({ error: { message: "Settings unavailable." } }, 503);
      return reply(server.settings);
    }
    if (path === "/api/v1/ai/status" && searchParams.get("resourceId") === workspace.id) return reply({ providers: server.providers });
    if (path === ai + "/chats" && searchParams.get("workspaceId") === workspace.id) return reply({ chats });
    if (path === createPath && method === "POST") {
      const chat = { ...body, id: "chat_" + (chats.length + 1), workspaceId: workspace.id, revision: 7, status: "idle" };
      chats.unshift(chat);
      if (server.holdCreate) { server.release = () => reply(chat, 201); return; }
      if (server.loseCreate) return route.abort();
      return reply(chat, 201);
    }
    const chat = chats.find(item => path.startsWith(ai + "/chats/" + item.id));
    if (chat && method === "POST" && path.endsWith("/messages")) {
      if (server.reject) return reply({ error: { message: "Check the prompt." } }, 422);
      chat.status = "working";
      chat.revision++;
      server.prompt = body.text;
      if (server.loseMessage) return route.abort();
      return reply({ id: "turn_1" }, 202);
    }
    if (chat && path.endsWith("/turns/turn_1/cancel")) {
      chat.status = "idle";
      return reply({ id: "turn_1" });
    }
    if (chat && method === "DELETE") {
      chats.splice(chats.indexOf(chat), 1);
      return reply(chat);
    }
    if (chat && path.endsWith("/activity")) {
      const messages = chat.id === "chat_1" && server.prompt
        ? [{ id: "message", text: server.prompt, role: "user", turnId: "turn_1", sequence: 1 }] : [];
      return reply({ chat, status: chat.status, turnId: messages.length ? "turn_1" : null,
        messages, events: [], proposals: [], operations: [], nextSequence: 1 });
    }
    errors.push(method + " " + request.url());
    return route.abort();
  });
  await page.goto("https://assistant.invalid/" + (selected ? "?workspace=" + workspace.id : ""));
  await expect(page.locator("#workspace-title")).toHaveText(selected ? "Orders" : "No workspace open");
  const panel = page.locator("#ai-assistant"), trigger = page.locator("#ai-assistant-button");
  const input = page.locator("#ai-assistant-input"), notice = page.locator("#ai-assistant-notice");
  const send = panel.getByRole("button", { name: "Send message" });
  const capture = async name => {
    if (process.env.SCHEMII_SCREENSHOTS) await page.screenshot({
      path: `${process.env.SCHEMII_SCREENSHOTS}/assistant-${name}-${viewport.width}.png`, animations: "disabled",
    });
  };
  return { page, server, panel, trigger, input, notice, send, capture };
}

for (const viewport of [phone, desktop]) test(`workspace recovery and first prompt at ${viewport.width}px`, async t => {
  const { page, server, panel, trigger, input, send, capture } = await editor(t, viewport, false);
  const browse = panel.getByRole("button", { name: "Browse workspaces" });
  await trigger.click();
  await expect(browse).toBeFocused();
  await expect(browse).toBeInViewport({ ratio: 1 });
  await expect(panel.getByText("Retry")).toHaveCount(0);
  await expect(input).toBeHidden();
  await capture("workspace");
  await page.keyboard.press("Escape");
  await expect(trigger).toBeFocused();
  await trigger.press("Enter");
  await browse.press("Enter");
  const picker = page.locator("#workspaces-dialog");
  await expect(picker).toBeVisible();
  await expect(panel).not.toHaveAttribute("open", "");
  assert.deepEqual(server.calls, []);
  await picker.getByRole("button", { name: "Open Orders" }).click();
  await expect(picker).toBeHidden();
  await expect(page.locator("#workspace-title")).toHaveText("Orders");
  assert.deepEqual(server.calls, []);

  server.failSettings = true;
  await trigger.click();
  const retry = panel.getByRole("button", { name: "Retry" });
  await expect(retry).toBeFocused();
  server.failSettings = false;
  await retry.press("Enter");
  await expect(input).toBeFocused();
  const model = panel.getByRole("combobox", { name: "AI model", exact: true });
  await expect(model).toHaveValue("Basic · Personal");
  await model.focus();
  await page.locator('[role=option]', { hasText: "Analyst" }).waitFor();
  await model.press("ArrowDown");
  await model.press("Enter");
  await expect(model).toHaveValue("Analyst · Personal");
  const reasoning = page.locator("#ai-assistant-reasoning");
  await reasoning.selectOption("high");
  await panel.getByText("Explain this schema").click();
  await page.locator("#ai-assistant-settings").click();
  const settings = page.locator("#ai-settings-dialog");
  await expect(settings).toBeVisible();
  await expect(page.locator("#ai-settings-reasoning")).toHaveValue("high");
  await page.keyboard.press("Escape");
  await page.locator("#ai-assistant-close").click();
  await trigger.click();
  await expect(input).toBeFocused();
  await expect(input).toHaveValue("Explain this schema");
  await expect(model).toHaveValue("Analyst · Personal");
  await expect(reasoning).toHaveValue("high");
  await expect(send).toBeEnabled();
  await capture("draft");
  assert.deepEqual(server.writes, []);
  assert.equal(server.calls.filter(([, path]) => path === ai + "/chats").length, 3);

  server.design.revision = 8;
  server.holdCreate = true;
  await input.press("Enter");
  await expect.poll(() => Boolean(server.release)).toBe(true);
  await input.fill("Next question");
  await input.press("Enter");
  await expect(send).toBeDisabled();
  await server.release();
  const stop = panel.getByRole("button", { name: "Stop assistant turn" });
  await expect(stop).toHaveAttribute("data-cancel-turn", "turn_1");
  await expect(panel.locator(".ai-message__content")).toHaveText("Explain this schema");
  await expect(input).toHaveValue("Next question");
  await stop.click();
  await expect(send).toBeEnabled();
  assert.deepEqual(server.writes, [
    ["POST", createPath, { providerId: "openai", modelId: "analyst", capabilities, reasoningEffort: "high", title: "New conversation" }],
    ["POST", chatPath + "/messages", { text: "Explain this schema", expectedChatRevision: 7, expectedDesignRevision: 8 }],
    ["POST", chatPath + "/turns/turn_1/cancel", null],
  ]);
});

test("saving defaults, lost responses and explicit New never replay a write", async t => {
  const { page, server, panel, trigger, input, notice, send } = await editor(t, desktop);
  await trigger.click();
  await expect(input).toBeFocused();
  await page.locator("#ai-assistant-settings").click();
  await page.locator('input[name="liveCatalog"]').check();
  await page.getByRole("button", { name: "Save settings" }).click();
  await expect(notice).toContainText("defaults saved");
  assert.deepEqual(server.writes, [["PUT", ai + "/settings", { expectedRevision: 3, enabled: true, defaultProviderId: "openai",
    defaultModelId: "basic", defaultCapabilities: { ...capabilities, liveCatalog: true }, defaultReasoningEffort: "default" }]]);
  const actions = () => server.writes.slice(1).map(([, path]) => path);
  const retry = notice.getByRole("button", { name: "Retry" });
  server.loseCreate = true;
  await input.fill("Summarize orders");
  await send.click();
  await expect(retry).toBeVisible();
  await expect(send).toBeDisabled();
  await expect(input).toHaveValue("Summarize orders");
  server.loseCreate = false;
  await retry.click();
  await expect(send).toBeEnabled();
  assert.deepEqual(actions(), [createPath]);
  assert.equal(server.chats[0].capabilities.liveCatalog, true);
  server.reject = true;
  await send.click();
  await expect(notice).toContainText("Check the prompt.");
  await expect(input).toHaveValue("Summarize orders");
  server.reject = false;
  server.loseMessage = true;
  await send.click();
  await expect(retry).toBeVisible();
  await retry.click();
  await expect(panel.locator(".ai-message__content")).toHaveText("Summarize orders");
  await expect(send).toBeDisabled();
  await panel.getByRole("button", { name: "Stop assistant turn" }).click();
  await page.locator("#ai-assistant-new").click();
  await expect(notice).toContainText("Started a new conversation");
  await page.locator("#ai-assistant-history").click();
  await page.locator('[data-chat-id="chat_1"] .ai-history-open').click();
  await expect(panel.locator(".ai-message__content")).toHaveText("Summarize orders");
  assert.deepEqual(actions(), [createPath, chatPath + "/messages", chatPath + "/messages", chatPath + "/turns/turn_1/cancel", createPath]);
});

test("leaving during chat creation retires its prompt and controls", async t => {
  const { page, server, trigger, panel, input, send } = await editor(t, desktop, false);
  await page.locator("#workspaces-button").click();
  await page.getByRole("button", { name: "Open Orders" }).click();
  await trigger.click();
  await expect(input).toBeFocused();
  server.holdCreate = true;
  await input.fill("Question for Orders");
  await send.click();
  await expect.poll(() => Boolean(server.release)).toBe(true);
  await page.goBack();
  await expect(page.locator("#workspace-title")).toHaveText("No workspace open");
  await server.release();
  await trigger.click();
  await expect(panel.getByRole("button", { name: "Browse workspaces" })).toBeFocused();
  await expect(input).toHaveValue("");
  assert.deepEqual(server.writes.map(([, path]) => path), [createPath]);
});

test("a missing default never changes providers silently and declining consent saves nothing", async t => {
  const { page, server, trigger, panel, input, send } = await editor(t, desktop);
  server.providers = [{ id: "opencode", name: "Zen", available: true, models: [{ id: "zen", name: "Zen model", status: "active" }] }];
  await trigger.click();
  await expect(panel.getByRole("heading", { name: "Choose an available AI model", exact: true })).toBeVisible();
  await input.fill("Review this design");
  await expect(send).toBeDisabled();
  const model = panel.getByRole("combobox", { name: "AI model", exact: true });
  await model.click();
  await page.getByRole("option", { name: /Zen model/ }).click();
  await expect(send).toBeEnabled();
  page.once("dialog", dialog => dialog.dismiss());
  await send.click();
  await expect(input).toHaveValue("Review this design");
  assert.deepEqual(server.writes, []);
  page.once("dialog", dialog => dialog.accept());
  await send.click();
  await panel.getByRole("button", { name: "Stop assistant turn" }).click();
  assert.equal(server.writes[1][2].acknowledgeProviderDataPolicy, true);
  await page.locator("#ai-assistant-history").click();
  await page.locator("[data-delete]").click();
  await page.locator("#ai-delete-chat-confirm").click();
  await expect(page.locator("#ai-history-list")).toHaveText("No saved conversations yet.");
  await page.keyboard.press("Escape");
  await expect(input).toBeVisible();
  assert.deepEqual(server.writes.map(([, path]) => path), [createPath, chatPath + "/messages", chatPath + "/turns/turn_1/cancel", chatPath]);
});
