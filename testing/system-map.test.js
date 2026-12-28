// Exercise the packaged map with an offline snapshot. No application or account needed.
import assert from "node:assert/strict";
import { basename } from "node:path";
import { test } from "node:test";
import { fileURLToPath } from "node:url";
import { chromium, expect } from "@playwright/test";

import { buildSystemMapModel } from "../src/schemii/schemii/web/assets/system-graph.js";
import { entriesForLens } from "../src/schemii/schemii/web/assets/system-entries.js";
import { buildSelectedJourneyOverview } from "../src/schemii/schemii/web/assets/journey-overview.js";
import { buildJourneyStageSteps } from "../src/schemii/schemii/web/assets/journey-steps.js";
import { filterSteps } from "../src/schemii/schemii/web/assets/journey-flow.js";

const statusPath = "/api/v1/auth/status";
const dashboardPath = "/api/v1/schemer/dashboards/{dashboard_id}/context";
const source = [
  "            raise MetadataStorageUnavailableError(",
  '                "The metadata service is temporarily unavailable."',
  "            )",
  "            raise MetadataCapacityError()",
].join("\n");
const handler = {
  id: "status", name: "status", qualname: "status", kind: "handler",
  location: { path: "auth/routes.py", sourceStartLine: 170 },
};

function fixture() {
  const routes = [statusPath, dashboardPath].map(path => ({
    id: `get:${path}`, path, method: "get", endpointObjectId: handler.id, rootObjectIds: [handler.id],
  }));
  const paths = Object.fromEntries(routes.map(({ path }) => [path, {
    get: { summary: path === statusPath ? "Status" : "Dashboard context", responses: { 200: {} } },
  }]));
  // Distinct paths can have the same error class. Keep all nine navigable.
  const calls = Array.from({ length: 9 }, (_, index) => ({
    sequence: index + 1, objectId: index === 8 ? "capacity" : "storage",
    line: index === 8 ? 173 : 170, endLine: index === 8 ? 173 : 172,
    contexts: [{ kind: "raise", label: `branch ${index}` }], outcome: true,
  }));
  const root = { key: "root:0:status", objectId: handler.id, stage: "api" };
  const journey = {
    nodes: [root, ...calls.map(({ sequence, objectId }) => ({
      key: `${root.key}>0.00${sequence}:${objectId}`, parentKey: root.key, objectId, stage: "response",
    }))],
  };
  const documents = {
    openapi: { paths },
    system: {
      schemaVersion: 1, routes, callables: [{ objectId: handler.id, calls }],
      objects: [handler,
        { id: "storage", name: "MetadataStorageUnavailableError", kind: "outcome" },
        { id: "capacity", name: "MetadataCapacityError", kind: "outcome" }],
    },
    routes: { schemaVersion: 1, objects: [], routes: [] },
    database: {
      schemaVersion: 1,
      objects: [{ id: "contract", name: "test_connection" }, {
        id: "test", name: "test_connection", qualname: "PostgresAdapter.test_connection",
        module: "schemii.common.postgres.adapter",
      }],
      operations: [{
        id: "test_connection", implementationObjectId: "test", contractObjectId: "contract",
        returnAnnotation: "ConnectionTest",
      }],
    },
  };
  const index = { schemaVersion: 1, generation: "application-startup", snapshotId: "a".repeat(64), documents };
  return { index, journey };
}

test("an internal match keeps its ancestors and skips the absent database stage", () => {
  const { index: { documents }, journey } = fixture();
  const { system, routes, database, openapi } = documents;
  const [root] = journey.nodes;
  const parent = { key: `${root.key}>0.010:validate`, objectId: "validate", parentKey: root.key, stage: "internals" };
  const child = { key: `${parent.key}>0.010.001:lookup`, objectId: "lookup", parentKey: parent.key, stage: "internals" };
  journey.nodes.push(parent, child);
  system.routes[0].journey = journey;
  system.objects.push({ id: "validate", name: "validate" }, { id: "lookup", name: "lookup" });
  system.callables[0].calls.push({ sequence: 10, objectId: "validate" });
  system.callables.push({ objectId: "validate", calls: [{ sequence: 1, objectId: "lookup" }], truncated: { calls: true } });

  const model = buildSystemMapModel(system, routes, database, openapi);
  const [entry] = entriesForLens(model, "e2e");
  const overview = buildSelectedJourneyOverview(model, entry, "e2e");
  assert.equal(overview.flow.truncated, true);
  assert.deepEqual(buildJourneyStageSteps(model, entry, overview, "database"), []);
  const steps = buildJourneyStageSteps(model, entry, overview, "internals");
  const { visible, matches } = filterSteps(steps, "lookup");
  assert.deepEqual(visible.map(step => step.key), [parent.key, child.key]);
  assert.deepEqual([...matches], [steps[1]]);
  assert.equal(visible.at(-1).nextStage, "response");
});

