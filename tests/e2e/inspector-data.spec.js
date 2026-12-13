import { expect, test } from "@playwright/test";

async function databaseDesignWorkspace(request) {
  const response = await request.get("/api/v1/schemii/workspaces");
  expect(response.ok()).toBe(true);
  const body = await response.json();
  const workspace = body.workspaces.find(item => (
    item.database === "schemii_migration_demo" && item.namespace === "public"
  ));
  expect(workspace, "the resettable demo workspace should target schemii_migration_demo.public").toBeTruthy();
  return workspace;
}

async function bookstoreWorkspace(request) {
  const response = await request.get("/api/v1/schemii/workspaces");
  expect(response.ok()).toBe(true);
  const body = await response.json();
  const workspace = body.workspaces.find(item => (
    item.database === "schemii_test" && item.namespace === "bookstore"
  ));
  expect(workspace, "the seeded bookstore workspace should be available").toBeTruthy();
  return workspace;
}

async function selectTableOnCanvas(page, tableName) {
  // A saved camera position can put the target outside the clipped canvas.
  await page.getByRole("button", { name: "Fit tables", exact: true }).click();
  const card = page.locator(`.table-card[data-table-name="${tableName}"]`);
  const header = card.locator(".table-head");
  await expect(header).toBeInViewport();
  await header.click();
  await expect(card).toHaveAttribute("aria-pressed", "true");
}

async function expectTableConsoleGeometry(page) {
  // Wait for pane/viewport transitions, then measure the actual runtime children:
  // createSqlConsole inserts Explain/Analyze before the native textarea.
  await expect(async () => {
    const geometry = await page.locator("#inspector-console-content").evaluate(content => {
      const box = node => {
        const rect = node.getBoundingClientRect();
        return { top: rect.top, bottom: rect.bottom, left: rect.left, right: rect.right, height: rect.height };
      };
      const actions = content.querySelector(".query-plan-actions");
      const styles = getComputedStyle(actions);
      return {
        content: box(content),
        actions: box(actions),
        actionHeight: box(actions.querySelector("button")).height,
        actionPadding: parseFloat(styles.paddingTop) + parseFloat(styles.paddingBottom),
        editor: box(content.querySelector("textarea")),
        footer: box(content.querySelector("footer")),
        overflow: content.scrollWidth > content.clientWidth || document.documentElement.scrollWidth > innerWidth,
      };
    });
    expect(geometry.actions.height, "toolbar must not consume the editor's spare height")
      .toBeLessThanOrEqual(geometry.actionHeight + geometry.actionPadding + 2);
    expect(Math.abs(geometry.actions.top - geometry.content.top)).toBeLessThanOrEqual(2);
    expect(Math.abs(geometry.editor.top - geometry.actions.bottom), "query starts directly below the toolbar")
      .toBeLessThanOrEqual(2);
    expect(geometry.editor.height).toBeGreaterThan(80);
    expect(Math.abs(geometry.editor.bottom - geometry.footer.top)).toBeLessThanOrEqual(2);
    expect(Math.abs(geometry.footer.bottom - geometry.content.bottom)).toBeLessThanOrEqual(2);
    expect(geometry.editor.left).toBeGreaterThanOrEqual(geometry.content.left - 1);
    expect(geometry.editor.right).toBeLessThanOrEqual(geometry.content.right + 1);
    expect(geometry.overflow).toBe(false);
  }).toPass({ timeout: 7_500 });
}

