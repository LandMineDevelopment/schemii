import assert from "node:assert/strict";
import { test } from "node:test";
import { modelFromCatalog } from "#model/model-draft.js";
import { desktop, editor, expect, phone } from "./model-editor-fixture.js";

const dashboard = {
  id: "sales & support", name: "Team activity", revision: 8, modelRevision: 3,
  issues: [
    { code: "model_revision", kind: "repin", path: "/modelRevision", message: "Update the dashboard to this model revision." },
    { code: "scope_missing", kind: "repair", path: "/selections/region", message: "Choose a replacement for Region." }],
  tiles: [{ id: "other", title: "Unaffected tile", issues: [] }, {
    id: "featured", title: "Most read notes", issues: [
      { code: "field_not_exposed", kind: "repair", path: "/dimensions/0", message: "notes.title is no longer exposed." },
      { code: "field_renamed", kind: "rename", path: "/detailFields/0", message: "Note ID is now Reference. The field still works." },
    ],
  }, {
    id: "count", title: "Monthly activity", issues: [
      { code: "source_missing", kind: "review", path: "/reportFilters/0", message: "The source is missing or access has changed." },
    ],
  }],
};
const preview = {
  id: "totals", name: "Note totals", revision: 2,
  issues: [{ code: "measure_revision", kind: "repin", path: "/explore/measure", message: "Choose Note count again to use revision 4." }],
};

async function editedModel(t, viewport) {
  const { page, api, $ } = await editor(t);
  const model = { ...modelFromCatalog("Notes", "source", "main", api.catalog), id: "current",
    database: api.catalog.database, revision: 3, layoutRevision: 5, exploreRevision: 7 };
  model.definition.sourceContract = { scope: "model", tables: [], relationships: [] };
  api.models = [model];
  const writes = [];
  await page.route("**/api/v1/schemoo/models/current", route => {
    if (route.request().method() !== "PUT") return route.fallback();
    const body = route.request().postDataJSON();
    writes.push(body);
    Object.assign(model, { definition: body.definition, name: body.name, revision: model.revision + 1 });
    return route.fulfill({ json: model });
  });
  await page.setViewportSize(viewport);
  await page.goto("https://model.invalid/schemoo?model=current");
  await expect($("#run")).toBeEnabled();
  const title = page.getByRole("checkbox", { name: "Expose notes.title" });
  await title.uncheck();
  const save = $("#save-model"), dialog = $(".model-impact");
  const confirm = dialog.getByRole("button", { name: "Save model" });
  const cancel = dialog.getByRole("button", { name: "Cancel" });
  async function capture(step) {
    if (process.env.SCHEMII_SCREENSHOTS) {
      await page.screenshot({ path: `${process.env.SCHEMII_SCREENSHOTS}/impact-${step}-${viewport.width}.png` });
    }
    if (await dialog.isVisible()) {
      assert(await dialog.evaluate(el => el.scrollWidth <= el.clientWidth && el.scrollHeight <= el.clientHeight));
      assert(await $(".impact-details").evaluate(el => el.scrollWidth <= el.clientWidth));
      await expect(cancel).toBeInViewport({ ratio: 1 });
      if (await confirm.isVisible()) await expect(confirm).toBeInViewport({ ratio: 1 });
    }
  }
  return { page, api, $, title, save, dialog, cancel, confirm, capture, writes };
}

for (const viewport of [desktop, phone]) {
  test(`review reports and previews, dismiss, recheck partial coverage and save at ${viewport.width}px`, async t => {
    const { page, api, $, title, save, dialog, cancel, confirm, capture, writes } = await editedModel(t, viewport);
    const empty = api.impact;
    const checks = [];
    api.impact = body => {
      checks.push(body);
      return { json: { ...empty(body).json, dashboards: [dashboard], previews: [preview, { id: "clean", name: "Unaffected preview", issues: [] }] } };
    };
    await save.click();
    await expect(cancel).toBeFocused();
    await expect($("#draft-status")).toHaveText("Checking model impact…");
    await expect(dialog).toContainText("1 dashboard · 2 tiles · 1 saved preview");
    await expect(dialog.locator("strong")).toHaveText(["Update dashboard", "Repair needed", "Repair needed", "Renamed", "Review", "Reselect measure"]);
    await expect(dialog.locator("code")).toHaveText(["/modelRevision", "/selections/region", "/dimensions/0", "/detailFields/0", "/reportFilters/0", "/explore/measure"]);
    await expect(dialog).not.toContainText("Unaffected");
    await expect(dialog).toContainText("Monthly activity");
    await expect(dialog).toContainText("Note totals");
    const link = dialog.getByRole("link", { name: /Team activity/ });
    await expect(link).toHaveAttribute("target", "_blank");
    await expect(link).toHaveAttribute("href", "/schemer?dashboard=sales%20%26%20support");
    await expect(link).toHaveAttribute("rel", "noopener");
    assert.equal(writes.length, 0);
    await capture("review");
    await page.keyboard.press("Escape");
    await expect(save).toBeFocused();
    await expect(title).not.toBeChecked();
    await expect(dialog).toHaveCount(0);
    assert.equal(writes.length, 0);

    await $("#model-name").fill("Updated notes");
    api.impact = body => {
      checks.push(body);
      return { json: { ...empty(body).json, dashboardCoverage: "unavailable", previewCoverage: "partial",
        previews: [{ ...preview, issues: [{ kind: "review", code: "access_denied", path: "/explore/fields/0",
          message: "You no longer have permission to read this source." }] }] } };
    };
    await save.click();
    await expect(dialog).toContainText("couldn’t check dashboards");
    await expect(dialog).toContainText("Some saved previews could not be checked");
    await expect(dialog).toContainText("permission");
    await expect(dialog.getByRole("link")).toHaveCount(0);
    await expect(dialog).not.toContainText(dashboard.name);
    await capture("partial");
    await confirm.click();
    await expect($("#draft-status")).toContainText("Saved · revision 4");
    assert.equal(writes.length, 1);
    assert.equal(checks.length, 2);
    assert.equal(writes[0].name, "Updated notes");
    assert.deepEqual(checks[1], { expectedRevision: 3, definition: writes[0].definition });
    assert.deepEqual(checks[1].definition.exposedFields.map(f => f.column), ["id"]);
    assert.equal(checks[1].definition.sourceContract.scope, "model");

    // A complete, clear result saves on the original click with no lingering confirmation.
    api.impact = body => ({ json: { ...empty(body).json, previews: [{ ...preview, issues: [] }] } });
    await title.check();
    await save.click();
    await expect($("#draft-status")).toContainText("Saved · revision 5");
    await expect(dialog).toHaveCount(0);
    assert.equal(writes.length, 2);
    assert.equal(api.calls.filter(key => key.endsWith("/impact")).length, 3);
    await capture("saved");
  });
}

