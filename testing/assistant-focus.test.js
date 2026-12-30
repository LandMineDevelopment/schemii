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
async function loadPage(page, product) {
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
}

async function mount(page, product) {
  await loadPage(page, product);
  await page.evaluate(async product => {
    const byId = id => document.getElementById(id);
    const { initializeUi, createIconButton } = await import("/assets/common/ui.js");
    const { installProductNavigation } = await import("/assets/common/product-navigation.js");
    initializeUi();
    installProductNavigation(byId("product-navigation"), {
      account: { user: { username: "test" }, capabilities: [] },
    });
    if (product === "schemii") {
      const { mountAssistant } = await import("/assets/ai-assistant.js");
      mountAssistant();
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

test("Schemii retires late polls, revoked approvals and a closed device login", async t => {
  const browser = await chromium.launch();
  t.after(() => browser.close());
  const page = await browser.newPage({ viewport: desktop });
  page.setDefaultTimeout(1500);
  const errors = [];
  page.on("pageerror", error => errors.push(error.message));
  // Exercise the panel lifecycle in isolation. The account shell reloads on restored pages.
  await loadPage(page, "schemii");
  // Ignore aborts in this fixture to deliver late responses after conversation
  // switches and page restoration. The reader itself must reject stale data.
  await page.evaluate(async () => {
    const { initializeUi } = await import("/assets/common/ui.js");
    initializeUi();
    const api = await import("/assets/ai-assistant.js");
    const chats = ["first", "second"].map(id => ({
      id, title: id, workspaceId: "test", revision: 1, status: "working", providerId: "openai-codex",
    }));
    const pageFor = (id, text) => ({
      turnId: id, status: "working", events: [], nextSequence: 7, operations: [], proposals: [],
      messages: [{ id, turnId: id, role: "user", text, sequence: 1 }],
    });
    const state = window.fixture = { reads: [], logins: [] };
    api.mountAssistant({ onDesignSaved: () => new Promise(resolve => { state.resumeDesign = resolve; }) });
    window.fetch = async (path, { method, body }) => {
      const { pathname, searchParams } = new URL(path, location.href);
      if (pathname.endsWith("/status")) return Response.json({ providers: [{ id: "openai-codex", name: "Codex" }] });
      if (pathname.endsWith("/chats")) return Response.json({ chats });
      if (pathname.endsWith("/chats/second") && method === "PATCH") {
        const { title } = JSON.parse(body);
        if (title === "Rejected") return Response.json({ error: { message: "Choose another title." } }, { status: 422 });
        return Response.json({ ...chats[1], title, revision: 2 });
      }
      if (pathname.endsWith("/login")) return new Promise(resolve => { state.login = () => resolve(Response.json({ id: "device" })); });
      if (pathname.endsWith("/logins/device")) state.logins.push(method);
      if (pathname.endsWith("/query-result")) {
        const rows = value => Response.json({ columns: [{ name: "value" }], rows: [[value]] });
        if (state.oldRows) return rows("Fresh");
        return new Promise(resolve => { state.oldRows = () => resolve(rows("Stale")); });
      }
      if (!pathname.endsWith("/activity")) return Response.json({});
      const id = pathname.split("/").at(-2);
      state.reads.push([id, searchParams.get("view"), Number(searchParams.get("after"))]);
      if (id === "first" && state.reads.length === 1) return Response.json(pageFor(id, "First prompt"));
      if (id === "first") return new Promise(resolve => { state.late = () => resolve(Response.json(pageFor(id, "Late"))); });
      if (state.reads.length === 3) return Response.json({
        ...pageFor(id, "Second prompt"),
        proposals: [{ id: "p", turnId: id, status: "pending", summary: "Draft SQL", capability: "console_script", actionType: "console_script", details: { sql: "SELECT 1" } }],
      });
      return Response.json({
        ...pageFor(id, "Updated prompt"), status: "idle",
        operations: [
          { id: "saved", kind: "design_change", status: "succeeded" },
          { id: "query", kind: "data_read", status: "succeeded" },
        ],
      });
    };
  });
  const click = selector => page.locator(selector).evaluate(node => node.click());
  await click("#ai-assistant-button");
  await page.waitForFunction(() => !!fixture.late);
  await click("#ai-assistant-history");
  await click('[data-chat-id="second"] [data-rename]');
  const name = page.getByLabel("Conversation name", { exact: true });
  await name.fill("Rejected");
  await name.press("Enter");
  await expect(name).toHaveJSProperty("validationMessage", "Choose another title.");
  await name.fill("Corrected");
  await name.press("Enter");
  await expect(page.locator('[data-chat-id="second"] strong')).toHaveText("Corrected");
  await click('[data-chat-id="second"] .ai-history-open');
  await page.waitForFunction(() => !!document.querySelector("[data-apply]"));
  await page.evaluate(() => {
    fixture.late();
    document.querySelector("[data-apply]").click();
    if (!document.querySelector("#ai-proposal-dialog").open) throw new Error("Review did not open");
    Object.defineProperty(document, "hidden", { value: true, configurable: true });
    document.dispatchEvent(new Event("visibilitychange"));
    window.dispatchEvent(new PageTransitionEvent("pagehide", { persisted: true }));
    delete document.hidden;
    window.dispatchEvent(new PageTransitionEvent("pageshow", { persisted: true }));
    document.dispatchEvent(new Event("visibilitychange"));
  });
  await page.waitForFunction(() => !!fixture.resumeDesign);
  assert.equal(await page.locator("#ai-proposal-dialog[open], [data-apply]").count(), 0);
  await expect(page.locator(".ai-message__content")).toHaveText("Second prompt");
  await page.evaluate(() => fixture.resumeDesign());
  await expect(page.locator(".ai-message__content")).toHaveText("Updated prompt");
  assert.deepEqual(await page.evaluate(() => fixture.reads), [
    ["first", "snapshot", 0], ["first", "progress", 7], ["second", "snapshot", 0], ["second", "snapshot", 7],
  ]);
  const result = page.locator('[data-operation-id="query"] .ai-operation__result');
  await click("[data-show-result]");
  await expect(result).toContainText("Loading");
  await click("#ai-assistant-close");
  await click("#ai-assistant-button");
  await page.waitForFunction(() => fixture.reads.length > 4);
  await expect(result).toBeEmpty();
  await click("[data-show-result]");
  await expect(result.locator("td")).toHaveText("Fresh");
  await page.evaluate(() => fixture.oldRows());
  await expect(result.locator("td")).toHaveText("Fresh");
  await click("#ai-assistant-settings");
  await page.getByRole("button", { name: "Connect Codex" }).click();
  await page.keyboard.press("Escape");
  await page.evaluate(() => fixture.login());
  await page.waitForFunction(() => fixture.logins.length);
  assert.deepEqual(await page.evaluate(() => fixture.logins), ["DELETE"]);
  assert.deepEqual(errors, []);
});

test("dismissing an unavailable proposal leaves a way to reuse the chat", async t => {
  const browser = await chromium.launch();
  t.after(() => browser.close());
  const page = await browser.newPage({ viewport: phone });
  page.setDefaultTimeout(1800);
  await loadPage(page, "schemii");
  await page.evaluate(async () => {
    (await import("/assets/common/ui.js")).initializeUi();
    const chat = { id:"saved", title:"Notes", workspaceId:"test", revision:1,
      status:"waiting_approval", providerId:"openai", modelId:"test" };
    const proposal = { id:"p", turnId:"paused", status:"pending", actionType:"app_action",
      details:{}, summary:"Database action unavailable" };
    window.actions = [];
    window.fetch = async (path, { method }) => {
      if (method !== "GET") actions.push([method, path]);
      if (new URL(path, location.href).pathname.endsWith("/status")) return Response.json({ providers:[{ id:"openai", name:"Personal",
        available:true, models:[{ id:"test", name:"Analyst", status:"active" }] }] });
      if (path.includes("/chats?")) return Response.json({ chats:[chat] });
      if (method === "DELETE") proposal.status = "dismissed";
      if (path.endsWith("/cancel")) chat.status = "idle";
      if (path.includes("/activity?")) return Response.json({ status:chat.status, turnId:"paused",
        proposals:[proposal], messages:[], operations:[], events:[], nextSequence:1 });
      return Response.json({});
    };
    (await import("/assets/ai-assistant.js")).mountAssistant();
  });
  await page.locator("#ai-assistant-button").click();
  await page.locator("[data-dismiss]").click();
  await expect(page.locator("[data-continue-turn]")).toBeVisible();
  await page.getByRole("button", { name:"End turn" }).click();
  await page.locator("#ai-assistant-input").fill("Next question");
  await expect(page.getByRole("button", { name:"Send message" })).toBeEnabled();
  assert.deepEqual(await page.evaluate(() => actions), [
    ["DELETE", "/api/v1/schemii/ai/chats/saved/proposals/p"],
    ["POST", "/api/v1/schemii/ai/chats/saved/turns/paused/cancel"],
  ]);
});

test("working approval recovery survives an interrupted submission and remount without replay", async t => {
  const browser = await chromium.launch();
  t.after(() => browser.close());
  const page = await browser.newPage({ viewport: phone });
  page.setDefaultTimeout(2000);
  const errors = [];
  page.on("pageerror", error => errors.push(error.message));
  await loadPage(page, "schemii");
  const pending = await page.evaluate(async () => {
    const { initializeUi } = await import("/assets/common/ui.js");
    initializeUi();
    const { mountAssistant } = await import("/assets/ai-assistant.js");
    if (document.querySelector(".ai-model-picker")) throw new Error("Import mounted the panel");
    const chatId = "chat_" + "a".repeat(32), id = "prop_" + "b".repeat(32);
    const chat = { id: chatId, title: "Saved", workspaceId: "test", revision: 4, status: "waiting_approval", providerId: "openai" };
    const review = { workspaceId: "diagram", reviewId: "11111111-1111-4111-8111-111111111111", revision: 7, digest: "review" };
    const proposal = {
      chatId, id, turnId: "turn", revision: 2, status: "pending", capability: "design", actionType: "app_action",
      details: { operation: "working_apply", args: { connectionId: "work_notes", review },
        reviewContext: { actorId: "author", columns: [], additions: [], existingRows: 9, requiredBytes: 100 } },
      digest: "submitted", summary: "Rebuild",
    };
    const state = window.approval = { attempts: [], reads: 0, lists: 0, mountAssistant };
    window.fetch = async (path, { method, body }) => {
      if (method === "POST") {
        state.attempts.push([path, JSON.parse(body)]);
        throw new Error("Connection interrupted");
      }
      if (path.includes("/chats?")) { state.lists++; return Response.json({ chats: [chat] }); }
      if (!path.includes("/activity?")) return Response.json({});
      if (++state.reads === 2) throw new Error("Could not read status");
      return Response.json({ status: chat.status, turnId: "turn", nextSequence: 2, messages: [],
        proposals: [proposal], operations: [], events: [] });
    };
    state.owner = mountAssistant();
    await state.owner.working.ask({ connectionId: "work_notes", name: "Notes" }, { ...review, table: "Items" });
    return { attempt: chatId + "/" + id, path: `/api/v1/schemii/ai/chats/${chatId}/proposals/${id}/executions` };
  });
  await expect(page.locator("#ai-assistant-attachment")).toContainText("Reviewed rebuild of Items");
  await page.clock.install();
  const submit = async () => {
    await page.locator("[data-apply]").evaluate(node => node.click());
    await page.clock.fastForward(400);
    await page.locator("#ai-proposal-confirm").evaluate(node => {
      if (node.disabled) throw new Error("Approval did not arm");
      node.click();
    });
  };
  await submit();
  const notice = page.locator("#ai-assistant-notice");
  await expect(notice).toContainText("Retry only refreshes");
  await notice.getByRole("button", { name: "Retry" }).click();
  await expect(notice.getByRole("button", { name: "Retry" })).toHaveCount(0);
  await expect(notice).toContainText("Check outcome");
  await page.evaluate(() => {
    approval.owner.destroy();
    approval.owner.destroy();
    if (document.querySelector(".ai-model-picker") || approval.owner.working.canAttach()) throw new Error("Stale mount");
    if (!document.querySelector("#ai-assistant-activity")) throw new Error("Missing activity tracker after teardown");
    approval.owner = approval.mountAssistant();
    document.querySelector("#ai-assistant-button").click();
  });
  await expect(page.locator(".ai-model-picker")).toHaveCount(2);
  await expect(page.locator("#ai-assistant-attachment")).toBeHidden();
  await submit();
  await expect(notice).toContainText("Check the existing outcome");
  const state = await page.evaluate(() => ({
    attempts: approval.attempts, lists: approval.lists, reads: approval.reads, stored: Object.values(localStorage),
  }));
  assert.deepEqual(state.attempts, [[pending.path, {
    expectedChatRevision: 4, expectedProposalRevision: 2, proposalDigest: "submitted", confirmed: true,
  }]]);
  assert.equal(state.lists, 2);
  assert.equal(state.reads, 4);
  assert.ok(state.stored.includes(pending.attempt));
  assert.deepEqual(errors, []);
});

async function attachedDraft(t, lost = "") {
  const browser = await chromium.launch();
  t.after(() => browser.close());
  const page = await browser.newPage({ viewport: phone });
  page.setDefaultTimeout(1800);
  await loadPage(page, "schemii");
  const connectionId = "work_" + "a".repeat(32);
  await page.evaluate(async ({ connectionId, lost }) => {
    (await import("/assets/common/ui.js")).initializeUi();
    const { mountAssistant } = await import("/assets/ai-assistant.js");
    let chat, sent;
    window.writes = [];
    window.fetch = async (path, { method, body }) => {
      if (method === "POST") writes.push([path, JSON.parse(body)]);
      if (path.endsWith("/design")) return Response.json({ workspaceId: "test", revision: 12 });
      if (path.includes("/status?")) return Response.json({ providers: [{ id: "openai", name: "Personal",
        available: true, models: [{ id: "test", name: "Analyst", status: "active" }] }] });
      if (path.includes("/chats?")) return Response.json({ chats: chat ? [chat] : [] });
      if (path.endsWith("/chats")) {
        chat = { ...JSON.parse(body), id: "first", workspaceId: "test", revision: 2, status: "idle" };
        if (lost === "create") { lost = ""; throw new TypeError("Connection lost"); }
        return Response.json(chat);
      }
      if (path.endsWith("/messages")) {
        sent = JSON.parse(body).text;
        if (lost === "message") { lost = ""; throw new TypeError("Connection lost"); }
        return Response.json({ id: "turn" });
      }
      if (path.includes("/activity?")) return Response.json({ chat, status: "idle", turnId: sent ? "turn" : null,
        nextSequence: 1, proposals: [], operations: [], events: [],
        messages: sent ? [{ id: "message", role: "user", turnId: "turn", sequence: 1, text: sent }] : [] });
      return Response.json({});
    };
    const owner = mountAssistant();
    window.attach = () => owner.working.ask({ connectionId, name: "Books" });
    await attach();
  }, { connectionId, lost });
  const attachment = page.locator("#ai-assistant-attachment");
  await expect(attachment).toContainText("Books");
  assert.deepEqual(await page.evaluate(() => writes), []);
  const input = page.locator("#ai-assistant-input"), send = page.getByRole("button", { name: "Send message" });
  await input.fill("Review this copy");
  await send.click();
  return { page, send, input, connectionId, attachment };
}

test("a first prompt keeps its working copy through chat creation", async t => {
  const { page, attachment, connectionId } = await attachedDraft(t);
  await expect(attachment).toBeHidden();
  const writes = await page.evaluate(() => window.writes);
  assert.deepEqual(writes.map(([path]) => path), ["/api/v1/schemii/workspaces/test/ai/chats", "/api/v1/schemii/ai/chats/first/messages"]);
  assert.deepEqual(writes[1][1].workingSource, { connectionId });
});

for (const lost of ["create", "message"]) test(`lost ${lost} response cannot silently reuse or drop a working copy`, async t => {
  const { page, send, input, connectionId, attachment } = await attachedDraft(t, lost);
  const retry = page.locator("#ai-assistant-notice").getByRole("button", { name: "Retry" });
  await retry.click();
  await expect(input).toBeFocused();
  await expect(input).toHaveValue("Review this copy");
  await expect(send).toBeDisabled();
  await expect(attachment).toContainText("Working copy detached");
  await page.locator("#ai-assistant-close").click();
  await page.locator("#ai-assistant-button").click();
  await expect(input).toBeFocused();
  await expect(send).toBeDisabled();
  assert.equal(await page.evaluate(() => writes.length), lost === "create" ? 1 : 2);
  if (process.env.SCHEMII_SCREENSHOTS) await page.screenshot({
    path: `${process.env.SCHEMII_SCREENSHOTS}/detached-${lost}.png`, animations: "disabled",
  });
  if (lost === "create") {
    await page.evaluate(() => window.attach());
    await expect(attachment).toContainText("Books");
  } else {
    await expect(page.locator(".ai-message__content")).toHaveText("Review this copy");
    await attachment.getByRole("button", { name: "Use workspace" }).click();
    await input.fill("Describe this workspace");
  }
  await send.click();
  await expect.poll(() => page.evaluate(() => writes.length)).toBe(lost === "create" ? 2 : 3);
  const last = await page.evaluate(() => writes.at(-1));
  assert.equal(last[0], "/api/v1/schemii/ai/chats/first/messages");
  assert.deepEqual(last[1].workingSource, lost === "create" ? { connectionId } : undefined);
});
