import assert from "node:assert/strict";
import test from "node:test";
import { snapshotApi } from "../../src/schemii/schemii/web/assets/api.js";
import { createSnapshotSession } from "../../src/schemii/schemii/web/assets/snapshot-workspaces.js";

const workspace = {
  id: "sw_1", access: "granted", name: "Library", revision: 3, connectionId: "sqlite_1",
  connectionRevision: 2, generation: "123", fingerprint: "source",
};
const name = 'Sale."表"';
const table = '"Sale.""表"""';
const objects = [
  { kind: "table", name, sql: `CREATE TABLE ${table} (a INTEGER, b TEXT COLLATE NOCASE DEFAULT 'x', PRIMARY KEY(a,b)) STRICT, WITHOUT ROWID` },
  { kind: "index", name: "sqlite_autoindex_sale_1", sql: null },
  { kind: "index", name: "i", sql: `CREATE INDEX i ON ${table}(lower(b)) WHERE a > 1` },
  { kind: "trigger", name, sql: `CREATE TRIGGER ${table} AFTER INSERT ON ${table} BEGIN SELECT 1; END` },
  { kind: "view", name: "v", sql: `CREATE VIEW v AS SELECT a FROM ${table}` },
  { kind: "table", name: "", sql: 'CREATE TABLE "" (typeless, x AS (typeless + 1))' },
].map(object => ({ ...object, protected: true, warnings: [], table_name: name }));
const eligibility = objects.map(({ sql }, ordinal) => ({
  ordinal, role: sql ? "definition" : "auxiliary", editable: Boolean(sql), reason: sql ? null : "automatic_index",
}));
const catalog = { version: 1, namespace: "main", fingerprint: workspace.fingerprint, objects, warnings: [] };
const original = {
  workspaceId: workspace.id, revision: workspace.revision, sourceFingerprint: workspace.fingerprint,
  saved: false, document: { ...catalog, engine: "sqlite", fingerprint: "design" }, eligibility,
  canEdit: true, canExportSql: true, unavailableReason: null,
};

function rejected(status, code, ordinal) {
  throw Object.assign(new Error("secret diagnostic"), { status, code, details: { ordinal } });
}

async function setup(overrides = {}) {
  const server = { data: structuredClone(original), tables: [], allowed: true };
  const writes = [], downloads = [], exports = [];
  const summary = () => ({ ...workspace, revision: server.data.revision });
  const view = () => ({ workspace: summary(), tables: server.tables, catalog });
  const api = {
    list: async () => ({ enabled: false, profiles: [], workspaces: server.allowed ? [summary()] : [] }),
    open: async () => view(),
    design: async () => structuredClone(server.data),
    saveLayout: async (id, body) => {
      writes.push([id, body]);
      server.data.revision++;
      server.tables = body.tables;
      return view();
    },
    saveDesign: async (id, body) => {
      writes.push([id, body]);
      for (const edit of body.edits) {
        server.data.document.objects.find(item => item.kind === edit.kind && item.name === edit.name).sql = edit.sql;
      }
      server.data.saved = true;
      server.data.revision++;
      return structuredClone(server.data);
    },
    exportDesign: async (id, revision, type) => {
      exports.push([id, revision, type]);
      return new Blob(["server bytes"]);
    },
    ...overrides,
  };
  const session = createSnapshotSession(api, () => {}, (...args) => downloads.push(args));
  await session.refresh();
  await session.open(session.state.workspaces[0]);
  return { session, actions: session.design, server, writes, downloads, exports };
}

test("only the owner snapshot design endpoints receive edits and reviewed-version downloads", async t => {
  const calls = [];
  let response;
  t.mock.method(globalThis, "fetch", async (path, options) => {
    calls.push([path, options.method || "GET", options.body, options.headers.Accept]);
    assert.equal(options.cache, "no-store");
    assert.equal(options.credentials, "same-origin");
    return response;
  });
  const options = { signal: new AbortController().signal };
  const body = { expectedRevision: 3, sourceFingerprint: "source", edits: [{ kind: "table", name, sql: objects[0].sql }] };
  response = Response.json(original);
  await snapshotApi.design("a/b", options);
  response = Response.json(original);
  await snapshotApi.saveDesign("a/b", body, options);
  for (const type of ["json", "sql"]) {
    response = new Response("bytes\r\n", { headers: {
      "Content-Type": `application/${type}; charset=UTF-8`, "Content-Disposition": 'attachment; filename="x"',
    } });
    const blob = await snapshotApi.exportDesign("a/b", 3, type, options);
    assert.equal(await blob.text(), "bytes\r\n");
  }
  const root = "/api/v1/schemii/snapshot-workspaces/a%2Fb/design";
  assert.deepEqual(calls, [
    [root, "GET", undefined, "application/json"], [root, "PUT", JSON.stringify(body), "application/json"],
    [root + "/export.json?expectedRevision=3", "GET", undefined, "application/json"],
    [root + "/export.sql?expectedRevision=3", "GET", undefined, "application/sql"],
  ]);
  for (response of [Response.json({}), new Response("sign in", { headers: { "Content-Type": "text/html" } }),
    Response.json({ error: { code: "definition_mismatch", details: { ordinal: 4 } } }, { status: 422 })]) {
    await assert.rejects(snapshotApi.exportDesign("a/b", 3, "json", options), { status: response.status });
  }
});

