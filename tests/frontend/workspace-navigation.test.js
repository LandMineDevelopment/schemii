import assert from "node:assert/strict";
import test from "node:test";

import {
  extractLinkedSqlDraft,
  readWorkspaceNavigation,
  createWorkspaceNavigationHistory,
  createWorkspaceNavigationController,
  readWorkspacePreferences,
  updateWorkspacePreferences,
  workspaceNavigationHref,
} from "../../src/schemii/schemii/web/assets/workspace-navigation.js";

const WORKSPACE = `ws_${"a".repeat(32)}`;

class MemoryStorage {
  constructor() { this.values = new Map(); }
  getItem(key) { return this.values.get(key) ?? null; }
  setItem(key, value) { this.values.set(key, value); }
}

test("workspace navigation round-trips the active table and preserves unrelated parameters", () => {
  const href = workspaceNavigationHref("https://example.test/?campaign=preview#top", {
    workspaceId: WORKSPACE,
    layer: "tables",
    table: "order items",
  });

  assert.equal(href, `/?campaign=preview&workspace=${WORKSPACE}&table=order+items#top`);
  assert.deepEqual(readWorkspaceNavigation(`https://example.test${href}`), {
    workspaceId: WORKSPACE,
    layer: "tables",
    tableId: null,
    table: "order items",
    viewId: null,
    view: null,
    viewKind: null,
  });
});

test("workspace navigation represents view kind and removes stale object parameters", () => {
  const href = workspaceNavigationHref(
    `https://example.test/?workspace=${WORKSPACE}&table=orders`,
    {
      workspaceId: WORKSPACE,
      layer: "views",
      view: "monthly_sales",
      viewKind: "materialized_view",
    },
  );

  assert.equal(
    href,
    `/?workspace=${WORKSPACE}&layer=views&view=monthly_sales&viewKind=materialized_view`,
  );
  assert.deepEqual(readWorkspaceNavigation(`https://example.test${href}`), {
    workspaceId: WORKSPACE,
    layer: "views",
    tableId: null,
    table: null,
    viewId: null,
    view: "monthly_sales",
    viewKind: "materialized_view",
  });
});

test("a SQL deep link extracts one bounded browser-local draft and cleans the fragment", () => {
  const sql = "SELECT 1;\nSELECT 'two';";
  const fragment = new URLSearchParams({ sql, panel: "editor" }).toString();

  assert.deepEqual(
    extractLinkedSqlDraft(`https://example.test/?workspace=${WORKSPACE}&layer=sql#${fragment}`),
    {
      workspaceId: WORKSPACE,
      sql,
      href: `/?workspace=${WORKSPACE}&layer=sql#panel=editor`,
    },
  );
  assert.deepEqual(
    extractLinkedSqlDraft(`https://example.test/?workspace=${WORKSPACE}&layer=views#${fragment}`),
    { sql: null, href: null },
  );
});

test("SQL links clean all SQL parameters even when the first value is empty or oversized", () => {
  const path = `/project?from=home&workspace=${WORKSPACE}&layer=sql`;
  for (const sql of ["  ", "x".repeat(65537), "x".repeat(65536)]) {
    const fragment = new URLSearchParams({ sql, panel: "side bar" });
    fragment.append("sql", "SELECT 'ignored'");
    assert.deepEqual(extractLinkedSqlDraft(`${path}#${fragment}`), {
      workspaceId: WORKSPACE, sql: sql.length === 65536 ? sql : null, href: `${path}#panel=side+bar`,
    });
  }
  assert.equal(extractLinkedSqlDraft(`${path}#sql=SELECT+1`).href, path);
});

test("a fragment ignored on arrival cannot become a SQL link for another destination", () => {
  for (const path of ["/", "/?workspace=invalid&layer=sql", `/?workspace=${WORKSPACE}&layer=views`]) {
    const start = `${path}#sql=SELECT+1&panel=editor`;
    assert.deepEqual(extractLinkedSqlDraft(start), { sql: null, href: null });
    const href = workspaceNavigationHref(start, { workspaceId: WORKSPACE, layer: "sql" });
    assert.equal(href, `/?workspace=${WORKSPACE}&layer=sql#panel=editor`);
    assert.equal(extractLinkedSqlDraft(href).sql, null);
  }
});

