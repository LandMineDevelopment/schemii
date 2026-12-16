import assert from "node:assert/strict";
import test from "node:test";
import { snapshotReadApi } from "../../src/schemii/schemii/web/assets/api.js";
import { createSnapshotReader, queryProblem } from "../../src/schemii/schemii/web/assets/snapshot-reads.js";

const saved = { id: "saved_one", fingerprint: "same_schema" };
const query = { operation: "query", sql: "SELECT 'x; y' AS name" };
const browse = { operation: "browse", table: ' "odd".名 ' };
const lease = { readId: "read_1", expiresInSeconds: 30 };
const retained = { ...lease, expiresInSeconds: 120 };
const csv = new Blob(['"name"\r\n"\\N"\r\n"\\x00fe"\r\n'], { type: "text/csv" });
const result = (offset = 0) => ({
  columns: ["name"], offset, limit: 50, totalRows: 51, hasMore: offset === 0,
  possiblyIncomplete: true, stableKey: false,
  rows: Array.from({ length: offset ? 1 : 50 }, (_, i) => [{ storageClass: "integer", value: String(i + offset) }]),
});
const settle = () => new Promise(resolve => setImmediate(resolve));

function fixture(t, overrides = {}) {
  const calls = [], downloads = [], invalidations = [];
  let workspace = saved;
  let state;
  const api = {
    reserve: async () => lease,
    run: async (_, readId) => ({ ...retained, readId }),
    page: async (_, __, offset) => result(offset),
    csv: async () => csv,
    retire: async () => {},
    ...overrides,
  };
  for (const [key, fn] of Object.entries(api)) {
    api[key] = (...args) => { calls.push([key, ...args]); return fn(...args); };
  }
  const reader = createSnapshotReader(api, {
    workspace: () => workspace,
    render: next => { state = next; },
    invalidate: reason => invalidations.push(reason),
    download: (...args) => downloads.push(args),
  });
  t.after(() => reader.clear());
  return { reader, calls, downloads, invalidations, get state() { return state; }, change(value) { workspace = value; } };
}

test("the snapshot wire sends one server-bound reservation, explicit operation, bounded page, full CSV and independent DELETE", async t => {
  const calls = [];
  const api = snapshotReadApi;
  t.mock.method(globalThis, "fetch", async (path, options) => {
    calls.push([path, options.method || "GET", options.body && JSON.parse(options.body), options]);
    if (path.endsWith(".csv")) return new Response(csv);
    if (options.method === "DELETE") return new Response(null, { status: 204 });
    return Response.json(lease);
  });
  const controller = new AbortController();
  const id = "saved/1", read = "read?1";
  const root = "/api/v1/schemii/snapshot-workspaces/saved%2F1/reads";
  await api.reserve(id, "browse", saved.fingerprint, controller.signal);
  await api.run(id, read, browse, controller.signal);
  await api.page(id, read, 50, controller.signal);
  assert.deepEqual(await (await api.csv(id, read, controller.signal)).arrayBuffer(), await csv.arrayBuffer());
  controller.abort();
  await api.retire(id, read);
  assert.deepEqual(calls.map(args => args.slice(0, 3)), [
    [root, "POST", { operation: "browse", fingerprint: saved.fingerprint }],
    [root + "/read%3F1/run", "POST", browse],
    [root + "/read%3F1?offset=50&limit=50", "GET", undefined],
    [root + "/read%3F1/export.csv", "GET", undefined],
    [root + "/read%3F1", "DELETE", undefined],
  ]);
  assert.ok(calls.every(call => call[3].cache === "no-store" && call[3].credentials === "same-origin"));
  assert.equal(calls.at(-1)[3].keepalive, true);
  assert.equal(calls.at(-1)[3].signal.aborted, false);
});

test("CSV never downloads a login document, error envelope or oversized response", async t => {
  const responses = [
    new Response("html", { headers: { "Content-Type": "text/html" } }),
    new Response(csv, { status: 206 }),
    Response.json({ error: { message: "private" } }, { status: 410 }),
    new Response(new Uint8Array(4 * 1024 * 1024 + 1), { headers: { "Content-Type": "text/csv" } }),
  ];
  t.mock.method(globalThis, "fetch", async () => responses.shift());
  for (const status of [200, 206, 410, 422]) {
    await assert.rejects(snapshotReadApi.csv(saved.id, lease.readId, new AbortController().signal), { status });
  }
  t.mock.method(globalThis, "fetch", async () => Response.json({ error: { code: "snapshot_cancelled" } }, { status: 409 }));
  await assert.rejects(snapshotReadApi.csv(saved.id, lease.readId, new AbortController().signal), { code: "snapshot_cancelled" });
});

test("query validation counts UTF-8 bytes and respects quoted and commented separators", () => {
  for (const sql of [query.sql, 'select "a;""b" from "x;y";', "select '--;'; -- note", "select 'it''s ;' /* ; */;",
    "  SELECT [;] FROM `;`", "SELECT " + "1".repeat(8185)]) assert.equal(queryProblem(sql), "");
  for (const sql of ["UPDATE t SET a = 1", "EXPLAIN SELECT 1", "BEGIN", "SELECT 1;SELECT 2",
    "select '--'; DROP TABLE t", "select 1\0"]) assert.match(queryProblem(sql), /one SELECT/);
  assert.match(queryProblem("SELECT '" + "界".repeat(3000) + "'"), /8 KiB/);
});