test("initial and saved downloads use the reviewed workspace revision even offline, drafts send only exact changed objects", async () => {
  const { session, actions, writes, exports, downloads } = await setup();
  const before = structuredClone(catalog);
  session.move();
  await session.openDesign();
  assert.equal(session.state.design.saved, false);
  await actions.exportFile("json");
  await actions.exportFile("sql");
  actions.select(1);
  actions.edit("not allowed");
  assert.equal(session.state.design.drafts.size, 0);
  const edits = [];
  for (const ordinal of [5, 4, 3, 2, 0]) {
    const { kind, name, sql } = objects[ordinal];
    const edit = { kind, name, sql: sql + "  " };
    edits.unshift(edit);
    actions.select(ordinal);
    actions.edit(edit.sql);
  }
  await actions.exportFile("sql");
  session.closeDesign();
  assert.equal(session.state.dirty, true);
  await session.save([{ name, x: 10, y: 20 }]);
  await session.openDesign();
  assert.equal(session.state.design.drafts.size, 5);
  await actions.save();
  assert.deepEqual(writes, [
    ["sw_1", { expectedRevision: 3, tables: [{ name, x: 10, y: 20 }] }],
    ["sw_1", { expectedRevision: 4, sourceFingerprint: "source", edits }],
  ]);
  assert.equal(session.state.design.saved, true);
  assert.equal(session.state.design.drafts.size, 0);
  await actions.exportFile("sql");
  assert.deepEqual(exports, [["sw_1", 3, "json"], ["sw_1", 3, "sql"], ["sw_1", 5, "sql"]]);
  assert.equal(await downloads[2][0].text(), "server bytes");
  assert.equal(downloads[2][1], "sqlite-design-r5.sql");
  assert.deepEqual(session.state.view.catalog, before);
  session.closeDesign();
  session.move();
  await session.save([]);
  assert.equal(writes.at(-1)[1].expectedRevision, 5);
  await session.refresh();
  await session.open(session.state.workspaces[0]);
  await session.openDesign();
  assert.equal(session.state.design.document.objects[3].sql, edits[2].sql);
});

test("a protected or unknown object locks the entire design and SQL while preserving JSON", async () => {
  for (const reason of ["virtual_table_uninspected", "unknown_metadata", "future_reason", "sqlite_unavailable"]) {
    const { session, actions, server, writes, exports } = await setup();
    if (reason === "sqlite_unavailable") {
      Object.assign(server.data, { canEdit: false, canExportSql: false, unavailableReason: reason });
    } else {
      Object.assign(server.data.eligibility[3], { role: "protected", editable: false, reason });
    }
    await session.openDesign();
    actions.edit("not allowed");
    await actions.save();
    await actions.exportFile("sql");
    await actions.exportFile("json");
    assert.equal(session.state.design.drafts.size, 0);
    assert.deepEqual(writes, []);
    assert.deepEqual(exports, [["sw_1", 3, "json"]]);
  }
});

test("textarea line normalization cannot rewrite untouched CRLF or CR inside literals in an edited object", async () => {
  const { session, actions, server, writes } = await setup();
  const before = `CREATE TABLE ${table} (\r\n a DEFAULT 'one\r\ntwo', b DEFAULT 'three\rfour'\r\n)`;
  server.data.document.objects[0].sql = before;
  await session.openDesign();
  const text = before.replace(/\r\n?/g, "\n");
  actions.edit(text);
  assert.equal(session.state.design.drafts.size, 0);
  actions.edit(text.replace("a DEFAULT", "a TEXT DEFAULT"));
  actions.edit(text.replace("a DEFAULT", "a TEXT DEFAULT").replace("b DEFAULT", "b BLOB DEFAULT"));
  await actions.save();
  assert.equal(writes[0][1].edits[0].sql, before.replace("a DEFAULT", "a TEXT DEFAULT").replace("b DEFAULT", "b BLOB DEFAULT"));
});

const displayed = sql => sql.replace(/\r\n?/g, "\n");

test("one replacement around a multiline default keeps native endings on the save wire", async () => {
  for (const value of ["first\r\nsecond", "one\rtwo\nthree\r\nfour", "repeat\r\nrepeat\rrepeat", "🦕".repeat(1200) + "\r\n終"]) {
    const { session, actions, server, writes } = await setup();
    const before = `CREATE TABLE ${table} (a INTEGER, s TEXT DEFAULT '${value}', z TEXT)`;
    server.data.document.objects[0].sql = before;
    await session.openDesign();
    const expected = before.replace("a INTEGER", "a TEXT").replace("z TEXT", "z BLOB");
    actions.edit(displayed(expected));
    await actions.save();
    assert.deepEqual(writes, [["sw_1", {
      expectedRevision: 3, sourceFingerprint: "source", edits: [{ kind: "table", name, sql: expected }],
    }]]);
  }
});