test("browse the map, inspect a single snapshot and recover from unavailable or stale reads", async t => {
  const browser = await chromium.launch();
  t.after(() => browser.close());
  const page = await browser.newPage({ viewport: { width: 1440, height: 900 } });
  const { index, journey } = fixture();
  const seen = [];
  const errors = [];
  page.on("pageerror", error => errors.push(error.message));
  let unavailable = true;
  let stale = true;
  let failSource = true;
  const asset = file => fileURLToPath(new URL(`../src/schemii/${file}`, import.meta.url));
  await page.route("**/*", async route => {
    const request = route.request();
    const { pathname, searchParams } = new URL(request.url());
    if (pathname === "/system-map") return route.fulfill({ path: asset("schemii/web/system-map.html") });
    if (pathname.startsWith("/assets/")) {
      const product = pathname.startsWith("/assets/common/") ? "common" : "schemii";
      return route.fulfill({ path: asset(`${product}/web/assets/${basename(pathname)}`) });
    }
    if (pathname === "/api/v1/activity") return route.fulfill({ status: 204 });
    if (pathname === "/api/v1/auth/me") return route.fulfill({ json: { user: { username: "QA" } } });
    seen.push(pathname);
    if (pathname === "/_developer/map") {
      if (unavailable) return route.fulfill({ status: 503 });
      if (request.headers()["if-none-match"] === `W/"${index.snapshotId}"`) return route.fulfill({ status: 304 });
      return route.fulfill({ json: index });
    }
    if (pathname.startsWith("/_developer/map/")) {
      assert.equal(searchParams.get("revision"), index.snapshotId);
      if (pathname.endsWith("/journey")) {
        if (stale && searchParams.get("item").includes("dashboards")) return route.fulfill({ status: 409 });
        return route.fulfill({ json: journey });
      }
      if (failSource) return route.fulfill({ status: 503 });
      return route.fulfill({ json: { text: source, available: true } });
    }
    return route.fulfill({ status: 404 });
  });

  const find = selector => page.locator(selector);
  const picker = find("#entry-picker-trigger");
  const search = find("#rail-entry-search");
  const state = find("#system-state");
  await page.goto("https://map.invalid/system-map");
  await expect(state).toContainText("System map unavailable");
  await expect(search).toBeDisabled();
  unavailable = false;
  await state.getByText("Try again").click();
  await expect(find("#flow-title")).toContainText("Status");
  await expect(picker).toHaveAccessibleName(/Find entry.*Status/);
  await expect(picker.locator("span")).toBeVisible();
  assert.deepEqual(seen, ["/_developer/map", "/_developer/map", "/_developer/map/journey"]);
  await search.fill("absent route");
  await expect(find("#selection-note")).toBeVisible();
  await search.fill(dashboardPath);
  await expect(find("#entry-count")).toHaveText("1 of 2");
  await find(".entry-button").click();
  await expect(state).toContainText("newer snapshot");
  stale = false;
  index.snapshotId = "b".repeat(64);
  await state.getByText("Refresh system map").click();
  await expect(find("#flow-description")).toHaveText(dashboardPath);
  await expect(find("#selection-note")).toBeHidden();
  await find('[data-lens="database"]').click();
  await expect(picker).toHaveAccessibleName(/Find entry.*Test connection/);
  await expect(find("#step-count")).toHaveText("1");
  await expect(find("#step-label")).toHaveText("Node");
  await expect(find("#link-label")).toHaveText("Links");
  await expect(find("#inventory-note")).toContainText("PostgreSQL only");
  await expect(find(".data-return-type")).toHaveText("ConnectionTest");
  await expect(find(".data-flow-transformation")).toContainText("∅ → ConnectionTest");
  await find('[data-lens="e2e"]').click();
  await find('[data-journey-stage="response"]').click();
  await expect(find(".step-button")).toHaveCount(10);
  const facts = await find("#entry-facts").innerText();
  assert.equal(facts.match(/Metadata Storage Unavailable Error/g)?.length, 1);
  assert.match(facts, /Metadata Storage Unavailable Error × 8, Metadata Capacity Error × 1/);

  await page.setViewportSize({ width: 390, height: 844 });
  await find("#refresh-system").click();
  await expect(find("#inspection-status")).toContainText(/unchanged · checked/);
  await expect(find("#inspection-status")).toBeVisible();
  await find(".step-button").nth(1).click();
  const transformation = find(".data-flow-transformation");
  await expect(transformation).toContainText("Could not load source");
  failSource = false;
  await transformation.getByText("Try again").click();
  await expect(transformation.locator(".source-line")).toHaveCount(3);
  await expect(transformation.locator(".code-toolbar")).toHaveText("auth/routes.py:170–172");
  const lines = await transformation.locator(".source-line").allTextContents();
  assert.deepEqual(lines, source.split("\n").slice(0, 3).map(line => line.slice(12)));
  await transformation.scrollIntoViewIfNeeded();
  await expect(find("#inspector-entry")).toBeInViewport();
  await expect(find("#inspector-entry")).toHaveText(`GET ${statusPath}`);
  await page.setViewportSize({ width: 1440, height: 900 });
  await expect(find("#journey-track > #source-inspector")).toBeVisible();
  await find("#entry-facts").scrollIntoViewIfNeeded();
  await page.setViewportSize({ width: 390, height: 844 });
  await expect(find("#flow-list #source-inspector")).toBeVisible();
  await transformation.scrollIntoViewIfNeeded();
  await expect(find("#inspector-entry")).toBeInViewport();
  await find(".step-button").last().click();
  await expect(transformation.locator(".code-toolbar")).toHaveText("auth/routes.py:173");
  assert.equal(seen.filter(path => path.endsWith("/source")).length, 2);
  await picker.click();
  await find("#dialog-entry-search").fill(dashboardPath);
  await expect(find("#entry-dialog-count")).toHaveText("1 of 2 entries");
  await find("#close-entry-dialog").click();
  for (const name of ["inspection", "system"]) {
    await expect(find(`a[href="/_developer/${name}"]`)).toHaveAttribute("download", `schemii-${name}.json`);
  }
  assert.deepEqual(errors, []);
});
