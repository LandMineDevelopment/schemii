import assert from "node:assert/strict";
import { test } from "node:test";
import { workingReviewApi } from "../src/schemii/schemii/web/assets/api.js";
import { bindWorkingAssistant, workingRecovery } from "../src/schemii/schemii/web/assets/ai-working.js";
import { createSnapshotSession, snapshotStatus } from "../src/schemii/schemii/web/assets/snapshot-workspaces.js";
import { rebuildRequirement, reviewedTable, reviewNotice } from "../src/schemii/schemii/web/assets/snapshot-review.js";
import { pendingReview, receiveWorkingOutcome, rememberReview, trackApproval } from "../src/schemii/schemii/web/assets/working-changes.js";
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
  const lifetime = new AbortController();
  const bound = bindWorkingAssistant({
    attachment, notice, panel, input: { focus() {} }, open, setNotice: show,
    available: () => true, workspaceId: () => "workspace", signal: lifetime.signal,
  });
  await bound.ask(copy);
  assert.match(notice.textContent, /attached copy/);
  attachment.remove.dispatchEvent(new Event("click"));
  assert.ok(notice.hidden);
  assert.equal(bound.source, undefined);
  await bound.ask(copy);
  show("New error");
  bound.clear();
  assert.equal(notice.textContent, "New error");
  loaded = false;
  await bound.ask(copy);
  assert.equal(notice.textContent, "Could not load. Retry");
  assert.equal(bound.source, undefined);
  loaded = true;
  const attaching = bound.ask(copy);
  window.dispatchEvent(new Event("schemii:sessionchange"));
  await attaching;
  assert.equal(bound.source, undefined);
  lifetime.abort();
  assert.equal(bound.canAttach(), false);
  await bound.ask(copy);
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

function mockStorage(t) {
  replaceGlobal(t, "localStorage", {
    setItem(key, value) { this[key] = value; }, getItem(key) { return this[key]; }, removeItem(key) { delete this[key]; },
  });
}

test("comparison routes to the first export-only edit and leaves one table for provider review", async t => {
  mockStorage(t);
  const objects = ["table", "table", "view", "index", "trigger"].map((kind, index) => ({
    name: ["notes", "people", "latest", "by_date", "notes"][index], kind, namespace: "main", sql: "opaque",
  }));
  const profile = { ...copy, id: copy.connectionId, canReview: true, canPlan: true, canRebuild: false };
  const saved = { workspaceId: copy.id, sourceFingerprint: copy.fingerprint, revision: 1 };
  let changed;
  const session = createSnapshotSession({
    list: () => ({ actorId: actor, profiles: [profile], workspaces: [copy] }),
    open: () => ({ workspace: copy, canDesign: true, tables: [],
      catalog: { version: 1, namespace: "main", objects, relationships: [], fingerprint: copy.fingerprint } }),
    design: () => ({ ...saved, saved: true, canEdit: true, canExportSql: true, unavailableReason: null,
      document: { version: 1, engine: "sqlite", namespace: "main", objects, fingerprint: "saved" },
      eligibility: objects.map((_, ordinal) => ({ ordinal, editable: true, role: "definition", reason: null })) }),
    review() {
      if (!changed) throw Object.assign(new Error("private"), { status: 404 });
      return { ...saved, designFingerprint: "saved", changes: changed.map(i => objects[i]) };
    },
  }, () => {});
  await session.refresh();
  await session.open(copy);
  await session.openDesign();
  for (const [indices, first, notice, target = null] of [
    [[2], 2, /Export only.*view/],
    [[3], 3, /Export only.*index/],
    [[0, 4], 4, /Export only.*trigger/],
    [[0, 1], 0, /exactly one/],
    [[1], 1, /provider.*backup/, objects[1]],
  ]) {
    changed = indices;
    await session.review();
    const state = session.state;
    assert.equal(state.review[0], first);
    assert.equal(state.design.selected, first);
    assert.equal(reviewedTable(state), target);
    assert.match(reviewNotice(state), notice);
  }
  assert.equal(reviewNotice({ ...session.state, pendingReview: { reviewId: first } }), "");
  session.design.edit("draft");
  assert.equal(session.state.review, null);
  assert.equal(reviewNotice(session.state), "");
  session.design.resolve(false);
  changed = null;
  await session.review();
  assert.equal(session.state.view, null);
  assert.equal(session.state.design, null);
  assert.doesNotMatch(session.state.notice, /private|notes/);
});

test("only a recognized provider refusal explains a rebuild restriction", () => {
  const denied = { status: 403, code: "working_denied", details: { rebuild: "foreign_key" } };
  assert.match(rebuildRequirement(denied), /foreign keys/);
  for (const [rebuild, hint] of [["required_values", /NOT NULL/], ["row_projection", /_rowid_/], ["stored_values", /column types/]]) {
    assert.match(rebuildRequirement({ ...denied, details: { rebuild } }), hint);
  }
  for (const patch of [{ status: 404 }, { code: "snapshot_denied" }, { details: {} }, { details: { rebuild: "private SQL" } }]) {
    assert.equal(rebuildRequirement({ ...denied, ...patch }), undefined);
  }
});