test("inserting and removing lines around a default preserves the exact literal through undo", async () => {
  const { session, actions, server, writes } = await setup();
  const native = `CREATE TABLE ${table} (a INTEGER, s TEXT DEFAULT 'first\r\nsecond\rthird',\n z TEXT)`;
  server.data.document.objects[0].sql = native;
  await session.openDesign();
  const changed = native.replace("a INTEGER, ", "a TEXT,\n  ").replace(",\n z TEXT", ", z BLOB");
  actions.edit(displayed(changed));
  assert.equal(session.state.design.drafts.get(0), changed);
  actions.edit(displayed(native));
  assert.equal(session.state.design.drafts.size, 0);
  actions.edit(displayed(changed));
  actions.edit(displayed(changed).replace("first", "changed"));
  actions.edit(displayed(changed));
  await actions.save();
  assert.equal(writes[0][1].edits[0].sql, changed);
});

test("ambiguous mixed endings block the batch across edits and reload until explicitly resolved", async () => {
  const { session, actions, server, writes } = await setup();
  const native = `CREATE TABLE ${table} (a DEFAULT 'x\r\nx\rx', b TEXT)`;
  server.data.document.objects[0].sql = native;
  await session.openDesign();
  const draft = displayed(native).replace("x\nx\nx", "x\nx");
  actions.edit(draft);
  actions.edit(draft + " ");
  actions.select(2);
  actions.edit("CREATE INDEX i ON t(b)");
  await actions.save();
  await actions.load();
  await actions.save();
  assert.deepEqual(writes, []);
  assert.equal(session.state.design.selected, 0);
  assert.equal(session.state.design.drafts.get(0), draft + " ");
  actions.edit(displayed(native));
  await actions.save();
  assert.deepEqual(writes[0][1].edits, [{ kind: "index", name: "i", sql: "CREATE INDEX i ON t(b)" }]);
});

test("swapping unique multiline defaults preserves their own native endings", async () => {
  const { session, actions, server, writes } = await setup();
  const first = "a TEXT DEFAULT 'one\r\none'";
  const second = "b TEXT DEFAULT 'two\ntwo'";
  server.data.document.objects[0].sql = `CREATE TABLE ${table} (${first}, ${second})`;
  await session.openDesign();
  const expected = `CREATE TABLE ${table} (${second}, ${first})`;
  actions.edit(displayed(expected));
  await actions.save();
  assert.equal(writes[0][1].edits[0].sql, expected);
});

test("a swap preserves repeated identical native defaults wherever they move", async () => {
  for (const ending of ["\r\n", "\r", "\n"]) {
    const { session, actions, server, writes } = await setup();
    const first = `a TEXT DEFAULT 'X${ending}1'`;
    const second = `b TEXT DEFAULT 'Y${ending === "\n" ? "\r\n" : "\n"}1'`;
    const third = `c TEXT DEFAULT 'X${ending}1'`;
    server.data.document.objects[0].sql = `CREATE TABLE ${table} (${first}, ${second}, ${third})`;
    await session.openDesign();
    const expected = `CREATE TABLE ${table} (${second}, ${first}, ${third})`;
    actions.edit(displayed(expected));
    await actions.save();
    assert.equal(writes[0][1].edits[0].sql, expected);
  }
});

test("formatting uses the preceding draft after separate edits to repeated defaults", async () => {
  for (const reload of [false, true]) {
    const { session, actions, server, writes } = await setup();
    const base = `CREATE TABLE ${table} (a DEFAULT 'X\r\n1', b DEFAULT 'Y\n1', c DEFAULT 'X\r\n1')`;
    server.data.document.objects[0].sql = base;
    await session.openDesign();
    const first = base.replace("'X", "'Z");
    const next = first.replace("'Y", "'X");
    actions.edit(displayed(first));
    actions.edit(displayed(next));
    assert.equal(session.state.design.drafts.get(0), next);
    if (reload) await actions.load();
    const formatted = next.replace("(a", "(\n  a");
    actions.edit(displayed(formatted));
    assert.equal(session.state.design.drafts.get(0), formatted);
    await actions.save();
    assert.equal(writes[0][1].edits[0].sql, formatted);
  }
});

