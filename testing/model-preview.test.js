import assert from "node:assert/strict";
import { test } from "node:test";
import { desktop, editor, expect, phone, table } from "./model-editor-fixture.js";

const capture = (page, name) => process.env.SCHEMII_SCREENSHOTS &&
  page.screenshot({ path: `${process.env.SCHEMII_SCREENSHOTS}/${name}.png` });

async function open(t, options, viewport = desktop) {
  const fixture = await editor(t, options);
  const { page, chooseSource, create } = fixture;
  await page.setViewportSize(viewport);
  await page.goto("https://model.invalid/schemoo");
  await chooseSource();
  await create();
  return fixture;
}

test("a changed model blocks execution without recording a failure, then recovers when reverted", async t => {
  const { page, api, $ } = await open(t, {}, phone);
  await expect($("#run")).toBeEnabled();
  await $("#show-filters").click();
  await page.getByRole("button", { name: "Add model filter scope" }).click();
  await page.getByRole("button", { name: "Fixed rule" }).click();
  await $(".mf-dialog input[placeholder='Search source or column']").click();
  await page.getByRole("option", { name: "notes · title" }).click();
  await page.getByRole("button", { name: "Apply to model" }).click();
  await $("#show-query").click();
  await expect($("#sql")).toContainText("SELECT");
  await expect($("#run")).toBeDisabled();
  await expect($("#explain")).toBeDisabled();
  await expect($("#draft-status")).toContainText("Save model");
  await expect($("#error")).toBeHidden();
  await expect($("#result-status")).toHaveText("Nothing run yet");
  await capture(page, "dirty-preview");
  page.once("dialog", dialog => dialog.accept());
  await page.getByRole("button", { name: "Delete scope Model filter" }).click();
  await expect($("#run")).toBeEnabled();
  await expect($("#save-model")).toBeDisabled();
  await expect($("#error")).toBeHidden();
  await expect($("#draft-status")).not.toContainText("Save model");
  assert(!api.calls.some(call => call.endsWith("/executions")));
  await $("#model-name").fill("Changed");
  await expect($("#run")).toBeDisabled();
  await $("#model-name").fill("My model");
  await expect($("#run")).toBeEnabled();
});

test("empty and unavailable previews recover without a reload or rejected empty validations", async t => {
  const { api, page, $ } = await open(t, {});
  const validations = () => api.calls.filter(call => call.endsWith("/validate")).length;
  await expect($("#run")).toBeEnabled();
  assert.equal(validations(), 1);
  api.models[0].explore.fields = [];
  await $("#reload-model").click();
  await expect($("#graph-status")).toContainText("Select at least one");
  await expect($("#run")).toBeDisabled();
  assert.equal(validations(), 1);
  const valid = api.validate;
  api.validate = () => ({ status: 503, json: { error: { message: "Temporarily offline" } } });
  await page.getByRole("button", { name: "Add notes.id to preview" }).click();
  await expect($("#graph-status")).toContainText("Validation unavailable");
  await $("#show-explore").click();
  await expect($("#plan-status")).toContainText("Temporarily offline");
  await expect($("#run")).toBeDisabled();
  await capture(page, "preview-recheck");
  api.validate = valid;
  await page.getByRole("button", { name: "Recheck preview" }).click();
  await expect($("#run")).toBeEnabled();
  await page.getByRole("button", { name: "Remove notes.id from preview" }).click();
  await expect($("#plan-status")).toContainText("Select at least one");
  await expect($("#run")).toBeDisabled();
  assert.equal(validations(), 3);
  assert.equal(api.calls.filter(call => call === "GET /catalog").length, 2);
});

test("validation follows the picker, working previews describe Save preview as, and the entire filter label works", async t => {
  const { api, page, $ } = await open(t, { tables: [table("authors", ["id", "name"]), table("books", ["id", "title"])] });
  api.validate = () => ({ status: 422, json: { error: {
    message: "Starting object authors cannot reach books. Connect the sources or remove a disconnected output or filter.",
  } } });
  await $("#show-explore").click();
  const field = $(".preview-add input").first();
  await field.click();
  await page.getByRole("option", { name: "books · title" }).click();
  await page.getByRole("button", { name: "Add preview output" }).click();
  await expect($("#plan-status")).toContainText("cannot reach books");
  await expect(field).toBeFocused();
  await expect(field).toHaveAttribute("aria-expanded", "true");
  await expect.poll(() => field.evaluate(node => {
    const box = node.getBoundingClientRect();
    return document.elementFromPoint(box.x + box.width / 2, box.y + box.height / 2) === node;
  })).toBe(true);
  await capture(page, "preview-picker");
  await page.keyboard.press("Escape");
  await expect($("#saved-previews p")).toContainText("Save preview as");
  await expect($("#saved-previews button").filter({ hasText: "Save preview as" })).toBeEnabled();
  await page.setViewportSize(phone);
  const add = page.getByRole("button", { name: "Add report filter group" });
  await add.click({ position: { x: 70, y: 20 } });
  await expect($("#report-filters summary").first()).toHaveText("Report filter 1");
  await expect($("#report-filters summary").first()).toBeFocused();
  await add.click({ position: { x: 14, y: 20 } });
  await expect($("#report-filters summary").nth(1)).toHaveText("Report filter 2");
});

test("invalid calculated fields and errors remain visible after narrowing the dialog", async t => {
  const { page, $ } = await open(t, {});
  await page.emulateMedia({ reducedMotion: "reduce" });
  await $(".sc-node-header").click();
  await page.getByRole("button", { name: "Add calculated source" }).click();
  await page.getByLabel("Calculated source name").fill("Rates");
  await page.getByLabel("Field 1 name").fill("Doubled");
  await page.getByRole("button", { name: "Apply to model" }).click();
  const first = $(".derived-dialog input[aria-invalid=true]").first();
  await expect(first).toBeFocused();
  await page.setViewportSize(phone);
  await expect(first).toHaveAttribute("aria-expanded", "false");
  await expect(first).toBeInViewport({ ratio: 1 });
  await expect($(".mf-dialog-error")).toBeInViewport({ ratio: 1 });
  assert((await first.boundingBox()).y + (await first.boundingBox()).height < (await $(".mf-dialog-footer").boundingBox()).y);
  await capture(page, "derived-error");
  await first.press("ArrowDown");
  await expect(first).toHaveAttribute("aria-expanded", "true");
  await first.press("Escape");
  await $(".derived-dialog").getByRole("button", { name: "Cancel" }).click();
  await $("#open-models").click();
  const name = $(".model-create-form input").first();
  await expect(name).toHaveCSS("font-size", "16px");
  assert((await name.boundingBox()).height >= 42);
  await capture(page, "library-phone");
});
