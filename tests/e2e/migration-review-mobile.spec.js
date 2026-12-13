import { expect, test } from "@playwright/test";

const sql = `CREATE TABLE public.qa_projects (
  project_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  code character varying(24) NOT NULL UNIQUE,
  budget numeric(12, 2) NOT NULL DEFAULT 0,
${Array.from({ length: 32 }, (_, index) => `  detail_${String(index + 1).padStart(2, "0")} text,`).join("\n")}
  CONSTRAINT qa_projects_budget_check CHECK (budget >= 0),
  CONSTRAINT qa_projects_long_identifier_check CHECK (very_long_column_identifier_that_must_wrap_in_the_mobile_review_without_changing_the_sql_text IS NOT NULL)
);`;

async function databaseWorkspace(request) {
  const response = await request.get("/api/v1/schemii/workspaces");
  expect(response.ok()).toBe(true);
  const { workspaces } = await response.json();
  const workspace = workspaces.find(item => item.database === "schemii_test" && item.namespace === "bookstore" && item.connectionId)
    || workspaces.find(item => item.connectionId && item.database && item.namespace);
  expect(workspace, "An existing database-backed workspace is required").toBeTruthy();
  return workspace;
}

test("Compact migration review separates conflict paths and keeps rebuild guidance readable", async ({ page, request }) => {
  const workspace = await databaseWorkspace(request);
  const objectPath = "public.purchase_orders.transaction_reference";
  const root = `**/api/v1/schemii/workspaces/${workspace.id}`;
  await page.route(`${root}/migration-executions?*`, route => route.fulfill({ json: { executions: [] } }));
  await page.route(`${root}/migration-plans`, route => route.fulfill({ json: {
    id: "plan_conflict_fixture", status: "blocked", complete: false, applyCapable: false,
    designRevision: 1, baselineRevision: 1, driftStatus: "none", expiresAt: "2030-12-01T00:00:00Z",
    steps: [], blockingDifferences: [], warnings: [], externalChanges: [], columnTypeConversions: [],
    conflicts: [{
      id: "reference", category: "column_type", objectKind: "column", objectPath,
      summary: "The saved design and PostgreSQL have different type definitions.",
      baselineValue: "text", designValue: "varchar(30)", liveValue: "varchar(96)",
      allowedResolutions: ["pull_live", "keep_design"],
    }],
    columnOrderRebuilds: [{
      tableId: "orders", tableName: "purchase_orders", eligible: true, containsData: true, selected: false,
      currentOrder: ["id", "transaction_reference", "date"], desiredOrder: ["id", "date", "transaction_reference"],
    }],
  } }));
  await page.setViewportSize({ width: 320, height: 568 });
  await page.goto(`/?workspace=${encodeURIComponent(workspace.id)}`);
  await page.locator("#review-migration-button").click();
  const body = page.locator("#migration-review-body");
  const path = body.locator(".migration-conflict header code");
  await expect(path).toHaveText(objectPath);
  expect(await path.evaluate(node => {
    const rect = node.getBoundingClientRect();
    return [...node.parentElement.querySelectorAll(".migration-badge")].every(badge => {
      const box = badge.getBoundingClientRect();
      return box.right <= rect.left || box.bottom <= rect.top;
    });
  })).toBe(true);
  expect(await body.evaluate(node => node.scrollWidth - node.clientWidth)).toBeLessThanOrEqual(1);
  for (const selector of [".migration-conflict header code", ".migration-conflict-choices small", ".migration-rebuild-orders code"]) {
    expect(await body.locator(selector).first().evaluate(node => parseFloat(getComputedStyle(node).fontSize))).toBeGreaterThanOrEqual(12);
  }
  await body.locator(".migration-rebuild-group.populated button").click();
  const help = page.locator('[data-rebuild-help-kind="populated"]');
  await expect(help.getByRole("button", { name: "Got it" })).toBeInViewport({ ratio: 0.99 });
  const note = help.locator(".migration-rebuild-help-privacy");
  await note.scrollIntoViewIfNeeded();
  await expect(note).toBeInViewport();
  expect(await note.evaluate(node => parseFloat(getComputedStyle(node).fontSize))).toBeGreaterThanOrEqual(12);
});