test("moving a newly edited mixed pair requires review even on subsequent keystrokes", async () => {
  const { session, actions, server, writes } = await setup();
  const base = `CREATE TABLE ${table} (a DEFAULT 'X\r\n1', b DEFAULT 'Y\n1', c DEFAULT 'X\r\n1')`;
  server.data.document.objects[0].sql = base;
  await session.openDesign();
  actions.edit(displayed(base).replace("'X", "'Z"));
  actions.edit(displayed(base).replace("'X", "'Z").replace("'Y", "'X"));
  const swap = `CREATE TABLE ${table} (a DEFAULT 'Z\n1', c DEFAULT 'X\n1', b DEFAULT 'X\n1')`;
  actions.edit(swap);
  actions.edit(swap + " ");
  await actions.save();
  assert.deepEqual(writes, []);
  actions.resolve(true);
  await actions.save();
  assert.equal(writes[0][1].edits[0].sql, swap.replace("Z\n", "Z\r\n") + " ");
});

test("a repeated default with conflicting native bytes requires review after a swap", async () => {
  const { session, actions, server, writes } = await setup();
  const first = "a TEXT DEFAULT 'X\r\n1'";
  const second = "b TEXT DEFAULT 'Y\n1'";
  const third = "c TEXT DEFAULT 'X\n1'";
  server.data.document.objects[0].sql = `CREATE TABLE ${table} (${first}, ${second}, ${third})`;
  await session.openDesign();
  const draft = displayed(`CREATE TABLE ${table} (${second}, ${first}, ${third})`);
  actions.edit(draft);
  await actions.save();
  assert.deepEqual(writes, []);
  actions.resolve(true);
  await actions.save();
  assert.equal(writes[0][1].edits[0].sql, draft);
});

test("undoing a partial deletion brings back native breaks in an unsaved draft", async () => {
  const { session, actions, server, writes } = await setup();
  const first = "a TEXT DEFAULT 'X\r\n1', ";
  const base = `CREATE TABLE ${table} (${first}b TEXT DEFAULT 'Y\n1', c TEXT)`;
  server.data.document.objects[0].sql = base;
  await session.openDesign();
  const partial = base.replace("c TEXT", "c BLOB");
  actions.edit(displayed(partial));
  actions.edit(displayed(partial.replace(first, "")));
  actions.edit(displayed(partial));
  await actions.save();
  assert.equal(writes[0][1].edits[0].sql, partial);
});

test("successive undo and redo restore native breaks in an edited definition", async () => {
  for (const endings of [["\r\n", "\r\n"], ["\r", "\r\n", "\n", "\r", "\r\n"]]) {
    const { session, actions, server, writes } = await setup();
    const fields = endings.map((e, i) => `k${i} DEFAULT 'v${i}${e}end'`);
    const base = `CREATE TABLE ${table} (${fields.join(", ")}, c TEXT)`;
    server.data.document.objects[0].sql = base;
    await session.openDesign();
    const draft = base.replace("c TEXT", "c BLOB");
    actions.edit(displayed(draft));
    const states = [draft];
    for (const [i, e] of endings.entries()) {
      states.push(states.at(-1).replace(`v${i}${e}`, `v${i}`));
      actions.edit(displayed(states.at(-1)));
    }
    if (endings.length > 2) await actions.load();
    const undo = states.slice(0, -1).reverse();
    for (const state of [...undo, ...states.slice(1), ...undo]) {
      actions.edit(displayed(state));
      assert.equal(session.state.design.drafts.get(0), state);
    }
    await actions.save();
    assert.equal(writes[0][1].edits[0].sql, draft);
  }
});

test("an undo beyond retained edits cannot silently normalize a native default", async () => {
  const { session, actions, server, writes } = await setup();
  const value = Array.from({ length: 40 }, (_, i) => `part${i}\r\n`).join("");
  const base = `CREATE TABLE ${table} (a DEFAULT '${value}', c TEXT)`;
  server.data.document.objects[0].sql = base;
  await session.openDesign();
  const draft = base.replace("c TEXT", "c BLOB");
  const states = [draft];
  actions.edit(displayed(draft));
  for (let i = 0; i < 40; i++) {
    states.push(states.at(-1).replace("\r\n", ""));
    actions.edit(displayed(states.at(-1)));
  }
  for (const state of states.reverse()) actions.edit(displayed(state));
  await actions.load();
  await actions.save();
  assert.deepEqual(writes, []);
  assert.ok(session.state.design.lineReviews.has(0));
  actions.resolve(false);
  assert.equal(session.state.design.drafts.size, 0);
});

test("confirming a changed paste after two cuts keeps other known native breaks", async () => {
  const { session, actions, server, writes } = await setup();
  const base = `CREATE TABLE ${table} (a DEFAULT 'X\r\n1', b DEFAULT 'Y\r2', c DEFAULT 'K\r\n3')`;
  server.data.document.objects[0].sql = base;
  await session.openDesign();
  const first = base.replace("X\r\n", "X");
  const second = first.replace("Y\r", "Y");
  actions.edit(displayed(first));
  actions.edit(displayed(second));
  const pasted = second.replace("X1", "X\n1");
  actions.edit(displayed(pasted));
  await actions.save();
  assert.deepEqual(writes, []);
  actions.resolve(true);
  await actions.save();
  assert.equal(writes[0][1].edits[0].sql, pasted);
});

