import { expect, test } from "@playwright/test";

test("application menu stays visible near either viewport edge and after resizing", async ({ page }) => {
  await page.goto("/schemoo");
  await page.getByRole("button", { name: "Close model library", exact: true }).click();
  const trigger = page.locator(".ui-product-navigation > summary");
  await expect(trigger).toHaveAccessibleName(/Apps.*Switch application/);
  const surface = page.getByRole("navigation", { name: "Schemii applications" });
  for (const width of [412, 320, 1280]) {
    await page.setViewportSize({ width, height: 850 });
    if (!await surface.isVisible()) await trigger.click();
    await expect(surface.getByRole("link", { name: "Schemii Schema design", exact: true })).toBeVisible();
    await expect.poll(async () => {
      const box = await surface.boundingBox();
      return box && box.x >= 7 && box.x + box.width <= width - 7;
    }).toBe(true);
  }
  await page.keyboard.press("Escape");
  await expect(surface).toBeHidden();
  await expect(trigger).toBeFocused();
  await trigger.click();
  await surface.getByRole("link", { name: "Schemii Schema design", exact: true }).click();
  await expect(page).toHaveURL(/\/$/);
});

test("Schemer launcher waits for permissions and supports keyboard switching", async ({ page }) => {
  let release;
  const ready = new Promise(resolve => { release = resolve; });
  await page.route("**/api/v1/auth/me", async route => {
    await ready;
    await route.fulfill({ json: { user: { username: "reader" }, capabilities: ["schemer:access"] } });
  });
  await page.goto("/schemer");
  const trigger = page.locator(".ui-product-navigation > summary");
  const surface = page.getByRole("navigation", { name: "Schemii applications" });
  await trigger.press("Enter");
  await expect(surface.getByRole("status")).toBeVisible();
  await expect(surface.getByRole("link")).toHaveCount(0);
  release();
  await expect(surface.getByRole("link")).toHaveText([/Schemer/, /reader/]);
  await trigger.press("ArrowDown");
  await expect(surface.locator('[aria-current="page"]')).toBeFocused();
  await page.keyboard.press("End");
  await expect(surface.getByRole("button", { name: "Sign out" })).toBeFocused();
  await page.keyboard.press("Escape");
  await expect(surface).toBeHidden();
  await expect(trigger).toBeFocused();
});
