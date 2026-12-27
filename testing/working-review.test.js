import assert from "node:assert/strict";
import { test } from "node:test";
import { askWorking, bindWorkingAssistant } from "../src/schemii/schemii/web/assets/ai-working.js";
import { createSnapshotSession, snapshotStatus } from "../src/schemii/schemii/web/assets/snapshot-workspaces.js";
import { receiveWorkingOutcome, rememberReview } from "../src/schemii/schemii/web/assets/working-changes.js";
import { typedBatch } from "../src/schemii/schemii/web/assets/working-import.js";

const copy = { id: "sw_test", name: "Notes", access: "granted", revision: 1, fingerprint: "schema",
  connectionId: "work_notes", connectionRevision: 1, mode: "read_write", generation: null,
  backend: "sqlite", namespace: "main", database: "notes" };
const actor = "account";
const first = "11111111-1111-4111-8111-111111111111";
const second = "22222222-2222-4222-8222-222222222222";

function replaceGlobal(t, name, value) {
  const original = Object.getOwnPropertyDescriptor(globalThis, name);
  Object.defineProperty(globalThis, name, { configurable: true, value });
  t.after(() => original ? Object.defineProperty(globalThis, name, original) : delete globalThis[name]);
}

test("removing a working copy clears only its own notice and a failed open preserves Retry", async t => {
  replaceGlobal(t, "window", new EventTarget());
  replaceGlobal(t, "document", { createElement: () => Object.assign(new EventTarget(), {
    classList: { add() {} }, dataset: {}, content: {}, setAttribute() {}, replaceChildren() {},
  }) });
  const notice = {};
  const show = text => { notice.textContent = text; notice.hidden = !text; };
  const attachment = { replaceChildren(label, remove) { this.remove = remove; } };
  const panel = { classList: { contains: () => true } };
  let loaded = true;
  const open = async () => { show(loaded ? "" : "Could not load. Retry"); return loaded; };
  const bound = bindWorkingAssistant({ attachment, notice, panel, input: { focus() {} } }, open, () => true, show);
  await askWorking(copy);
  assert.match(notice.textContent, /attached copy/);
  attachment.remove.dispatchEvent(new Event("click"));
  assert.ok(notice.hidden);
  assert.equal(bound.source, undefined);
  await askWorking(copy);
  show("New error");
  bound.clear();
  assert.equal(notice.textContent, "New error");
  loaded = false;
  await askWorking(copy);
  assert.equal(notice.textContent, "Could not load. Retry");
  assert.equal(bound.source, undefined);
});

test("a missing actor or unreadable receipts block deletion while immutable snapshots stay usable", async t => {
  const snapshots = { ...copy, id: "archive", mode: "read_only", connectionId: "sqlite_archive", generation: "1" };
  const revoked = { id: "removed", revision: 1, access: "revoked" };
  const deleted = [];
  let actorId;
  const session = createSnapshotSession({
    list: () => ({ actorId, discoveryFailed: !actorId, profiles: [], workspaces: [copy, revoked, snapshots] }),
    remove: id => deleted.push(id),
  }, () => {});
  let disabled = true;
  replaceGlobal(t, "localStorage", new Proxy({}, { ownKeys() {
    if (actorId && disabled) throw new Error("storage disabled");
    return [];
  } }));
  for (actorId of [undefined, actor]) {
    await session.refresh();
    for (const id of [copy.id, revoked.id, snapshots.id]) await session.remove(session.state.workspaces.find(item => item.id === id));
  }
  disabled = false;
  await session.remove(copy);
  assert.deepEqual(deleted, [snapshots.id, snapshots.id, copy.id]);
});

test("resolving the last pending import clears only the recovery warning, including changes from other tabs", async t => {
  const entries = {
    setItem(key, value) { this[key] = value; }, getItem(key) { return this[key]; }, removeItem(key) { delete this[key]; },
  };
  replaceGlobal(t, "localStorage", entries);
  const session = createSnapshotSession({
    list: () => ({ actorId: actor, profiles: [], workspaces: [copy] }),
    open: () => ({ workspace: copy, canDesign: true, tables: [],
      catalog: { version: 1, namespace: "main", objects: [], relationships: [], fingerprint: copy.fingerprint } }),
  }, () => {});
  await session.refresh();
  await session.open(copy);
  session.invalidateRead("changed", "Keep this notice.");
  const operation = "bulk_import";
  const committed = { operationId: first, outcome: "committed", refreshBaseline: false };
  for (const id of [first, second]) rememberReview(actor, copy.id, id, operation);
  session.refreshReviews();
  const pending = { operation, reviewId: first };
  receiveWorkingOutcome(session, pending, { ...committed, outcome: "uncertain" });
  assert.match(snapshotStatus(session.state), /unconfirmed/);
  receiveWorkingOutcome(session, pending, committed);
  assert.match(snapshotStatus(session.state), /unconfirmed/);
  const other = { operation, reviewId: second };
  receiveWorkingOutcome(session, other, committed); // A stale acknowledgement cannot clear a different ID.
  assert.match(snapshotStatus(session.state), /unconfirmed/);
  receiveWorkingOutcome(session, other, { ...committed, operationId: second });
  assert.doesNotMatch(snapshotStatus(session.state), /unconfirmed/);
  assert.equal(session.state.notice, "Keep this notice.");
  assert.equal(session.state.comparison, "changed");
});

test("the reviewed batch binds round-tripping REAL values and exact integer strings", () => {
  const columns = ["REAL", "NUMERIC", "INTEGER", "NUMERIC", "REAL"].map((affinity, i) => ({ name: String(i), affinity }));
  const input = "9007199254740993\t0.1234567890123456789\t9223372036854775807\t-9223372036854775808\t-0.0";
  const [row] = typedBatch({ name: "samples", columns }, columns, input).rows;
  assert.deepEqual(row.map(item => item.storageClass), ["real", "real", "integer", "integer", "real"]);
  assert.deepEqual(row.map(item => item.value), ["9007199254740992", "0.12345678901234568", "9223372036854775807", "-9223372036854775808", "0"]);
});
