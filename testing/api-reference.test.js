// Intercept every request. External viewers are blocked first, then stubbed on retry.
import assert from "node:assert/strict";
import { test } from "node:test";
import { fileURLToPath } from "node:url";
import { chromium, expect } from "@playwright/test";

const origin = "https://reference.invalid";
const assets = new URL("../src/schemii/common/web/assets/", import.meta.url);
const swagger = `
  window.SwaggerUIBundle = Object.assign(options => {
    document.querySelector(options.dom_id).textContent = options.url;
    options.onComplete();
  }, { presets: { apis: {} } });
`;
const redoc = `
  window.Redoc = { init(url, options, viewer, done) {
    viewer.textContent = url;
    done();
  }};
`;

test("CDN failure keeps the local reference usable and both viewers can retry", async t => {
  const browser = await chromium.launch();
  t.after(() => browser.close());
  const page = await browser.newPage();
  const errors = [];
  page.on("pageerror", error => errors.push(error));
  let blocked = true;
  await page.route("**/*", route => {
    const url = new URL(route.request().url());
    if (url.origin === origin) {
      const file = {
        "/assets/favicon.svg": "../../../schemii/web/assets/favicon.svg",
        "/docs": "api-reference.html",
        "/redoc": "api-reference.html",
        "/assets/common/api-reference.js": "api-reference.js",
        "/assets/common/ui.css": "ui.css",
      }[url.pathname];
      if (file) return route.fulfill({ path: fileURLToPath(new URL(file, assets)) });
    }
    if (url.hostname !== "cdn.jsdelivr.net" || blocked) return route.abort();
    if (url.pathname.endsWith(".css")) return route.fulfill({ contentType: "text/css", body: "" });
    return route.fulfill({
      contentType: "text/javascript",
      body: url.pathname.includes("swagger-ui") ? swagger : redoc,
    });
  });

  for (const [path, name] of [["/docs", "Swagger UI"], ["/redoc", "ReDoc"]]) {
    blocked = true;
    await page.goto(origin + path);
    await expect(page.getByRole("heading")).toHaveText(name + " couldn’t load");
    await expect(page.getByRole("link", { name: "Browse API map" })).toHaveAttribute("href", "/api-map");
    const schema = page.getByRole("link", { name: "OpenAPI JSON" });
    await expect(schema).toHaveAttribute("href", "/openapi.json");
    const retry = page.getByRole("link", { name: "Try again" });
    for (const [width, height] of [[1440, 900], [390, 844]]) {
      await page.setViewportSize({ width, height });
      await expect(schema).toBeInViewport({ ratio: 1 });
      await expect(retry).toBeInViewport({ ratio: 1 });
      assert.equal(await page.evaluate(() => document.documentElement.scrollWidth), width);
    }
    blocked = false;
    await retry.click();
    await expect(page.locator("#viewer")).toHaveText("/openapi.json");
    await expect(schema).toHaveCount(0);
    assert.deepEqual(errors, []);
  }
});