test("confirming a formatting LF keeps earlier undo steps across edits and reload", async () => {
  for (const reload of [false, true]) {
    const { session, actions, server, writes } = await setup();
    const base = `CREATE TABLE ${table} (a DEFAULT 'X\r\n1', b DEFAULT 'Y\r\n2', c TEXT)`;
    server.data.document.objects[0].sql = base;
    await session.openDesign();
    const draft = base.replace("c TEXT", "c BLOB");
    const first = draft.replace("X\r\n", "X");
    const second = first.replace("Y\r\n", "Y");
    const formatted = second.replace("(a", "(\n  a");
    for (const sql of [draft, first, second, formatted]) actions.edit(displayed(sql));
    assert.ok(session.state.design.lineReviews.has(0));
    actions.resolve(true);
    assert.equal(session.state.design.lineReviews.size, 0);
    assert.equal(session.state.design.drafts.get(0), formatted);
    if (reload) {
      actions.edit(formatted + " ");
      const twice = formatted.replace(", c", ",\n  c");
      actions.edit(twice);
      assert.ok(session.state.design.lineReviews.has(0));
      actions.resolve(true);
      actions.select(2);
      await actions.load();
      actions.select(0);
      actions.edit(formatted + " ");
      actions.edit(formatted);
    }
    for (const sql of [second, first, draft]) actions.edit(displayed(sql));
    await actions.save();
    assert.equal(writes[0][1].edits[0].sql, draft);
  }
});

async function confirmedLineDraft(endings) {
  const controls = await setup();
  const { session, actions, server, writes } = controls;
  const base = `CREATE TABLE ${table} (a DEFAULT 'X${endings[0]}1', b DEFAULT 'Y${endings[1]}2', c TEXT)`;
  server.data.document.objects[0].sql = base;
  await session.openDesign();
  const draft = displayed(base).replace("c TEXT", "c BLOB");
  const first = draft.replace("X\n", "X");
  const second = first.replace("Y\n", "Y");
  for (const sql of [draft, first, second]) actions.edit(sql);
  for (const sql of [second.replace("X1", "X\n1"), draft]) {
    actions.edit(sql);
    assert.ok(session.state.design.lineReviews.has(0));
    await actions.save();
    assert.deepEqual(writes, []);
    actions.resolve(true);
  }
  return { ...controls, base, draft };
}

test("an older checkpoint cannot overwrite a confirmed LF when another break returns", async () => {
  const { actions, writes, draft } = await confirmedLineDraft(["\r\n", "\r\n"]);
  await actions.save();
  assert.equal(writes[0][1].edits[0].sql, draft);
});

test("returning to the saved display text cannot erase confirmed LF choices", async () => {
  for (const endings of [["\r\n", "\r\n"], ["\r", "\r\n"]]) {
    const { session, actions, writes, base, draft } = await confirmedLineDraft(endings);
    actions.edit(displayed(base));
    actions.edit(draft);
    await actions.save();
    assert.equal(writes[0][1].edits[0].sql, draft);
    assert.equal(session.state.design.document.objects[0].sql, draft);
  }
});

test("a draft differing only in native line endings survives selection and reload", async () => {
  const { session, actions, writes, base } = await confirmedLineDraft(["\r\n", "\r"]);
  actions.edit(displayed(base));
  assert.equal(session.state.design.drafts.get(0), displayed(base));
  actions.select(2);
  await actions.load();
  actions.select(0);
  assert.equal(session.state.design.drafts.get(0), displayed(base));
  await actions.save();
  assert.equal(writes[0][1].edits[0].sql, displayed(base));
  assert.equal(session.state.design.drafts.size, 0);
});

test("a reload cannot confirm uncertain line endings even when the server saved identical LF text", async () => {
  const { session, actions, server, writes } = await setup();
  const base = `CREATE TABLE ${table} (a DEFAULT 'x\r\nx\rx', c TEXT)`;
  server.data.document.objects[0].sql = base;
  await session.openDesign();
  const pending = displayed(base).replace("x\nx\nx", "x\nx");
  actions.edit(pending);
  assert.ok(session.state.design.lineReviews.has(0));
  server.data.revision++;
  server.data.document.objects[0].sql = pending;
  await actions.load();
  assert.ok(session.state.design.lineReviews.has(0));
  actions.resolve(true); // Keep the draft over the other session's changes.
  assert.ok(session.state.design.lineReviews.has(0));
  actions.resolve(true); // Now the native bytes have been confirmed.
  assert.equal(session.state.design.drafts.size, 0);
  await actions.save();
  assert.deepEqual(writes, []);
});