test("table console keeps its query below a compact toolbar with rows collapsed on desktop and mobile", async ({ page, request }, testInfo) => {
  const workspace = await bookstoreWorkspace(request);
  await page.goto(`/?workspace=${workspace.id}&layer=tables&table=authors`);
  await page.getByRole("button", { name: "Open table rows and console" }).click();
  await page.locator("#show-inspector-console").click();
  await expect(page.locator("#inspector-rows-content")).toBeHidden();
  if (testInfo.project.name === "desktop-chromium") await expect(page.locator("#inspector")).toBeVisible();
  else await expect(page.locator("#inspector")).toBeHidden();

  const draft = page.getByRole("textbox", { name: "Table-scoped read-only SQL query" });
  await expect(draft).toHaveValue('SELECT *\nFROM "bookstore"."authors"\nLIMIT 100;');
  await expectTableConsoleGeometry(page);

  // Long drafts must scroll inside the same editor, with a usable caret/selection.
  const statement = "SELECT 260 AS alignment_marker;";
  const sql = `${statement}\n${Array.from({ length: 120 }, (_, i) => `-- draft line ${i}`).join("\n")}`;
  await draft.fill(sql);
  await draft.press("Control+End");
  await expect.poll(() => draft.evaluate(node => node.scrollTop)).toBeGreaterThan(0);
  await expectTableConsoleGeometry(page);
  await draft.press("Control+Home");
  // Chromium may scroll within the textarea's top padding when revealing Home.
  await expect.poll(() => draft.evaluate(node => node.scrollTop))
    .toBeLessThanOrEqual(await draft.evaluate(node => parseFloat(getComputedStyle(node).paddingTop) + 1));
  expect(await draft.evaluate(node => node.selectionStart)).toBe(0);
  await draft.press("Shift+End");
  expect(await draft.evaluate(node => node.value.slice(node.selectionStart, node.selectionEnd))).toBe(statement);
  await draft.press("Control+Enter");
  await expect(page.locator("#inspector-sql-results tbody")).toContainText("260");

  await page.locator("#show-inspector-console").click();
  await expect(draft).toHaveValue(sql);
  await expectTableConsoleGeometry(page);
  await page.locator("#inspector-rows-header").click({ button: "right" });
  await expect(page.locator("#main-layout")).toHaveClass(/inspector-data-maximized/);
  await expectTableConsoleGeometry(page);
  await page.locator("#inspector-rows-header").click({ button: "right" });
  await expect(page.locator("#main-layout")).not.toHaveClass(/inspector-data-maximized/);
  await expectTableConsoleGeometry(page);
});

