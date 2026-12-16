import assert from "node:assert/strict";
import test from "node:test";
import { readFileSync } from "node:fs";
import { snapshotApi } from "../../src/schemii/schemii/web/assets/api.js";
import { canReadSnapshot, createSnapshotSession, snapshotStatus } from "../../src/schemii/schemii/web/assets/snapshot-workspaces.js";

const generation = "9223372036854775807";
const profile = { id: "sqlite_one", name: "Library", revision: 7, generation };
const summary = {
  id: "saved_one", name: "Library", revision: 4, connectionId: profile.id, connectionRevision: 7,
  generation, access: "granted", fingerprint: "saved",
};
const revoked = { id: "saved_two", revision: 5, access: "revoked" };
const index = { enabled: true, profiles: [profile], workspaces: [summary, revoked] };
const view = {
  workspace: summary, tables: [],
  catalog: { version: 1, namespace: "main", fingerprint: "saved", warnings: [], objects: [
    { kind: "table", name: "private", sql: "CREATE TABLE private (id)" },
  ] },
};

function sessionWith(overrides = {}) {
  const api = { list: async () => index, open: async () => view, ...overrides };
  return createSnapshotSession(api, () => {});
}

async function opened(overrides) {
  const session = sessionWith(overrides);
  await session.refresh();
  await session.open(session.state.workspaces[0]);
  assert.equal(session.state.view, view);
  return session;
}

function rejected(status) {
  return async () => { throw Object.assign(new Error("restricted diagnostic"), { status }); };
}

test("saved layouts and inspection use only the six snapshot endpoints and exact JSON generation strings", async () => {
  const calls = [];
  const options = { fetcher: async (path, request) => {
    calls.push([path, request.method, request.body && JSON.parse(request.body)]);
    return new Response(null, { status: 204 });
  } };
  const inspection = { connectionId: profile.id, expectedConnectionRevision: 7, generation };
  const layout = { expectedRevision: 4, tables: [{ name: "one.two", x: 1, y: 2 }] };
  await snapshotApi.list(options);
  await snapshotApi.inspect(inspection, options);
  await snapshotApi.open("saved/1", options);
  await snapshotApi.compare("saved/1", options);
  await snapshotApi.saveLayout("saved/1", layout, options);
  await snapshotApi.remove("saved/1", 4, options);
  const root = "/api/v1/schemii/snapshot-workspaces";
  assert.deepEqual(calls, [
    [root, "GET", undefined], [root, "POST", inspection],
    [root + "/saved%2F1", "GET", undefined], [root + "/saved%2F1/comparison", "GET", undefined],
    [root + "/saved%2F1/layout", "PUT", layout], [root + "/saved%2F1?expectedRevision=4", "DELETE", undefined],
  ]);
});

test("only granted profiles from the current enabled inventory can be inspected", async () => {
  const calls = [];
  const session = sessionWith({ inspect: async body => { calls.push(body); return view; } });
  await session.refresh();
  await session.open({ ...profile });
  await session.open(revoked);
  assert.equal(session.state.view, null);
  await session.open(session.state.profiles[0]);
  assert.deepEqual(calls, [{ connectionId: "sqlite_one", expectedConnectionRevision: 7, generation }]);
  assert.equal(session.state.view, view);
  assert.match(snapshotStatus(session.state), /not checked/);
});

test("unsafe revisions and rounded generation numbers never reach an operation", async () => {
  const unsafe = Number.MAX_SAFE_INTEGER + 1;
  const session = sessionWith({ list: async () => ({ enabled: true,
    profiles: [{ ...profile, revision: unsafe }, { ...profile, generation: unsafe }],
    workspaces: [{ ...summary, connectionRevision: unsafe }, { ...revoked, revision: unsafe }],
  }) });
  await session.refresh();
  assert.deepEqual(session.state.profiles, []);
  assert.deepEqual(session.state.workspaces, []);
});