test("discarding a line-ending-only draft restores the original native SQL", async () => {
  const { session, actions, writes, base, draft } = await confirmedLineDraft(["\r", "\r\n"]);
  actions.edit(displayed(base));
  assert.ok(session.state.design.drafts.has(0));
  actions.resolve(false);
  actions.edit(draft);
  actions.edit(displayed(base));
  assert.equal(session.state.design.drafts.size, 0);
  await actions.save();
  assert.deepEqual(writes, []);
  actions.edit(draft);
  await actions.save();
  assert.equal(writes[0][1].edits[0].sql, base.replace("c TEXT", "c BLOB"));
});

test("undoing an ambiguous deletion after Confirm LF restores the prior draft", async () => {
  const { session, actions, server, writes } = await setup();
  const base = `CREATE TABLE ${table} (a DEFAULT 'x\r\nx\rx', c TEXT)`;
  server.data.document.objects[0].sql = base;
  await session.openDesign();
  const draft = base.replace("c TEXT", "c BLOB");
  actions.edit(displayed(draft));
  actions.edit(displayed(draft).replace("x\nx\nx", "x\nx"));
  assert.ok(session.state.design.lineReviews.has(0));
  actions.resolve(true);
  assert.equal(session.state.design.lineReviews.size, 0);
  actions.edit(displayed(draft));
  await actions.save();
  assert.equal(writes[0][1].edits[0].sql, draft);
});

test("confirming one break after undo history overflow leaves older breaks unresolved", async () => {
  const { session, actions, server, writes } = await setup();
  const literal = Array.from({ length: 20 }, (_, i) => `p${i}\r\n`).join("");
  const base = `CREATE TABLE ${table} (a DEFAULT '${literal}', c TEXT)`;
  server.data.document.objects[0].sql = base;
  await session.openDesign();
  const draft = base.replace("c TEXT", "c BLOB");
  const steps = [draft];
  actions.edit(displayed(draft));
  for (let i = 0; i < 20; i++) {
    steps.push(steps.at(-1).replace("\r\n", ""));
    actions.edit(displayed(steps.at(-1)));
  }
  while (!session.state.design.lineReviews.size && steps.length > 1) {
    steps.pop();
    actions.edit(displayed(steps.at(-1)));
  }
  assert.ok(steps.length > 1 && session.state.design.lineReviews.has(0));
  actions.resolve(true);
  await actions.load();
  actions.edit(displayed(draft));
  await actions.save();
  assert.deepEqual(writes, []);
  assert.ok(session.state.design.lineReviews.has(0));
});

test("pasting a cut literal into a different draft position requires a line-ending decision", async () => {
  const { session, actions, server, writes } = await setup();
  const first = "a TEXT DEFAULT 'X\r\n1'";
  const second = "b TEXT DEFAULT 'Y\n1'";
  server.data.document.objects[0].sql = `CREATE TABLE ${table} (${first}, ${second})`;
  await session.openDesign();
  actions.edit(`CREATE TABLE ${table} (${second})`);
  const draft = displayed(`CREATE TABLE ${table} (${second}, ${first})`);
  actions.edit(draft);
  await actions.save();
  assert.deepEqual(writes, []);
  actions.resolve(true);
  await actions.save();
  assert.equal(writes[0][1].edits[0].sql, draft);
});

test("a new copy of a native default needs review when its line ending is ambiguous", async () => {
  const { session, actions, server, writes } = await setup();
  server.data.document.objects[0].sql = `CREATE TABLE ${table} (a DEFAULT 'X\r\n1', b DEFAULT 'Y\n1')`;
  await session.openDesign();
  const draft = `CREATE TABLE ${table} (b DEFAULT 'X\n1', a DEFAULT 'X\n1')`;
  actions.edit(draft);
  await actions.save();
  assert.deepEqual(writes, []);
  actions.resolve(true);
  await actions.save();
  assert.equal(writes[0][1].edits[0].sql, draft);
});

test("indistinguishable quoted defaults with different native endings cannot be swapped silently", async () => {
  const { session, actions, server, writes } = await setup();
  const first = "a TEXT DEFAULT 'same\r\nvalue'";
  const second = "b TEXT DEFAULT 'same\nvalue'";
  server.data.document.objects[0].sql = `CREATE TABLE ${table} (${first}, ${second})`;
  await session.openDesign();
  const draft = displayed(`CREATE TABLE ${table} (${second}, ${first})`);
  actions.edit(draft);
  await actions.save();
  assert.deepEqual(writes, []);
  actions.resolve(true);
  await actions.save();
  assert.equal(writes[0][1].edits[0].sql, draft);
});

test("moving a multiline default outside the matched text requires review, separate from a concurrent save", async () => {
  const { session, actions, server, writes } = await setup();
  const first = "a TEXT DEFAULT 'first\r\nsecond'";
  const second = `b TEXT DEFAULT '${"b".repeat(80)}'`;
  const native = `CREATE TABLE ${table} (${first}, ${second})`;
  server.data.document.objects[0].sql = native;
  await session.openDesign();
  const draft = displayed(`CREATE TABLE ${table} (${second}, ${first})`);
  actions.edit(draft);
  await actions.save();
  assert.deepEqual(writes, []);
  server.data.revision++;
  server.data.document.objects[0].sql = native + " STRICT";
  await actions.load();
  actions.resolve(true); // Keep this draft over the concurrent change.
  await actions.save();
  assert.deepEqual(writes, []);
  actions.resolve(true); // Accept the uncertain line ending.
  actions.edit(draft + " ");
  await actions.save();
  assert.equal(writes[0][1].edits[0].sql, draft + " ");
});