test("inspector ports database rows and the console workflow while migration stays separate", async ({ page, request }, testInfo) => {
  const desktop = testInfo.project.name === "desktop-chromium";
  const workspace = await databaseDesignWorkspace(request);
  await page.goto(`/?workspace=${workspace.id}&layer=tables`);

  await selectTableOnCanvas(page, "tasks");
  await page.getByRole("button", { name: "Open table rows and console" }).click();

  await expect(page.locator("#inspector-data-workspace")).toBeVisible();
  await expect(page.locator("#inspector-data-workspace")).toHaveClass(/open/);
  if (desktop) await expect(page.locator("#inspector")).toBeVisible();
  else await expect(page.locator("#inspector")).toBeHidden();
  await expect(page.locator("#inspector-rows-body .data-grid")).toBeVisible();
  await expect(page.locator("#inspector-rows-body tbody tr")).toHaveCount(5);
  await expect(page.getByRole("button", { name: "Open full row preview" })).toBeEnabled();

  await page.locator("#show-inspector-console").click();
  const switchingPaneState = await page.locator("#inspector-data-workspace").evaluate(workspace => ({
    rowsHidden: workspace.querySelector("#inspector-rows-content").hidden,
    consoleHidden: workspace.querySelector("#inspector-console-content").hidden,
  }));
  expect(switchingPaneState).toEqual({ rowsHidden: false, consoleHidden: false });
  await expect(page.locator("#inspector-rows-content")).toHaveJSProperty("hidden", true);
  await expect(page.locator("#inspector-console-content")).toHaveJSProperty("hidden", false);
  const draft = page.getByRole("textbox", { name: "Table-scoped read-only SQL query" });
  await expect(draft).toHaveValue('SELECT *\nFROM "public"."tasks"\nLIMIT 100;');
  await page.locator("#run-inspector-sql").click();
  await expect(page.locator("#inspector-data-workspace")).toHaveAttribute("data-active-pane", "rows");
  await expect(page.locator("#inspector-sql-results .sql-result-card")).toBeVisible();
  await expect(page.locator("#inspector-sql-results tbody tr")).toHaveCount(5);

  if (desktop) {
    const dockHover = await page.locator("#table-inspector-toggle").evaluate(toggle => {
      const style = document.createElement("span").style;
      style.backgroundColor = getComputedStyle(toggle).getPropertyValue("--panel-3").trim();
      return style.backgroundColor;
    });
    const dataHover = "rgb(23, 29, 37)";
    for (const [hoverTarget, surface, highlight] of [
      ["#table-inspector-toggle", "#table-inspector-toggle", dockHover],
      ["#show-inspector-rows", "#inspector-rows-header", dataHover],
      ["#show-inspector-console", "#show-inspector-console", dataHover],
    ]) {
      const button = page.locator(hoverTarget);
      const painted = page.locator(surface);
      await expect(button).toBeVisible();
      await expect(painted).not.toHaveCSS("background-color", highlight);
      await button.hover();
      await expect(painted).toHaveCSS("background-color", highlight);
    }
  }

  await page.locator("#inspector-rows-header").click({ button: "right" });
  await expect(page.locator("#main-layout")).toHaveClass(/inspector-data-maximized/);
  await expect(page.locator("#inspector")).toBeHidden();
  await page.locator("#inspector-rows-header").click({ button: "right" });
  await expect(page.locator("#main-layout")).not.toHaveClass(/inspector-data-maximized/);
  if (desktop) await expect(page.locator("#inspector")).toBeVisible();
  else await expect(page.locator("#inspector")).toBeHidden();

  if (desktop) await page.locator("#table-inspector-toggle").click();
  else await page.locator("#minimize-inspector-data").click();
  await expect(page.locator("#inspector-data-workspace")).toBeHidden();
  await page.locator("#table-inspector-toggle").click();
  await expect(page.locator("#inspector")).toHaveAttribute("data-ui-dock-state", "minimized");
  await page.locator("#table-inspector-toggle").click({ button: "right" });
  await expect(page.locator("#inspector")).toHaveAttribute("data-ui-dock-state", "expanded");
  await expect(page.locator("#inspector-data-workspace")).toBeVisible();

  await expect(page.locator(".tool-rail #review-migration-button")).toBeEnabled();
  await page.locator("#objects-button").click();
  await expect(page.locator("#objects-dialog")).toBeVisible();
  await expect(page.locator("#objects-dialog #review-migration-button")).toHaveCount(0);
});

test("inspector and full previews append rows automatically from the shared cursor pager", async ({ page, request }) => {
  const workspace = await bookstoreWorkspace(request);
  await page.goto(`/?workspace=${workspace.id}&layer=tables`);

  await selectTableOnCanvas(page, "orders");
  await page.getByRole("button", { name: "Open table rows and console" }).click();
  const inspectorRows = page.locator("#inspector-rows-body tbody tr");
  await expect(inspectorRows).toHaveCount(100);
  await expect(page.getByRole("button", { name: "Load next page" })).toHaveCount(0);

  await page.locator("#inspector-rows-body").evaluate(container => {
    container.scrollTop = container.scrollHeight;
    container.dispatchEvent(new Event("scroll"));
  });
  await expect(inspectorRows).toHaveCount(200);
  await expect(page.locator("#inspector-rows-status")).toContainText("scroll for more");

  await page.getByRole("button", { name: "Open full row preview" }).click();
  const dialog = page.locator("#relation-preview-dialog");
  await expect(dialog).toBeVisible();
  await expect(dialog.locator("tbody tr")).toHaveCount(200);
  await dialog.locator("#relation-preview-body").evaluate(container => {
    container.scrollTop = container.scrollHeight;
    container.dispatchEvent(new Event("scroll"));
  });
  await expect(dialog.locator("tbody tr")).toHaveCount(300);
  await expect(dialog.locator("#relation-preview-status")).toContainText("scroll for more");
});