test("disabled engine hides live choices but allows a freshly granted saved view and layout", async () => {
  let live = 0;
  const saved = [];
  const session = await opened({
    list: async () => ({ ...index, enabled: false }),
    compare: () => live++, inspect: () => live++,
    saveLayout: async (id, body) => {
      saved.push([id, body]);
      return { ...view, workspace: { ...summary, revision: 5 }, tables: body.tables };
    },
  });
  assert.match(snapshotStatus(session.state), /unavailable/);
  assert.equal(canReadSnapshot(session.state), false);
  await session.compare();
  await session.open(profile);
  assert.equal(live, 0);
  assert.deepEqual(session.state.profiles, []);
  session.move();
  const name = ' dots."你好".' + "x".repeat(512);
  await session.save([{ name, x: -1000000, y: 1000000, sql: "discard" }]);
  assert.deepEqual(saved, [[summary.id, { expectedRevision: 4, tables: [{ name, x: -1000000, y: 1000000 }] }]]);
  assert.equal(session.state.dirty, false);
  assert.equal(session.state.view.workspace.revision, 5);
  assert.equal(session.state.view.catalog, view.catalog);
});

test("revoked summaries disclose only deletion identity and cannot open", async () => {
  const calls = [];
  const session = sessionWith({
    list: async () => ({ ...index, enabled: false, workspaces: [{ ...summary, ...revoked }] }),
    open: () => calls.push("open"),
    remove: async (id, revision) => calls.push([id, revision]),
  });
  await session.refresh();
  assert.deepEqual(session.state.workspaces, [revoked]);
  assert.deepEqual(session.state.profiles, []);
  const item = session.state.workspaces[0];
  await session.open(item);
  await session.remove(item);
  assert.deepEqual(calls, [[revoked.id, revoked.revision]]);
});

test("permission loss during a check, a layout write or a return to the tab purges all protected state", async () => {
  for (const status of [401, 403, 404, 410]) {
    for (const operation of ["compare", "save"]) {
      const session = await opened({ compare: rejected(status), saveLayout: rejected(status) });
      session.move();
      await session[operation]([]);
      assert.equal(session.state.view, null);
      assert.equal(session.state.dirty, false);
      assert.doesNotMatch(JSON.stringify(session.state), /private|Library|restricted diagnostic/);
    }
  }
  let visible = true;
  const session = await opened({ list: async () => visible ? index : { ...index, workspaces: [{ ...summary, access: "revoked" }] } });
  visible = false;
  await session.verify();
  assert.equal(session.state.view, null);
  assert.deepEqual(session.state.profiles, []);
});

test("a delayed catalog cannot reappear after close or replace a more recent grant decision", async () => {
  let finish, signal;
  const session = sessionWith({ open: (_, options) => {
    signal = options.signal;
    return new Promise(resolve => { finish = resolve; });
  } });
  await session.refresh();
  const open = session.open(summary);
  session.close();
  assert.equal(signal.aborted, true);
  finish(view);
  await open;
  assert.equal(session.state.view, null);
  assert.deepEqual(session.state.workspaces, []);

  let stale;
  let reads = 0;
  const latest = sessionWith({ list: () => ++reads === 1 ? new Promise(resolve => { stale = resolve; }) : rejected(403)() });
  const pending = latest.refresh();
  await latest.refresh();
  stale(index);
  await pending;
  assert.deepEqual(latest.state.profiles, []);
});

test("saved identity and catalog binding are checked without silently accepting a substitute", async () => {
  for (const patch of [{ id: "other" }, { access: "revoked" }, { connectionId: "other" },
    { connectionRevision: 9 }, { generation: "1" }, { fingerprint: "other" }]) {
    const session = sessionWith({ open: async () => ({ ...view, workspace: { ...summary, ...patch } }) });
    await session.refresh();
    await session.open(summary);
    assert.equal(session.state.view, null);
  }
  const mismatch = await opened({ compare: async () => ({ savedFingerprint: "other", state: "current" }) });
  await mismatch.compare();
  assert.equal(mismatch.state.view, null);
});