test("a cancelled check cannot save or replace a later review, and a failed check can be retried", async t => {
  const { api, save, dialog, cancel, confirm, capture, writes, $ } = await editedModel(t, phone);
  const empty = api.impact, pending = Promise.withResolvers();
  api.impact = () => pending.promise;
  await save.click();
  await expect(cancel).toBeFocused();
  await expect(confirm).toBeHidden();
  await cancel.click();
  await expect(save).toBeFocused();
  api.impact = () => ({ status: 503, json: { error: { message: "Reports temporarily unavailable." } } });
  await save.click();
  await expect(dialog).toContainText("Reports temporarily unavailable");
  pending.resolve({ json: { ...empty({ expectedRevision: 3 }).json, dashboards: [dashboard] } });
  await capture("unavailable");
  await expect(dialog).not.toContainText(dashboard.name);
  assert.equal(writes.length, 0);
  api.impact = empty;
  await dialog.getByRole("button", { name: "Check again" }).click();
  await expect(dialog).toContainText("No affected dashboards");
  assert.equal(writes.length, 0);
  await confirm.click();
  await expect($("#draft-status")).toContainText("Saved · revision 4");
  assert.equal(writes.length, 1);
});

test("a Schemoo author without Schemer author rights can intentionally save without calling Schemer", async t => {
  const { api, save, dialog, cancel, confirm, capture, writes, $ } = await editedModel(t, phone);
  api.capabilities = ["schemoo:access"];
  await save.click();
  await expect(dialog).toContainText("impact is unknown");
  await expect(dialog).toContainText("Schemer author access");
  await capture("access");
  await cancel.click();
  await expect(save).toBeFocused();
  assert.equal(writes.length, 0);
  api.capabilities.push("schemer:access");
  await save.click();
  await confirm.click();
  await expect($("#draft-status")).toContainText("Saved · revision 4");
  assert.equal(writes.length, 1);
  assert(!api.calls.some(key => key.endsWith("/impact")));
});

test("a model revision conflict stops the write with the draft still on screen", async t => {
  const { api, save, $, title, writes } = await editedModel(t, desktop);
  api.impact = () => ({ status: 409, json: { error: { code: "model_revision_conflict", message: "A newer revision exists." } } });
  await save.click();
  await expect($("#error")).toContainText("A newer revision exists");
  await expect($("#draft-status")).toContainText("Save conflict");
  await expect(title).not.toBeChecked();
  await expect(save).toBeDisabled();
  assert.equal(writes.length, 0);
});

test("a long phone review scrolls by keyboard and rechecking discards all old and mismatched evidence", async t => {
  const { api, save, dialog, cancel, capture, writes, $ } = await editedModel(t, phone);
  const empty = api.impact;
  const reports = Array.from({ length: 4 }, (_, i) => ({ ...dashboard, id: String(i), name: `Report ${i}` }));
  reports[0].tiles = [{ ...dashboard.tiles[0], title: "VeryLongTile".repeat(10) }];
  api.impact = body => ({ json: { ...empty(body).json, dashboards: reports, previewCoverage: "partial", previews: [preview] } });
  await save.click();
  await expect(cancel).toBeFocused();
  await capture("long");
  await $(".impact-details").press("End");
  await expect(dialog.getByText("Saved preview · Note totals")).toBeInViewport();
  await expect(cancel).toBeInViewport({ ratio: 1 });
  api.impact = body => ({ json: { ...empty(body).json, modelId: "other", dashboards: [dashboard] } });
  await dialog.getByRole("button", { name: "Check again" }).click();
  await expect(dialog).toContainText("did not match");
  await expect(dialog.getByRole("link")).toHaveCount(0);
  await expect(dialog).not.toContainText(preview.name);
  api.impact = () => ({ status: 409, json: { error: { code: "route_conflict" } } });
  await dialog.getByRole("button", { name: "Check again" }).click();
  await expect(dialog).toContainText("request expired");
  await expect($("#draft-status")).not.toContainText("Save conflict");
  await cancel.click();
  await expect(save).toBeFocused();
  assert.equal(writes.length, 0);
});