test("mobile migration review exposes complete readable SQL and keeps actions in place", async ({ page, request }) => {
  const workspace = await databaseWorkspace(request);
  let planRequests = 0;
  const expression = "  lower(code)  ";
  const custom = { columnId: "code", strategy: "custom", expression: expression.trim() };
  await page.route(`**/api/v1/schemii/workspaces/${workspace.id}/migration-executions?*`, route => {
    expect(route.request().method()).toBe("GET");
    return route.fulfill({ json: { executions: [] } });
  });
  await page.route(`**/api/v1/schemii/workspaces/${workspace.id}/migration-plans`, async route => {
    expect(route.request().method()).toBe("POST");
    planRequests += 1;
    if (planRequests > 1) {
      expect(route.request().postDataJSON().columnTypeConversions).toEqual([custom]);
    }
    if (planRequests === 2) {
      // The pending request must keep the disclosure mounted and inert.
      await expect(page.locator("#migration-status")).toContainText("Refreshing review");
      await expect(page.locator(".migration-step[open] pre")).toHaveText(sql);
      await expect(page.locator("#migration-review-body")).toHaveJSProperty("inert", true);
      return route.fulfill({ status: 503, json: { error: { message: "Temporarily unavailable" } } });
    }
    return route.fulfill({ json: {
      id: "plan_mobile_review_fixture",
      status: "reviewable",
      applyCapable: true,
      complete: true,
      designRevision: 1,
      baselineRevision: 1,
      driftStatus: "none",
      expiresAt: "2026-12-01T00:00:00Z",
      destructive: false,
      requiresExternalChangeAcknowledgement: false,
      blockingDifferences: [],
      warnings: [],
      externalChanges: [],
      conflicts: [],
      columnOrderRebuilds: [],
      columnTypeConversions: [{
        columnId: "code", tableId: "projects", tableName: "qa_projects", columnName: "code",
        sourceType: "text", targetType: "varchar(24)", defaultExpression: "code::varchar(24)",
        reason: "The target type can narrow values.",
        ...(planRequests === 1 ? { strategy: "strict" } : custom),
      }],
      steps: [{ index: 1, operation: "create_table", objectPath: "public.qa_projects", objectKind: "table", sql,
        destructive: false, dataMovement: false, requiresLock: false }],
    } });
  });

  await page.setViewportSize({ width: 390, height: 844 });
  await page.goto(`/?workspace=${encodeURIComponent(workspace.id)}`);
  const openReview = page.locator("#review-migration-button");
  await expect(openReview).toBeEnabled();
  await openReview.click();
  const dialog = page.locator("#migration-dialog");
  const step = dialog.locator(".migration-step");
  const summary = step.locator("summary");
  const showSql = summary.locator(".migration-step-show");
  const hideSql = summary.locator(".migration-step-hide");
  await expect(showSql).toBeVisible();
  await expect(hideSql).toBeHidden();
  await expect(step.locator("pre")).toBeHidden();
  await summary.focus();
  await page.keyboard.press("Enter");
  await expect(summary).toBeFocused();
  await expect(hideSql).toBeVisible();
  await expect(showSql).toBeHidden();
  await expect(step.locator("pre")).toBeVisible();
  expect(await step.locator("pre code").textContent()).toBe(sql);
  expect(planRequests).toBe(1);

  const layout = await dialog.evaluate(element => {
    const pre = element.querySelector(".migration-step > pre");
    const style = getComputedStyle(pre);
    const footer = element.querySelector(".ui-dialog__actions");
    const body = element.querySelector(".migration-review-body");
    const dialogRect = element.getBoundingClientRect();
    const footerRect = footer.getBoundingClientRect();
    const bodyRect = body.getBoundingClientRect();
    return {
      fontSize: parseFloat(style.fontSize),
      whiteSpace: style.whiteSpace,
      preFits: pre.scrollWidth <= pre.clientWidth + 1,
      dialogFits: element.scrollWidth <= element.clientWidth + 1,
      dialogInsideViewport: dialogRect.left >= -1 && dialogRect.right <= window.innerWidth + 1,
      footerInsideViewport: footerRect.bottom <= window.innerHeight + 1,
      footerBelowBody: footerRect.top >= bodyRect.bottom - 1,
      footerTop: footerRect.top,
      bodyCanScroll: body.scrollHeight > body.clientHeight,
    };
  });
  expect(layout.fontSize).toBeGreaterThanOrEqual(12);
  expect(layout.whiteSpace).toBe("pre-wrap");
  expect(layout.preFits).toBe(true);
  expect(layout.dialogFits).toBe(true);
  expect(layout.dialogInsideViewport).toBe(true);
  expect(layout.footerInsideViewport).toBe(true);
  expect(layout.footerBelowBody).toBe(true);
  expect(layout.bodyCanScroll).toBe(true);

  await dialog.locator(".migration-review-body").evaluate(body => { body.scrollTop = body.scrollHeight; });
  const footerTopAfterScroll = await dialog.locator(".ui-dialog__actions").first().evaluate(footer => footer.getBoundingClientRect().top);
  expect(Math.abs(footerTopAfterScroll - layout.footerTop)).toBeLessThan(1);
  await expect(dialog.getByRole("button", { name: "Apply migration" })).toBeVisible();
  await expect(dialog.getByRole("button", { name: "Close", exact: true })).toBeVisible();
  await summary.click();
  await expect(showSql).toBeVisible();
  await expect(hideSql).toBeHidden();
  await expect(step.locator("pre")).toBeHidden();
  await summary.click();
  await dialog.getByText("Custom USING expression", { exact: true }).click();
  const draft = dialog.getByRole("textbox", { name: "Custom USING expression for qa_projects.code" });
  await draft.fill(expression);
  await dialog.getByRole("button", { name: "Review custom conversion" }).click();
  await expect(dialog.getByRole("alert")).toBeVisible();
  await expect(step).toHaveCount(0);
  await expect(dialog.getByRole("button", { name: "Apply migration" })).toBeDisabled();
  await dialog.getByRole("button", { name: "Try again" }).click();
  await expect(step.locator("pre code")).toHaveText(sql);
  await expect(page.locator("#migration-review-body")).toHaveJSProperty("inert", false);
  await expect(draft).toHaveValue(expression);
  await expect(dialog.getByText("Custom conversion selected for this review.")).toBeVisible();
  expect(planRequests).toBe(3);
});