test("session replacement cancels pending inventory, open, inspection and comparison even when reload is vetoed", async () => {
  for (const operation of ["list", "open", "inspect", "compare"]) {
    let resolveRequest, signal, reads = 0;
    const late = { list: index, open: view, inspect: view, compare: { savedFingerprint: "saved", state: "current" } };
    const session = sessionWith({
      list: async () => { reads++; return index; },
      [operation]: (...args) => {
        if (operation === "list") reads++;
        if (resolveRequest) return late[operation];
        signal = args.at(-1).signal;
        return new Promise(resolve => { resolveRequest = resolve; });
      },
    });
    if (operation !== "list") await session.refresh();
    if (operation === "compare") await session.open(summary);
    const pending = operation === "list" ? session.refresh()
      : operation === "compare" ? session.compare() : session.open(operation === "inspect" ? profile : summary);
    session.verify();
    session.end();
    assert.equal(signal.aborted, true);
    assert.equal(session.state.busy, null);
    assert.equal(session.state.view, null);
    resolveRequest(late[operation]);
    await pending;
    session.invalidateRead("changed");
    await session.invalidateRead("verify");
    assert.equal(session.state.view, null);
    assert.equal(session.state.comparison, null);
    assert.deepEqual(session.state.profiles, []);
    assert.deepEqual(session.state.workspaces, []);
    session.close();
    await session.refresh();
    await session.verify();
    assert.equal(reads, 1);
  }
});

test("comparison labels preserve the saved diagram in all four states", async () => {
  for (const [state, label] of [["current", /matches/], ["changed", /changed/], ["retired", /retired/], ["unavailable", /unavailable/]]) {
    const session = await opened({ compare: async () => ({ savedFingerprint: "saved", state }) });
    await session.compare();
    assert.match(snapshotStatus(session.state), label);
    assert.equal(session.state.view, view);
  }
});

test("conflicts and uncertain writes keep unsaved positions and block blind retries", async () => {
  for (const status of [0, 409, 503]) {
    let attempts = 0;
    const session = await opened({ saveLayout: () => { attempts++; return rejected(status)(); } });
    session.move();
    await session.save([]);
    await session.save([]);
    assert.equal(attempts, 1);
    assert.equal(session.state.dirty, true);
    assert.equal(session.state.view, view);
    assert.match(snapshotStatus(session.state), /Reopen/);
  }
});

test("snapshot data controls and the personal design stay isolated from PostgreSQL and live schema actions", () => {
  const html = readFileSync("src/schemii/schemii/web/index.html", "utf8");
  const dialog = html.match(/<dialog [^>]*id="snapshot-dialog"[\s\S]*?<\/dialog>/)[0];
  assert.match(dialog, /SQLite · Read only/);
  assert.match(dialog, /aria-labelledby="snapshot-title snapshot-generation"/);
  assert.match(dialog, /<small>SQLite · Read only<span id="snapshot-generation"><\/span><\/small>/);
  assert.match(dialog, /snapshot-fit/);
  assert.match(dialog, /snapshot-explore/);
  assert.match(dialog, /id="snapshot-query"[^>]+aria-controls="snapshot-data" hidden/);
  assert.match(dialog, /id="snapshot-data" aria-labelledby="snapshot-data-title" hidden/);
  assert.match(dialog, /id="snapshot-sql"[^>]+autocomplete="off"[^>]+aria-label="SQLite query"/);
  assert.match(dialog, /id="snapshot-run"[^>]+aria-keyshortcuts="Control\+Enter Meta\+Enter" disabled/);
  assert.match(dialog, /id="snapshot-read-status" role="status"/);
  assert.match(dialog, /id="snapshot-open-design"[^>]+aria-controls="snapshot-design" hidden/);
  assert.match(dialog, /id="snapshot-design" aria-labelledby="snapshot-design-title" hidden/);
  assert.match(dialog, /<label [^>]+for="snapshot-design-editor"/);
  assert.match(dialog, /id="snapshot-design-editor"[^>]+autocomplete="off"[^>]+aria-describedby="snapshot-design-help snapshot-design-status" readonly/);
  assert.match(dialog, /id="snapshot-design-save"[^>]+aria-keyshortcuts="Control\+S Meta\+S" disabled/);
  assert.match(dialog, /id="snapshot-design-status" role="status"/);
  assert.match(html, /href="assets\/snapshot-design\.css"/);
  for (const [, ids] of dialog.matchAll(/(?:aria-(?:controls|labelledby|describedby)|for)="([^"]+)"/g)) {
    for (const id of ids.split(" ")) assert.equal(html.split(`id="${id}"`).length, 2, id);
  }
  assert.match(dialog, /id="snapshot-grid" role="region"[^>]+tabindex="0"/);
  for (const id of ["previous", "next"]) assert.match(dialog, new RegExp(`id="snapshot-${id}"[^>]+aria-label="[^"]+" aria-controls="snapshot-grid"`));
  assert.doesNotMatch(dialog, /data-(?:layer|tool|change|unavailable)|\b(?:assistant|migration|transaction|apply|edit|undo|redo|commit|ddl|postgresql)\b/i);
});

