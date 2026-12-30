import { chromium, expect as check } from "@playwright/test";

export const expect = check.configure({ timeout: 1800 });
export const phone = { width: 390, height: 844 }, desktop = { width: 1440, height: 900 };
export const table = (name, fields) => ({ name, columns: fields.map((name, index) => ({
  name, ordinal: index + 1, dataType: index ? "text" : "integer",
  family: index ? "text" : "integer", comparisonGroup: index ? "text" : "integer", nullable: !!index,
})), primaryKey: [fields[0]] });

// Use real modules and DOM, and keep every read/write inside this browser context.
export async function editor(t, { tables = [table("notes", ["id", "title"])], relationships = [], positions = [], mode = "read_only" } = {}) {
  const browser = await chromium.launch();
  t.after(() => browser.close());
  const page = await browser.newPage({ viewport: desktop });
  page.setDefaultTimeout(1800);
  const profile = { id: "source", revision: 2, name: "Archive", backend: "sqlite", ownership: "schemii" };
  const catalog = {
    connectionId: profile.id, connectionRevision: profile.revision, database: "storage-id",
    sourceToken: "inspected", fingerprint: "fingerprint", namespace: "main", tables, relationships, positions,
  };
  const connection = {
    profile, database: catalog.database, available: true, mode, namespace: catalog.namespace,
    actions: ["inspect_readable", "model_read", "explain"],
  };
  const calls = [], errors = [];
  const api = { catalog, connection, models: [], calls, providers: [],
    capabilities: ["schemoo:access", "schemer:access", "schemer:author"],
    impact: ({ expectedRevision }) => ({ json: {
      modelId: "current", modelRevision: expectedRevision, targetRevision: expectedRevision + 1,
      dashboardCoverage: "complete", previewCoverage: "complete", dashboards: [], previews: [],
    } }),
    validate: () => ({
      json: { usedRelationships: [], grain: "Detail rows", sql: "SELECT id FROM notes", warnings: [] },
    }),
  };
  page.on("pageerror", error => errors.push(error.message));
  t.after(() => expect(errors).toEqual([]));
  const sources = {
    "/assets/common/": "src/schemii/common/web/assets/", "/schemoo-assets/": "src/schemii/schemoo/web/",
    "/assets/": "src/schemii/schemii/web/assets/",
  };
  await page.route("**/*", async route => {
    const request = route.request(), path = new URL(request.url()).pathname;
    if (path === "/schemoo") return route.fulfill({ path: "src/schemii/schemoo/web/index.html" });
    for (const [prefix, root] of Object.entries(sources)) {
      if (path.startsWith(prefix)) return route.fulfill({ path: root + path.slice(prefix.length) });
    }
    const send = json => route.fulfill({ json });
    if (path.endsWith("/auth/me")) return send({ user: { username: "tester" }, capabilities: api.capabilities });
    if (request.method() === "POST" && path === "/api/v1/schemer/dashboards/models/current/impact") {
      calls.push("POST /models/current/impact");
      return route.fulfill(await api.impact(request.postDataJSON()));
    }
    if (path.endsWith("/connections/discovery")) return send({ connections: [connection] });
    if (path.endsWith("/connections")) return send({ connections: [profile] });
    if (path.endsWith("/ai/status")) return send({ providers: api.providers });
    if (path.endsWith("/ai/settings")) return send({ actions: [] });
    if (path.endsWith("/ai/chats")) return send({ chats: [] });
    const key = request.method() + " " + path.slice("/api/v1/schemoo".length);
    calls.push(key);
    switch (key) {
      case "GET /catalog": return send(catalog);
      case "GET /models": return send({ models: api.models });
      case "POST /models": {
        const { sourceToken, ...body } = request.postDataJSON();
        expect(sourceToken).toBe(catalog.sourceToken);
        const model = { ...body, id: "current", revision: 1, layoutRevision: 1, exploreRevision: 1, database: catalog.database };
        api.models.push(model);
        return route.fulfill({ status: 201, json: model });
      }
      case "GET /models/current": return send(api.models[0]);
      case "GET /models/current/previews": return send({ previews: [] });
      case "GET /models/current/dependencies": return send({ dashboards: [] });
      case "DELETE /models/current": api.models = []; return route.fulfill({ status: 204 });
      case "POST /models/current/validate": return route.fulfill(api.validate(request.postDataJSON()));
      default: errors.push(key); return route.abort();
    }
  });
  const $ = selector => page.locator(selector);
  async function chooseSource() {
    await $("#library-content [role=combobox]").click();
    await page.getByRole("option", { name: /Archive/ }).click();
  }
  async function inspect() {
    await $("#model-library input[aria-label='Model name']").fill("My model");
    await $(".model-create-form button[type=submit]").click();
  }
  async function create() {
    await inspect();
    await page.getByRole("button", { name: "Create model", exact: true }).click();
    await expect($("#model-library")).toBeHidden();
    await expect($("#graph-status")).not.toHaveText("Checking relationships…");
  }
  return { page, api, $, chooseSource, inspect, create };
}