test("a large replacement cannot silently normalize native breaks or prevent recovery", async () => {
  const { session, actions, server, writes } = await setup();
  const native = `CREATE TABLE ${table} (a TEXT DEFAULT 'first\r\nsecond')`;
  server.data.document.objects[0].sql = native;
  await session.openDesign();
  actions.edit(displayed(native).replace("first", "a".repeat(20_000)).replace("second", "b"));
  await actions.save();
  assert.deepEqual(writes, []);
  const expected = native.replace("TEXT", "BLOB");
  actions.edit(displayed(expected));
  actions.edit("");
  actions.edit(displayed(expected));
  await actions.save();
  assert.equal(writes[0][1].edits[0].sql, expected);
});

test("an empty design has no editable object, while JSON remains available", async () => {
  const { session, actions, server, writes, exports } = await setup();
  server.data.document.objects = [];
  server.data.eligibility = [];
  await session.openDesign();
  actions.edit("none");
  await actions.save();
  await actions.exportFile("json");
  assert.deepEqual(writes, []);
  assert.deepEqual(exports, [["sw_1", 3, "json"]]);
});

test("bad or stale design envelopes cannot switch the selected workspace or enable edits", async () => {
  for (const patch of [{ workspaceId: "another" }, { sourceFingerprint: "swapped" }, { revision: 1 },
    { eligibility: [...eligibility].reverse() }, { document: { ...original.document, version: 2 } }]) {
    const { session, actions, writes, exports } = await setup({ design: async () => ({ ...original, ...patch }) });
    await session.openDesign();
    actions.edit("blind");
    await actions.save();
    await actions.exportFile("json");
    assert.equal(session.state.design, null);
    assert.deepEqual([...writes, ...exports], []);
  }
});

test("empty and invalid definitions select the affected original ordinal, keep every draft and suppress server diagnostics", async () => {
  let calls = 0;
  const { session, actions } = await setup({ saveDesign: async () => {
    calls++;
    rejected(422, "unresolved_dependency", 3);
  } });
  await session.openDesign();
  actions.select(3);
  actions.edit("bad trigger");
  actions.select(2);
  actions.edit(" ");
  await actions.save();
  assert.equal(calls, 0);
  assert.equal(session.state.design.invalid, 2);
  actions.edit("new index");
  await actions.save();
  assert.equal(session.state.design.selected, 3);
  assert.equal(session.state.design.invalid, 3);
  assert.equal(session.state.design.drafts.size, 2);
  assert.match(session.state.notice, /references/);
  assert.doesNotMatch(session.state.notice, /secret|bad trigger/);
  assert.equal(session.state.conflict, false);
});

test("positional dependency errors select the trigger and keep the table draft", async () => {
  const { session, actions } = await setup({ saveDesign: async () => {
    rejected(422, "positional_dependency", 3);
  } });
  await session.openDesign();
  const draft = `CREATE TABLE ${table} (b, a)`;
  actions.edit(draft);
  await actions.save();
  assert.equal(session.state.design.selected, 3);
  assert.equal(session.state.design.drafts.get(0), draft);
  assert.match(session.state.notice, /Name the columns in the INSERT/);
  assert.match(session.state.notice, /IN or NOT IN.*subquery with named columns/);
});

test("reload after concurrent design and layout changes needs separate choices and preserves unmatched draft edits", async () => {
  let attempts = 0;
  const { session, actions, server } = await setup({ saveDesign: async () => { attempts++; rejected(409); } });
  session.move();
  await session.openDesign();
  actions.edit("mine");
  actions.select(3);
  actions.edit("my trigger");
  await actions.save();
  assert.equal(session.state.conflict, true);
  await actions.save();
  assert.equal(attempts, 1);
  server.data.saved = true;
  server.data.revision++;
  server.data.document.objects[0].sql = "theirs";
  server.tables = [{ name, x: 99, y: 8 }];
  await actions.load();
  assert.equal(session.state.layoutConflict, true);
  assert.equal(session.state.dirty, true);
  assert.equal(session.state.view.workspace.revision, 3);
  assert.equal(session.state.design.drafts.get(0), "mine");
  await actions.load(true);
  assert.equal(session.state.view.workspace.revision, 4);
  assert.equal(session.state.dirty, false);
  assert.deepEqual(session.state.view.tables, server.tables);
  assert.equal(session.state.design.document.objects[0].sql, "theirs");
  assert.deepEqual(session.state.design.conflicts, new Set([0]));
  await actions.save();
  await actions.load();
  assert.equal(attempts, 1);
  assert.equal(session.state.design.selected, 0);
  actions.resolve(false);
  assert.deepEqual(session.state.design.drafts, new Map([[3, "my trigger"]]));
  await actions.save();
  assert.equal(attempts, 2);
});