test("live reads require an exact granted profile, independent of saved diagram availability", async () => {
  for (const profiles of [[], [{ ...profile, revision: 8 }], [{ ...profile, id: "another" }],
    [{ ...profile, generation: "9223372036854775806" }]]) {
    const session = await opened({ list: async () => ({ ...index, profiles }) });
    assert.equal(canReadSnapshot(session.state), false);
    assert.equal(session.state.view, view);
  }
  let available = true;
  const session = await opened({ list: async () => ({ ...index, profiles: available ? [profile] : [] }) });
  assert.equal(canReadSnapshot(session.state), true);
  const verify = session.verify();
  assert.equal(canReadSnapshot(session.state), false);
  await verify;
  assert.equal(canReadSnapshot(session.state), true);
  available = false;
  await session.verify();
  assert.equal(canReadSnapshot(session.state), false);
});

test("changed, retired, failed or unavailable comparisons block reads until an explicit successful comparison", async () => {
  for (const reason of ["changed", "retired", "unavailable", "error"]) {
    let state = reason;
    const session = await opened({ compare: () => state === "error" ? rejected(503)()
      : { savedFingerprint: summary.fingerprint, state } });
    await session.compare();
    await session.verify();
    assert.equal(canReadSnapshot(session.state), false);
    state = "current";
    await session.compare();
    assert.equal(canReadSnapshot(session.state), true);
  }
});

test("returning while saving rechecks access after the single write, even when the old response succeeds", async () => {
  let finish, reads = 0, writes = 0;
  const session = await opened({
    list: async () => ++reads === 1 ? index : { ...index, workspaces: [] },
    saveLayout: () => {
      writes++;
      return new Promise(resolve => { finish = resolve; });
    },
  });
  session.move();
  const save = session.save([]);
  await session.verify();
  assert.equal(session.state.blocked, true);
  finish({ ...view, workspace: { ...summary, revision: 5 } });
  await save;
  assert.equal(reads, 2);
  assert.equal(writes, 1);
  assert.equal(session.state.view, null);
});

test("a failed access check blocks further work while retaining the draft until verified or revoked", async () => {
  let reads = 0;
  const session = await opened({ list: async () => ++reads === 2 ? rejected(503)() : index });
  session.move();
  await session.verify();
  assert.equal(session.state.blocked, true);
  assert.equal(session.state.dirty, true);
  assert.match(snapshotStatus(session.state), /Reload/);
  await session.verify();
  assert.equal(session.state.blocked, false);
  assert.equal(session.state.dirty, true);
  assert.equal(session.state.view, view);
});

test("layout size and position count use the wire bounds before saving", async () => {
  let calls = 0;
  const session = await opened({ saveLayout: () => calls++ });
  session.move();
  await session.save(Array.from({ length: 10001 }, (_, i) => ({ name: String(i), x: 0, y: 0 })));
  await session.save([{ name: "界".repeat(1400000), x: 5, y: 8 }]);
  assert.equal(calls, 0);
  assert.equal(session.state.dirty, true);
  assert.match(snapshotStatus(session.state), /4 MiB/);
});