test("one retained read serves both directions and full CSV, with no reruns or out-of-range page requests", async t => {
  const f = fixture(t);
  f.change(null);
  await f.reader.run(browse);
  assert.equal(f.calls.length, 0);
  f.change(saved);
  await f.reader.run(browse);
  assert.deepEqual(f.calls[0].slice(0, -1), ["reserve", saved.id, "browse", saved.fingerprint]);
  assert.deepEqual(f.calls[1].slice(0, -1), ["run", saved.id, lease.readId, browse]);
  await f.reader.turn(-1);
  await f.reader.turn(1);
  await f.reader.turn(1);
  assert.deepEqual(f.state.page, result(50));
  await f.reader.exportCsv();
  assert.deepEqual(f.downloads, [[csv, "snapshot-results.csv"]]);
  await f.reader.turn(-1);
  assert.deepEqual(f.state.page, result(0));
  assert.deepEqual(f.calls.map(call => call[0]), ["reserve", "run", "page", "page", "csv", "page"]);
  assert.ok(f.calls.every(call => call.at(-1) === f.calls[0].at(-1)));
  await f.reader.run(query);
  assert.deepEqual(f.calls[6], ["retire", saved.id, lease.readId]);
  assert.equal(f.calls[0].at(-1).aborted, true);
});

test("cancel aborts every stage and retires even a late reservation without affecting a new read", async t => {
  for (const phase of ["reserve", "run", "page", "csv"]) {
    let finish;
    const f = fixture(t, { [phase]: (_, id) => {
      if (!finish) return new Promise(resolve => { finish = resolve; });
      return phase === "reserve" ? { ...lease, readId: "new" }
        : phase === "run" ? { ...retained, readId: id } : result();
    } });
    if (phase === "csv") await f.reader.run(query);
    const pending = phase === "csv" ? f.reader.exportCsv() : f.reader.run(query);
    await settle();
    const count = f.calls.length;
    await f.reader.run(browse);
    await f.reader.turn(1);
    await f.reader.exportCsv();
    assert.equal(f.calls.length, count, "ignore overlapping actions");
    const signal = f.calls.at(-1).at(-1);
    f.reader.clear();
    assert.equal(signal.aborted, true);
    assert.equal(f.state.page, null);
    f.change({ id: "saved_two", fingerprint: saved.fingerprint });
    await f.reader.run(browse);
    const latest = f.state;
    assert.deepEqual(latest.page, result());
    finish({ reserve: lease, run: retained, page: result(), csv }[phase]);
    await pending;
    assert.equal(f.state, latest);
    assert.deepEqual(f.downloads, []);
    assert.deepEqual(f.calls.filter(call => call[0] === "retire"), [["retire", saved.id, lease.readId]]);
  }
});

test("a late export cannot cross a workspace switch even with an identical schema", async t => {
  let finish;
  const f = fixture(t, { csv: () => new Promise(resolve => { finish = resolve; }) });
  await f.reader.run(query);
  const pending = f.reader.exportCsv();
  f.change({ ...saved, id: "saved_two" });
  finish(csv);
  await pending;
  assert.equal(f.state.page, null);
  assert.deepEqual(f.downloads, []);
  assert.deepEqual(f.calls.at(-1), ["retire", saved.id, lease.readId]);
});

test("expiry is absolute across paging and clears an in-flight export", async t => {
  t.mock.timers.enable({ apis: ["setTimeout", "Date"] });
  let finish;
  const f = fixture(t, { csv: () => new Promise(resolve => { finish = resolve; }) });
  await f.reader.run(query);
  t.mock.timers.tick(119000);
  await f.reader.turn(1);
  assert.equal(f.state.page.offset, 50);
  const pending = f.reader.exportCsv();
  t.mock.timers.tick(1000);
  assert.match(f.state.notice, /expired/);
  assert.equal(f.state.page, null);
  assert.deepEqual(f.calls.at(-1), ["retire", saved.id, lease.readId]);
  finish(csv);
  await pending;
  assert.deepEqual(f.downloads, []);
});

test("3.5s publication delay consumes the result lifetime from run start, without renewing on page or CSV", async t => {
  t.mock.timers.enable({ apis: ["setTimeout", "Date"] });
  const f = fixture(t, {
    reserve: async () => { t.mock.timers.tick(700); return lease; },
    run: async () => { t.mock.timers.tick(3500); return retained; },
  });
  await f.reader.run(query);
  const peer = fixture(t, { reserve: async () => ({ ...lease, readId: "peer" }) });
  await peer.reader.run(browse);
  assert.equal(f.state.expiresAt, 120700);
  t.mock.timers.tick(116499);
  await f.reader.turn(1);
  assert.equal(f.state.page.offset, 50);
  await f.reader.exportCsv();
  assert.equal(f.downloads.length, 1);
  assert.equal(f.state.expiresAt, 120700);
  t.mock.timers.tick(1);
  assert.match(f.state.notice, /expired/);
  assert.equal(f.state.page, null);
  assert.equal(f.state.expiresAt, undefined);
  assert.deepEqual(f.calls.at(-1), ["retire", saved.id, lease.readId]);
  assert.deepEqual(peer.state.page, result());
  assert.equal(peer.calls[0].at(-1).aborted, false);
  await f.reader.run(query);
  assert.deepEqual(f.state.page, result());
});