const chatId = "chat_" + "a".repeat(32);
const proposalId = "prop_" + "b".repeat(32);
const proposal = { chatId, id: proposalId, details: { operation: "working_apply",
  args: { review: { workspaceId: copy.id, reviewId: first } }, reviewContext: { actorId: actor } } };

const action = { chatId, proposalId, kind: "app_action" };
const rollback = { ...action, status: "failed", resultSummary: { operationId: first, outcome: "rolled_back", refreshBaseline: false } };
const uncertain = { ...action, status: "uncertain", resultSummary: { operationId: first, outcome: "uncertain", refreshBaseline: false } };
const rebuilt = { ...action, status: "succeeded", resultSummary: { operationId: first, outcome: "committed", refreshBaseline: true } };

test("status checks bind the exact approval and only a verified rejection releases its own attempt", async t => {
  mockStorage(t);
  trackApproval(proposal, "sending");
  const current = () => pendingReview(actor, copy.id);
  const attempt = current();
  const proof = { ...action, status: "failed", resultSummary: { operationId: first, approvalStatus: "not_applied" } };
  const recovery = workingRecovery(proposal, undefined, trackApproval);
  assert.match(recovery.report([{ ...proof, resultSummary: null }]).message, /^Do not submit again/);
  assert.match(recovery.report([{ ...proof, chatId: "other" }]).message, /^Do not submit again/);
  const contradictory = { ...proof, resultSummary: { ...proof.resultSummary, ...rollback.resultSummary } };
  assert.match(recovery.report([contradictory]).message, /^Do not submit again/);
  assert.match(recovery.report([proof]).message, /This approval did not start.*Check outcome/);
  assert.deepEqual(current(), attempt);
  const body = { actorId: actor, workspaceId: copy.id, attempt: attempt.attempt };
  const rejected = { operationId: first, outcome: "uncertain", refreshBaseline: false, approvalStatus: "not_applied" };
  const requests = [];
  replaceGlobal(t, "fetch", async (url, options) => {
    requests.push([url, options.method, JSON.parse(options.body)]);
    return { ok: true, json: async () => rejected };
  });
  const result = await workingReviewApi.status(first, body);
  await workingReviewApi.status(second, { actorId: actor });
  const path = id => `/api/v1/schemii/working-reviews/${id}/status`;
  assert.deepEqual(requests, [
    [path(first), "POST", { actorId: actor, approval: { chatId, proposalId, workspaceId: copy.id } }],
    [path(second), "POST", { actorId: actor }],
  ]);
  const session = { state: { actorId: actor, view: { workspace: copy } }, refreshReviews() {} };
  const receive = response => receiveWorkingOutcome(session, attempt, response);
  assert.match(receive({ ...result, approvalStatus: "pending" }).guidance, /Dismiss/);
  for (const patch of [{ operationId: second }, { outcome: undefined }, { approvalStatus: undefined }, { refreshBaseline: true }]) {
    assert.ok(!receive({ ...result, ...patch }).message);
    assert.deepEqual(current(), attempt);
  }
  const later = chatId + "/prop_" + "c".repeat(32);
  rememberReview(actor, copy.id, first, later);
  assert.ok(!receive(result).message);
  assert.equal(current().attempt, later);
  assert.match(receiveWorkingOutcome(session, current(), result).message, /did not run/);
  assert.equal(current(), undefined);
});

for (const [scenario, response] of [["lost submission response", undefined], ["HTTP 201 with uncertain outcome", uncertain]]) {
  test(`${scenario} keeps the same approval through repeated read failures`, t => {
    mockStorage(t);
    trackApproval(proposal, "sending");
    const attempt = pendingReview(actor, copy.id);
    const recovery = workingRecovery(proposal, response, trackApproval);
    assert.match(recovery.initial.message, /Do not submit again.*Check outcome/);
    for (const notice of ["Keep this notice.", null]) {
      assert.match(recovery.report(null, notice).message, /Do not submit again.*Retry only refreshes.*Keep this notice/);
      assert.deepEqual(pendingReview(actor, copy.id), attempt);
    }
    for (const resultSummary of [undefined, { ...rollback.resultSummary, operationId: second }, uncertain.resultSummary]) {
      assert.match(recovery.report([{ ...rollback, resultSummary }]).message, /Check outcome/);
      assert.deepEqual(pendingReview(actor, copy.id), attempt);
    }
    assert.match(recovery.report([rollback]).message, /did not complete.*Keep this notice/);
    assert.equal(pendingReview(actor, copy.id), undefined);
  });
}

test("a verified working receipt survives a failed refresh and a stale transcript", t => {
  mockStorage(t);
  for (const [receipt, expected] of [[rebuilt, /table rebuilt/], [rollback, /did not complete/]]) {
    trackApproval(proposal, "sending");
    const recovery = workingRecovery(proposal, receipt, trackApproval);
    assert.match(recovery.initial.message, expected);
    assert.doesNotMatch(recovery.report(null).message, /Do not submit|Check outcome/);
    assert.deepEqual(recovery.report([uncertain]), recovery.initial);
    assert.equal(pendingReview(actor, copy.id), undefined);
  }
});

test("resolving the last pending import clears only the recovery warning, including changes from other tabs", async t => {
  mockStorage(t);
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
