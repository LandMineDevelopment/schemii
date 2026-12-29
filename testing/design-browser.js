// Offline component regression. Use the Chromium build installed with Playwright.
import { readFileSync } from "node:fs";
import { chromium, expect as check } from "@playwright/test";

const expect = check.configure({ timeout: 1800 });
const index = readFileSync("src/schemii/schemii/web/index.html", "utf8");

async function component(t, viewport) {
  const browser = await chromium.launch();
  t.after(() => browser.close());
  const page = await browser.newPage({ viewport });
  page.setDefaultTimeout(2500);
  const errors = [];
  page.on("pageerror", error => errors.push(error));
  await page.route("**/*", route => {
    const { pathname } = new URL(route.request().url());
    if (pathname === "/") return route.fulfill({
      contentType: "text/html",
      body: viewport ? index.replace(/<script type="module".*?<\/script>/g, "")
        : '<script type="importmap">{"imports":{"#common/":"/assets/common/"}}</script>',
    });
    const asset = pathname.match(/^\/assets\/(common\/)?([\w-]+\.(?:js|css|svg))$/);
    if (!asset) return route.abort();
    const product = asset[1] ? "common" : "schemii";
    return route.fulfill({ path: `src/schemii/${product}/web/assets/${asset[2]}` });
  });
  await page.goto("https://component.invalid/");
  return { page, errors };
}

export { component, expect, index };