for (const phase of ["reserve", "run"]) {
  test(`an already elapsed ${phase} receipt retires before the next request`, async t => {
    t.mock.timers.enable({ apis: ["setTimeout", "Date"] });
    const f = fixture(t, { [phase]: async () => {
      t.mock.timers.tick(3500);
      return { ...lease, expiresInSeconds: 3 };
    } });
    await f.reader.run(query);
    assert.deepEqual(f.calls.map(call => call[0]), phase === "reserve" ? ["reserve", "retire"] : ["reserve", "run", "retire"]);
    assert.equal(f.calls[0].at(-1).aborted, true);
    assert.equal(f.state.busy, null);
    assert.equal(f.state.page, null);
    assert.match(f.state.notice, /expired/);
  });
}

for (const phase of ["page", "csv"]) {
  test(`a late ${phase} completion cannot publish after the deadline even before timers run`, async t => {
    t.mock.timers.enable({ apis: ["setTimeout", "Date"] });
    const finishLate = value => {
      // Advance the wall clock without dispatching the overdue timeout.
      t.mock.timers.setTime(Date.now() + 1500);
      return value;
    };
    const f = fixture(t, {
      run: async () => { t.mock.timers.setTime(Date.now() + 3500); return { ...retained, expiresInSeconds: 5 }; },
      page: async (_, __, offset) => offset ? finishLate(result(offset)) : result(),
      csv: async () => finishLate(csv),
    });
    await f.reader.run(query);
    assert.equal(f.state.page.offset, 0);
    if (phase === "page") await f.reader.turn(1);
    else await f.reader.exportCsv();
    assert.equal(f.downloads.length, 0);
    assert.equal(f.state.page, null);
    assert.match(f.state.notice, /expired/);
    assert.deepEqual(f.calls.at(-1), ["retire", saved.id, lease.readId]);
  });
}

test("clock rollback cannot extend a pending export past the elapsed lifetime", async t => {
  t.mock.timers.enable({ apis: ["setTimeout", "Date"], now: 5000 });
  let elapsed = 0;
  t.mock.method(performance, "now", () => elapsed);
  const f = fixture(t, {
    run: async () => { elapsed = 3500; return { ...retained, expiresInSeconds: 5 }; },
    csv: async () => {
      t.mock.timers.setTime(1000);
      elapsed = 5000;
      return csv;
    },
  });
  await f.reader.run(query);
  assert.equal(f.state.page.offset, 0);
  await f.reader.exportCsv();
  assert.equal(f.downloads.length, 0);
  assert.equal(f.state.page, null);
  assert.match(f.state.notice, /expired/);
});

test("page and export failures remove prior rows and allow an explicit fresh run after recovery", async t => {
  for (const [status, code, notice, reason] of [
    [401, "", null, "verify"], [403, "", null, "verify"], [404, "", null, "verify"], [409, "", null, "changed"],
    [409, "snapshot_cancelled", /cancelled/], [410, "", /expired/], [422, "snapshot_limit", /limit/],
    [503, "snapshot_busy", /busy/], [503, "snapshot_unavailable", /unavailable/, "unavailable"],
    [504, "", /timed out/], [0, "network_error", /connection/],
  ]) {
    const fail = async () => { throw Object.assign(new Error("protected diagnostic"), { status, code }); };
    const f = fixture(t, { page: (_, __, offset) => offset ? fail() : result(), csv: fail });
    for (const action of [() => f.reader.turn(1), f.reader.exportCsv]) {
      await f.reader.run(query);
      assert.equal(f.state.page.offset, 0);
      await action();
      assert.equal(f.state.page, null);
      assert.equal(f.state.busy, null);
      assert.doesNotMatch(f.state.notice, /protected diagnostic/);
      if (notice) assert.match(f.state.notice, notice);
      assert.deepEqual(f.invalidations.splice(0), reason ? [reason] : []);
      assert.deepEqual(f.calls.at(-1), ["retire", saved.id, lease.readId]);
    }
  }
});

test("an unexpected read ID or page makes the original lease unusable", async t => {
  for (const patch of [{ run: async () => ({ ...retained, readId: "other" }) },
    { page: async () => result(50) }, { reserve: async () => ({ ...lease, expiresInSeconds: 0 }) }]) {
    const f = fixture(t, patch);
    await f.reader.run(query);
    assert.equal(f.state.page, null);
    assert.deepEqual(f.calls.at(-1), ["retire", saved.id, lease.readId]);
  }
});