test("changing tables resets the inspector query and results without breaking pane transitions", async ({ page, request }) => {
  const workspace = await bookstoreWorkspace(request);
  await page.goto(`/?workspace=${workspace.id}&layer=tables&table=authors`);
  await page.getByRole("button", { name: "Open table rows and console" }).click();
  await expect(page.locator("#inspector-rows-body .data-grid")).toBeVisible();
  await page.locator("#show-inspector-console").click();
  const draft = page.getByRole("textbox", { name: "Table-scoped read-only SQL query" });
  await draft.fill("SELECT 'old table result' AS inspector_marker;");
  await page.locator("#run-inspector-sql").click();
  await expect(page.locator("#inspector-sql-results")).toContainText("old table result");

  await page.locator("#minimize-inspector-data").click();
  await page.locator("#table-inspector-close").click();
  await selectTableOnCanvas(page, "books");
  await page.getByRole("button", { name: "Open table rows and console" }).click();
  await expect(page.locator("#inspector-rows-title")).toHaveText("books rows");
  await expect(page.locator("#inspector-rows-body .data-grid")).toBeVisible();
  await expect(page.locator("#inspector-sql-results")).not.toContainText("old table result");
  await page.locator("#show-inspector-console").click();
  await expect(draft).toHaveValue('SELECT *\nFROM "bookstore"."books"\nLIMIT 100;');

  // Reverse direction while the shared slide transition is still settling.
  await page.locator("#show-inspector-rows").click();
  await page.locator("#show-inspector-console").click();
  await expect(draft).toBeVisible();
  await expect(page.locator("#inspector-rows-content")).toHaveJSProperty("hidden", true);
  await page.locator("#minimize-inspector-data").click();
  await page.getByRole("button", { name: "Open table rows and console" }).click();
  await expect(page.locator("#inspector-data-workspace")).toHaveClass(/open/);
  await expect(page.locator("#inspector-data-workspace")).toHaveJSProperty("inert", false);
  await expect(page.locator("#inspector-rows-body .data-grid")).toBeVisible();
});

test("late rows from the previous table cannot replace the newly selected table", async ({ page, request }) => {
  const workspace = await bookstoreWorkspace(request);
  let releaseOldRows;
  const oldRowsGate = new Promise(resolve => { releaseOldRows = resolve; });
  let notifyOldRows;
  const oldRowsStarted = new Promise(resolve => { notifyOldRows = resolve; });
  let heldFirstPage = false;
  await page.route("**/relations/*/rows?*", async route => {
    if (heldFirstPage) return route.continue();
    heldFirstPage = true;
    const response = await route.fetch();
    notifyOldRows();
    await oldRowsGate;
    await route.fulfill({ response });
  });

  try {
    await page.goto(`/?workspace=${workspace.id}&layer=tables&table=authors`);
    await page.getByRole("button", { name: "Open table rows and console" }).click();
    await oldRowsStarted;
    await expect(page.locator("#inspector-rows-status")).toContainText("Loading");
    await page.locator("#minimize-inspector-data").click();
    await page.locator("#table-inspector-close").click();
    await selectTableOnCanvas(page, "books");
    await page.getByRole("button", { name: "Open table rows and console" }).click();
    const grid = page.locator("#inspector-rows-body .data-grid");
    await expect(grid).toBeVisible();
    await expect(grid.locator("thead")).toContainText("isbn");
    const newTableRows = await grid.locator("tbody").innerText();
    const oldResponse = page.waitForResponse(response => response.url().includes("/rows?") && response.request().resourceType() === "fetch");
    releaseOldRows();
    await (await oldResponse).finished();
    await page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))));
    await expect(page.locator("#inspector-rows-title")).toHaveText("books rows");
    await expect(grid.locator("thead")).toContainText("isbn");
    await expect(grid.locator("tbody")).toHaveText(newTableRows, { useInnerText: true });
    await expect(page.locator("#refresh-inspector-rows")).toBeEnabled();
  } finally {
    releaseOldRows();
    await page.unrouteAll({ behavior: "wait" });
  }
});