test("uncertain saves cannot replay and a confirmed write on reload preserves local card moves", async () => {
  for (const status of [0, 503]) {
    let calls = 0;
    const { session, actions, server } = await setup({ saveDesign: async () => { calls++; rejected(status); } });
    session.move();
    await session.openDesign();
    actions.edit("mine");
    await actions.save();
    await actions.save();
    assert.equal(calls, 1);
    server.data.revision++;
    server.data.saved = true;
    server.data.document.objects[0].sql = "mine";
    await actions.load();
    assert.equal(session.state.dirty, true);
    assert.equal(session.state.conflict, false);
    assert.equal(session.state.design.drafts.size, 0);
  }
});

test("reload carries drafts by exact kind and name across reordered objects and cannot mix two server revisions", async () => {
  const { session, actions, server, writes } = await setup();
  await session.openDesign();
  actions.select(3);
  actions.edit("changed trigger");
  server.data.revision++;
  server.data.document.objects.reverse();
  server.data.eligibility.reverse().forEach((rule, index) => { rule.ordinal = index; });
  await actions.load();
  assert.equal(session.state.design.selected, 2);
  assert.equal(session.state.design.drafts.get(2), "changed trigger");
  await actions.save();
  assert.deepEqual(writes[0][1].edits, [{ kind: "trigger", name, sql: "changed trigger" }]);

  const stale = await setup({
    design: async () => ({ ...original, revision: 4 }),
    open: async () => ({ workspace, catalog, tables: [] }),
  });
  await stale.session.openDesign();
  assert.equal(stale.session.state.conflict, true);
  assert.equal(stale.session.state.design, null);
  assert.equal(stale.session.state.view.workspace.revision, 3);
});

test("unreadable successful save acknowledgments retain the draft and require a reload", async () => {
  for (const response of [null, { ...original, saved: true, revision: 8 }, { ...original, revision: 4 }]) {
    let attempts = 0;
    const { session, actions } = await setup({ saveDesign: async () => { attempts++; return response; } });
    await session.openDesign();
    actions.edit("draft");
    await actions.save();
    await actions.save();
    assert.equal(attempts, 1);
    assert.equal(session.state.conflict, true);
    assert.equal(session.state.design.drafts.get(0), "draft");
  }
});

test("access loss in every design request purges design, layout and catalog, including rejected downloads", async () => {
  for (const method of ["design", "saveDesign", "exportDesign"]) {
    for (const status of [401, 403, 404, 410]) {
      const { session, actions } = await setup({ [method]: async () => rejected(status) });
      session.move();
      await session.openDesign();
      if (method === "saveDesign") { actions.edit("mine"); await actions.save(); }
      if (method === "exportDesign") await actions.exportFile("json");
      assert.equal(session.state.view, null);
      assert.equal(session.state.design, null);
      assert.equal(session.state.dirty, false);
      assert.doesNotMatch(JSON.stringify(session.state), /secret|Library|mine|CREATE/);
    }
  }
});

test("back or session loss cancels pending requests and ignores late responses even if the transport resolves", async () => {
  for (const method of ["design", "saveDesign", "exportDesign"]) {
    let finish, signal;
    const { session, actions, downloads } = await setup({ [method]: (...args) => {
      signal = args.at(-1).signal;
      return new Promise(resolve => { finish = resolve; });
    } });
    let pending = session.openDesign();
    if (method !== "design") {
      await pending;
      if (method === "saveDesign") actions.edit("mine");
      pending = method === "saveDesign" ? actions.save() : actions.exportFile("json");
    }
    session.closeDesign();
    if (method === "saveDesign") {
      assert.equal(signal.aborted, false);
      session.end();
    }
    assert.equal(signal.aborted, true);
    finish(method === "exportDesign" ? new Blob(["private"]) : original);
    await pending;
    assert.equal(session.state.designOpen, false);
    assert.deepEqual(downloads, []);
    if (method !== "exportDesign") assert.equal(session.state.design, null);
  }
});

test("foreground verification suppresses a pending download until access is resolved and rejects stale exports", async () => {
  let finish;
  const { session, actions, server, downloads } = await setup({
    exportDesign: () => new Promise(resolve => { finish = resolve; }),
  });
  await session.openDesign();
  const pending = actions.exportFile("sql");
  server.allowed = false;
  await session.verify();
  finish(new Blob(["private"]));
  await pending;
  assert.deepEqual(downloads, []);
  assert.equal(session.state.design, null);

  const stale = await setup({ exportDesign: async () => rejected(409) });
  await stale.session.openDesign();
  await stale.actions.exportFile("sql");
  assert.equal(stale.session.state.conflict, true);
  assert.deepEqual(stale.downloads, []);
});