test("invalid or absent workspace navigation safely returns the landing state", () => {
  assert.deepEqual(readWorkspaceNavigation("https://example.test/?workspace=not-a-workspace&layer=sql&table=orders"), {
    workspaceId: null,
    layer: "sql",
    tableId: null,
    table: null,
    viewId: null,
    view: null,
    viewKind: null,
  });
  assert.equal(
    workspaceNavigationHref(`https://example.test/?workspace=${WORKSPACE}&layer=views&view=orders`, {}),
    "/",
  );
});

test("detached navigation keeps stable IDs and names for rename-safe restoration", () => {
  const href = workspaceNavigationHref("https://example.test/", {
    workspaceId: WORKSPACE,
    layer: "views",
    viewId: "view-1",
    view: "renamed_sales",
    viewKind: "view",
  });

  assert.equal(
    href,
    `/?workspace=${WORKSPACE}&layer=views&viewId=view-1&view=renamed_sales&viewKind=view`,
  );
  assert.deepEqual(readWorkspaceNavigation(`https://example.test${href}`), {
    workspaceId: WORKSPACE,
    layer: "views",
    tableId: null,
    table: null,
    viewId: "view-1",
    view: "renamed_sales",
    viewKind: "view",
  });
});

test("workspace preferences retain only bounded camera and dock state", () => {
  const storage = new MemoryStorage();

  assert.equal(updateWorkspacePreferences(storage, WORKSPACE, {
    camera: { x: 125.5, y: -90, zoom: 1.25 },
  }), true);
  assert.equal(updateWorkspacePreferences(storage, WORKSPACE, { inspector: "minimized" }), true);
  assert.deepEqual(readWorkspacePreferences(storage, WORKSPACE), {
    camera: { x: 125.5, y: -90, zoom: 1.25 },
    inspector: "minimized",
  });

  updateWorkspacePreferences(storage, WORKSPACE, {
    camera: { x: Number.POSITIVE_INFINITY, y: 0, zoom: 4 },
    inspector: "floating",
  });
  assert.deepEqual(readWorkspacePreferences(storage, WORKSPACE), {
    camera: { x: 125.5, y: -90, zoom: 1.25 },
    inspector: "minimized",
  });
});

test("corrupt or unavailable browser storage never blocks startup", () => {
  assert.deepEqual(readWorkspacePreferences({ getItem() { throw new Error("blocked"); } }, WORKSPACE), {});
  assert.equal(updateWorkspacePreferences({
    getItem: () => null,
    setItem() { throw new Error("full"); },
  }, WORKSPACE, { inspector: "expanded" }), false);
});


test("cancelled workspace Back returns to its original entry without another guard or rewriting history", () => {
  const entries = [{ href: "/?workspace=first", state: { unrelated: "kept" } }];
  let position = 0;
  const movements = [];
  const history = {
    get state() { return entries[position].state; },
    replaceState(state, _, href) { entries[position] = { state, href: href ?? entries[position].href }; },
    pushState(state, _, href) { entries.splice(++position, entries.length, { state, href }); },
    go(distance) { movements.push(distance); position += distance; },
  };
  const navigation = createWorkspaceNavigationHistory(history);
  navigation.write("push", "/?workspace=second");
  position--;
  const traversal = navigation.beginTraversal(history.state);
  navigation.cancelTraversal(traversal, "/?workspace=second");
  assert.deepEqual(movements, [1]);
  assert.equal(entries[0].href, "/?workspace=first");
  assert.equal(entries[0].state.unrelated, "kept");
  assert.equal(navigation.beginTraversal(history.state), null, "compensating popstate must not ask again");
  position--;
  const secondAttempt = navigation.beginTraversal(history.state);
  assert.equal(secondAttempt.targetIndex, 0);
  assert.equal(secondAttempt.originIndex, 1);
});

test("workspace history cancellation safely repairs unknown entries and ignores superseded traversals", () => {
  const writes = [];
  const history = { state: null, replaceState: (...args) => writes.push(args), go() { assert.fail("unknown entry must not guess a history distance"); } };
  const navigation = createWorkspaceNavigationHistory(history);
  const old = navigation.beginTraversal({ schemiiNavigationIndex: 2 });
  const latest = navigation.beginTraversal(null);
  navigation.cancelTraversal(old, "/stale");
  assert.equal(writes.length, 1);
  navigation.cancelTraversal(latest, "/current");
  assert.equal(writes.at(-1)[2], "/current");
});


for (const direction of ["Back", "Forward"]) {
  test(`rapid ${direction} while a discard decision is pending keeps the committed workspace origin`, () => {
    const entries = [{ href: "/A", state: null }];
    let position = 0;
    const history = {
      get state() { return entries[position].state; },
      replaceState(state, _, href) { entries[position] = { state, href: href ?? entries[position].href }; },
      pushState(state, _, href) { entries.splice(++position, entries.length, { state, href }); },
      go(distance) { position += distance; },
    };
    const navigation = createWorkspaceNavigationHistory(history);
    navigation.write("push", "/B");
    navigation.write("push", "/C");
    position--;
    const original = navigation.beginTraversal(history.state);
    position += direction === "Back" ? -1 : 1;
    const newer = navigation.beginTraversal(history.state);
    navigation.cancelTraversal(newer, "/C");
    if (direction === "Back") assert.equal(navigation.beginTraversal(history.state), null);
    navigation.cancelTraversal(original, "/C");
    assert.equal(entries[position].href, "/C");
    assert.deepEqual(entries.map(entry => entry.href), ["/A", "/B", "/C"]);
    position--;
    const next = navigation.beginTraversal(history.state);
    assert.equal(next.originIndex, 2);
    assert.equal(next.targetIndex, 1);
    navigation.commitTraversal(next);
    position--;
    const acceptedOrigin = navigation.beginTraversal(history.state);
    assert.equal(acceptedOrigin.originIndex, 1);
  });
}


test("manual workspace opening supersedes a pending URL restore before its next history push", () => {
  const navigation = createWorkspaceNavigationController();
  const initial = navigation.begin({ restore: true });
  assert.equal(navigation.restoring, true);
  const manual = navigation.begin();
  assert.equal(initial.isCurrent(), false);
  assert.equal(initial.signal.aborted, true);
  assert.equal(manual.isCurrent(), true);
  assert.equal(navigation.restoring, false, "manual history must not inherit the pending restore's suppression");
  initial.finish();
  assert.equal(manual.isCurrent(), true);
  assert.equal(navigation.restoring, false);
  manual.finish();
});

test("a superseded restoration cannot finish or suppress a newer restoration owner", () => {
  const navigation = createWorkspaceNavigationController();
  const initial = navigation.begin({ restore: true });
  const manual = navigation.begin();
  const back = navigation.begin({ restore: true });
  initial.finish();
  manual.finish();
  assert.equal(back.isCurrent(), true);
  assert.equal(navigation.restoring, true);
  back.finish();
  assert.equal(navigation.restoring, false);
});


test("late startup API completion cannot reclaim an in-flight manual workspace owner", async () => {
  const navigation = createWorkspaceNavigationController();
  const startup = navigation.begin({ restore: true });
  let releaseRuntime;
  const runtime = new Promise(resolve => { releaseRuntime = resolve; });
  const startupFinished = runtime.then(() => startup.finish());
  const manual = navigation.begin();
  assert.equal(navigation.restoring, false);
  releaseRuntime();
  await startupFinished;
  assert.equal(startup.isCurrent(), false);
  assert.equal(manual.isCurrent(), true);
  assert.equal(manual.signal.aborted, false);
  assert.equal(navigation.restoring, false);
  manual.finish();
});
